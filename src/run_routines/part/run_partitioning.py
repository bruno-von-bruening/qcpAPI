import json
import math
from pathlib import Path
from shlex import join

import numpy as np
import yaml
from packaging.version import Version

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


def read_distributed_moments(moment_file, partitioning_id, site_geometry=None):
    # Parse the MOM file in qcp_objects and let qcp_orm encode it for storage.
    moments = DistributedMultipoleMoments(moment_file)

    if site_geometry is not None:
        # CamCASP labels sites by atom index. Match the checkpoint before assigning atom types.
        site_geometry.units.LENGTH = moments.length_units
        if (np.shape(site_geometry.coordinates) != moments.atom_coordinates.shape
                or not np.allclose(site_geometry.coordinates, moments.atom_coordinates, atol=1e-7, rtol=0)):
            raise ValueError("GDMA site coordinates differ from the checkpoint geometry")
        moments.atom_types = site_geometry.atom_types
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


def recover_horton_results(partitioning_id: int, manifest=None):
    # Load the distributed moments and the fitted stockholder weights for this run.
    files = (manifest if manifest is not None else read_horton_manifest(Path.cwd()))["files"]
    moment_file = Path(files["moments"]).resolve()
    # Preserve full Cartesian tensors when Horton exports its AIM distribution.
    if files.get("aim_moments"):
        document = yaml.safe_load(Path(files["aim_moments"]).read_text())
        moments = Distributed_Multipoles.from_object(DistributedMultipoleMoments(**document), partitioning_id=partitioning_id)
    else:
        moments = read_distributed_moments(moment_file, partitioning_id)

    solution_file = Path(files["solution"])
    solution = yaml.safe_load(solution_file.read_text())
    if "basis_expansions" in solution:
        # Current workers distinguish the fitted coefficients from the initial guess.
        solution.pop("converged", None)
        for site in solution["basis_expansions"]:
            if "final_coefficients" in site:
                site["coefficients"] = site.pop("final_coefficients")
        radial_basis = molecular_radial_basis(**solution)
    else:
        radial_basis = molecular_radial_basis(str(solution_file))
    weights = radial_basis.for_qcAPI()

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

    return (
        moments,
        ISA_Weights(id=partitioning_id, **weights),
        str(moment_file),
        float(kld),
    )


def horton_grid_input(grid: grid_setup, version: Version | None = None) -> dict:
    # Horton adopted the shared molecular grid schema in 0.1.dev33.
    if version is not None and version >= Version("0.1.dev33") and hasattr(grid, "to_horton_grid"):
        return grid.to_horton_grid()

    # Earlier workers fix their radial quadratures and use unrotated Becke weights.
    quadrature = {"becke": "gauss_chebyshev", "exponential": "uniform_integer"}
    if (grid.radial_quadrature != quadrature.get(grid.radial_transform)
            or (grid.angular_scheme == "pruned" and grid.angular_points is not None)
            or grid.weight_scheme != "becke" or grid.becke_order != 3 or grid.rotate != 0):
        raise ValueError(f"Horton cannot reproduce grid {grid.grid_hash}: "
                         f"{grid.radial_quadrature}/{grid.radial_transform}, "
                         f"{grid.weight_scheme} order {grid.becke_order}, rotate={grid.rotate}")

    # Include only the parameters belonging to the selected radial and angular rules.
    radial = dict(scheme=grid.radial_transform, points=grid.radial_points, rmin=grid.rmin)
    if grid.radial_transform == "exponential":
        radial["rmax"] = grid.rmax
    else:
        radial["scale"] = grid.radial_scale
    angular = dict(scheme=grid.angular_scheme)
    if grid.angular_scheme == "pruned":
        angular["preset"] = grid.angular_preset
    else:
        angular["points"] = grid.angular_points
    return dict(radial=radial, angular=angular, becke_radii=json.loads(grid.becke_radii) or None)


@val_call
def exc_partitioning(
    python: str, horton_script: str, tracker: Tracker, record: ElectrostaticPartitioning,
    *, checkpoint: Path, grid: grid_setup | None = None, worker_version: str | None = None,
    keep_density: bool = False,
) -> tuple[Tracker, job_results]:
    run_data = my_run_data(run_directory=tracker.working_dir)
    tracker.archive_exclusions.append("tmp.files")
    sub_entries = {}
    files_for_entries = {}
    try:
        method = getattr(record.method, "value", record.method)
        if method not in {"MBIS", "LISA"}:
            raise ValueError(f"Horton partitioning supports MBIS and LISA, got {method}")

        # Let Horton apply its configured defaults for records without a grid.
        settings = json.loads(record.settings)
        config = {key: settings[key] for key in ("basis", "solver", "lmax") if key in settings}
        config.update(method=method, wfn_file=str(checkpoint.resolve(strict=True)))

        # Horton introduced the hardware_setup section in 0.1.dev30.
        version = Version(worker_version) if worker_version else None
        if version is not None and version >= Version("0.1.dev30"):
            hardware = {"num_threads": tracker.num_threads}
            if tracker.memory_GB is not None:
                hardware["memory_limit"] = str(int(tracker.memory_GB * 1024**3))
            config["hardware_setup"] = hardware

        # Retain the sampled molecular grid for the joined KLD worker.
        retain_checkpoint = keep_density and version is not None and version >= Version("0.1.dev39")
        if retain_checkpoint or Path(horton_script).name == "qcp_run_horton":
            config["density"] = {"wave_function": config.pop("wfn_file"), "keep_density": retain_checkpoint}

        # Reproduce the registered grid before handing it to the worker.
        if record.grid_id is not None or grid is not None:
            if grid is None or grid.grid_hash != record.grid_id or not grid.check_hash():
                raise ValueError(f"Partitioning requires grid {record.grid_id}")
            config["grid"] = horton_grid_input(grid, version)

        # Keep the exact worker input with the calculation output.
        input_file = Path("horton.yaml")
        input_file.write_text(yaml.safe_dump(config))
        run_shell_command(join([python, horton_script, str(input_file), "--exc"]),
                          stdout_file="horton.out", stderr_file="horton.err")

        manifest = read_horton_manifest(Path.cwd())
        moments, weights, moment_file, kld = recover_horton_results(record.id, manifest)
        if "lmax" in settings and set(moments.ranks) != set(range(settings["lmax"] + 1)):
            raise ValueError(f"Horton returned ranks {moments.ranks} for requested lmax={settings['lmax']}")
        run_data.resource_usage = horton_resource_usage(manifest)
        if retain_checkpoint:
            actual_grid = grid_setup.from_horton_grid(manifest["settings"]["grid"])
            if record.grid_id is not None and actual_grid.grid_hash != record.grid_id:
                raise ValueError(f"Horton sampled grid {actual_grid.grid_hash}, expected {record.grid_id}")
            run_data.files["density"] = str(Path(manifest["files"]["density"]).resolve(strict=True))
        sub_entries = {
            Distributed_Multipoles.__name__: moments,
            ISA_Weights.__name__: weights,
        }
        files_for_entries = {MOM_File.__name__: moment_file}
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
