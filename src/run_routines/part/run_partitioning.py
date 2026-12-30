from util.producers import HORTON_METHODS
import json
import math
from pathlib import Path
from shlex import join

import numpy as np
import yaml
from run_routines.worker_config import edit_config, worker_example

from qcp_global_utils.shell_processes.execution import run_shell_command
from qcp_objects.objects.properties import DistributedMultipoleMoments

from orm_import.database_declaration import (
    Distributed_Multipoles,
    ElectrostaticPartitioning,
    ISA_Weights,
    MOM_File,
    grid_setup,
)
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from run_routines.resource_usage import resource_summary
from util.import_helper import val_call
from util.run_utils import Tracker

from . import molecular_radial_basis


HORTON_MANIFESTS = ("store_results.yml", "store_results.yaml", "results.json")


def _compact_gdma_sites(moment_file, count):
    # Only the compact GDMA format omits x and y. Full XYZ sites may also lie on the z axis.
    with Path(moment_file).open(encoding="utf-8-sig") as source:
        rows = (line.partition("!")[0].lower().split() for line in source)
        headers = [fields for fields in rows if "rank" in fields]
    return len(headers) == count and all(len(fields) == 4 and fields[2] == "rank" for fields in headers)


def _match_camcasp_sites(moments, moment_file, site_geometry):
    # Match the checkpoint before assigning atom types to the indexed CamCASP sites.
    site_geometry.units.LENGTH = moments.length_units
    expected = np.asarray(site_geometry.coordinates, dtype=float)
    observed = moments.atom_coordinates
    if expected.shape != observed.shape:
        raise ValueError("CamCASP site count differs from the checkpoint geometry")

    # GDMA's planes routine tests the transverse spread in bohr, independently for x and y.
    # A compact punch stores only z, so recover the omitted coordinates from the checkpoint.
    if not observed[:, :2].any() and _compact_gdma_sites(moment_file, len(expected)):
        xy = expected[:, :2]
        spread = len(xy) * np.sum((xy - xy.mean(axis=0)) ** 2, axis=0)
        if not np.all(spread < 1e-8):
            raise ValueError("Compact GDMA sites require a checkpoint linear along z")
        observed = observed.copy()
        observed[:, :2] = xy

    # Every explicitly printed coordinate must still match at the original tolerance.
    if not np.allclose(expected, observed, atol=1e-7, rtol=0):
        raise ValueError("GDMA site coordinates differ from the checkpoint geometry")
    moments.atom_coordinates = observed
    moments.atom_types = site_geometry.atom_types


def read_distributed_moments(moment_file, partitioning_id, site_geometry=None):
    # Parse the MOM file in qcp_objects and let qcp_orm encode it for storage.
    moments = DistributedMultipoleMoments(moment_file)

    if site_geometry is not None:
        _match_camcasp_sites(moments, moment_file, site_geometry)
    return Distributed_Multipoles.from_object(moments, partitioning_id=partitioning_id)


def read_horton_manifest(directory: Path):
    manifest = next((directory / name for name in HORTON_MANIFESTS if (directory / name).is_file()), None)
    if manifest is None:
        raise FileNotFoundError(f"Missing Horton results manifest. Expected one of {HORTON_MANIFESTS}")
    return yaml.safe_load(manifest.read_text())


def horton_resource_usage(manifest):
    # Store stage timings as reported. The inner partition timer overlaps the outer Horton timer.
    timings = manifest.get("timings", {})
    summary = {"timing_list": json.dumps(timings)} if timings else {}
    if "horton" in timings:
        summary["production_time"] = sum(timings.get(stage, 0) for stage in
                                         ("density_evaluation", "horton", "postprocessing"))

    # A cached density's original cost belongs to the job that sampled it.
    usage = manifest.get("resource_usage", {})
    if "whole_run" in usage:
        return {**summary, **resource_summary(usage["whole_run"])}

    # Older Horton releases recorded a separate monitor for each executed phase.
    phases = [usage[name] for name in ("density_evaluation", "horton") if usage.get(name) and not usage[name].get("reused")]
    peaks = [phase["peak_rss_bytes"] for phase in phases if phase.get("peak_rss_bytes") is not None]
    if usage.get("process_peak_rss_bytes") is not None:
        peaks.append(usage["process_peak_rss_bytes"])
    if peaks:
        summary["mem_use_max"] = max(peaks) / 1024**3

    # Combine the sequential monitors' averages by their measured wall times.
    for source, target, divisor in (("average_rss_bytes", "mem_use_avr", 1024**3),
                                    ("average_cpu_percent", "load_total_avr", 1)):
        samples = [(phase[source], phase["wall_seconds"]) for phase in phases
                   if phase.get(source) is not None and phase.get("wall_seconds", 0) > 0]
        if samples:
            summary[target] = sum(value * seconds for value, seconds in samples) / sum(s for _, s in samples) / divisor
    loads = [phase["peak_cpu_percent"] for phase in phases if phase.get("peak_cpu_percent") is not None]
    if loads:
        summary["load_total_max"] = max(loads)

    return summary


def horton_moments(partitioning_id, files):
    # Native moments always include a downloadable spherical MOM file.
    moment_file = Path(files["moments"]).resolve()
    # Preserve full Cartesian tensors when Horton exports its AIM distribution.
    if files.get("aim_moments"):
        document = yaml.safe_load(Path(files["aim_moments"]).read_text())
        moments = Distributed_Multipoles.from_object(DistributedMultipoleMoments(**document), partitioning_id=partitioning_id)
    else:
        moments = read_distributed_moments(moment_file, partitioning_id)

    return moments, str(moment_file)


def horton_weights(partitioning_id, solution_file, settings):
    # Keep the fitted grid recipe independent of future DMP and KLD grids.
    solution = yaml.safe_load(solution_file.read_text())
    if solution.get("representation") == "radial_grid":
        from qcp_objects.objects.isa import ISAStockholder

        solution.pop("converged", None)
        return ISA_Weights.from_radial_grid(ISAStockholder.model_validate(solution), settings["grid"]["radial"],
                                            id=partitioning_id)

    if "basis_expansions" in solution:
        # Current workers distinguish the fitted coefficients from the initial guess.
        solution.pop("converged", None)
        for site in solution["basis_expansions"]:
            if "final_coefficients" in site:
                site["coefficients"] = site.pop("final_coefficients")
        radial_basis = molecular_radial_basis(**solution)
    else:
        radial_basis = molecular_radial_basis(str(solution_file))
    return ISA_Weights(id=partitioning_id, **radial_basis.for_qcAPI())


def recover_horton_results(partitioning_id: int, manifest=None, *, weights_only=False):
    # Missing moment files are valid only for an explicitly requested weights-only fit.
    if manifest is None:
        manifest = read_horton_manifest(Path.cwd())
    files = manifest["files"]
    moments, moment_file = (None, None) if weights_only else horton_moments(partitioning_id, files)
    weights = horton_weights(partitioning_id, Path(files["solution"]), manifest.get("settings", {}))

    # Global LISA reports the objective at the fitted coefficients separately from its update history.
    if files.get("kld_derivatives"):
        kld = yaml.safe_load(Path(files["kld_derivatives"]).read_text())["kld"]
    else:
        path = Path(files["kld_history"])
        if path.suffix in (".yml", ".yaml"):
            history = yaml.safe_load(path.read_text())
        else:
            history = np.loadtxt(path, ndmin=1)
        kld = history[-1] if history is not None and len(history) else math.nan
    if not math.isfinite(kld):
        raise ValueError("Horton reported no finite final KLD")

    return moments, weights, moment_file, float(kld)


@val_call
def exc_partitioning(
    python: str, horton_script: str, tracker: Tracker, record: ElectrostaticPartitioning,
    *, checkpoint: Path, grid: grid_setup | None = None,
    keep_density: bool = False, density_file: Path | None = None,
) -> tuple[Tracker, job_results]:
    run_data = my_run_data(run_directory=tracker.working_dir)
    tracker.archive_exclusions.append("tmp.files")
    sub_entries = {}
    files_for_entries = {}
    try:
        method = getattr(record.method, "value", record.method)
        if method not in HORTON_METHODS:
            raise ValueError(f"Horton partitioning supports {', '.join(sorted(HORTON_METHODS))}, got {method}")

        # Generate the method-specific controller and keep unrequested solver defaults.
        config = worker_example([python, horton_script, "--method", method.upper(), "--example"],
                                "horton_wpart_controller.yml", method=method.upper())
        settings = json.loads(record.settings)
        changes = {key: settings[key] for key in ("basis", "solver", "lmax") if key in settings}
        hardware = {"num_threads": tracker.num_threads}
        if tracker.memory_GB is not None:
            hardware["memory_limit"] = str(int(tracker.memory_GB * 1024**3))
        changes["hardware_setup"] = hardware
        changes["density"] = dict(wave_function={"wfn_file": str(checkpoint.resolve(strict=True))},
                                  keep_density=keep_density)
        if density_file is not None:
            changes["density"]["density_file"] = str(density_file.resolve(strict=True))
        edit_config(config, changes)

        # The registered grid replaces the entire recipe, including scheme-dependent fields.
        if record.grid_id is not None or grid is not None:
            if grid is None or grid.grid_hash != record.grid_id or not grid.check_hash():
                raise ValueError(f"Partitioning requires grid {record.grid_id}")
            if not isinstance(config.get("grid"), dict):
                raise ValueError("Missing Horton grid section")
            config["grid"] = grid.to_horton_grid()

        # Keep the exact worker input with the calculation output.
        input_file = Path("horton.yaml")
        input_file.write_text(yaml.safe_dump(config))
        run_shell_command(join([python, horton_script, str(input_file), "--exc"]),
                          stdout_file="horton.out", stderr_file="horton.err")

        manifest = read_horton_manifest(Path.cwd())
        weights_only = settings.get("lmax", 5) is None
        if weights_only and manifest["settings"]["lmax"] is not None:
            raise ValueError("Horton did not honor lmax: null")
        moments, weights, moment_file, kld = recover_horton_results(record.id, manifest, weights_only=weights_only)
        if settings.get("lmax") is not None and set(moments.ranks) != set(range(settings["lmax"] + 1)):
            raise ValueError(f"Horton returned ranks {moments.ranks} for requested lmax={settings['lmax']}")
        run_data.resource_usage = horton_resource_usage(manifest)
        if keep_density:
            actual_grid = grid_setup.from_horton_grid(manifest["settings"]["grid"])
            if record.grid_id is not None and actual_grid.grid_hash != record.grid_id:
                raise ValueError(f"Horton sampled grid {actual_grid.grid_hash}, expected {record.grid_id}")
            run_data.files["density"] = str(Path(manifest["files"]["density"]).resolve(strict=True))
        sub_entries = {ISA_Weights.__name__: weights}
        if moments is not None:
            sub_entries[Distributed_Multipoles.__name__] = moments
            files_for_entries[MOM_File.__name__] = moment_file
        if "KLD" in type(record).model_fields:
            record.KLD = kld
        record.status = RecordStatus.succeeded
    except Exception as ex:
        tracker.add_error(f"Could not complete Horton partitioning: {ex}")
        record.status = RecordStatus.failed

    return tracker, job_results(
        record=record,
        run_data=run_data,
        run_info={"status": tracker.status, "status_code": tracker.status_code, "warnings": tracker.warnings},
        sub_entries=sub_entries,
        files_for_entries=files_for_entries,
    )
