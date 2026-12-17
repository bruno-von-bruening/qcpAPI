import json
from pathlib import Path
from shlex import join
from warnings import warn

import yaml
from packaging.version import Version
from qcp_global_utils.shell_processes.execution import run_shell_command
from orm_import.database_declaration import ISA_Weights
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from run_routines.resource_usage import resource_summary
from util.run_utils import Tracker

from qcp_orm.linked_tables.linked_tables import KLD, grid_setup


def run_kld(tracker: Tracker, record: KLD, fchk_file, weights: ISA_Weights,
            grid: grid_setup, *, command, density_file: Path | None = None,
            worker_version: str | None = None, density_source: str = "Horton") -> tuple[Tracker, job_results]:
    """Evaluate KLD from the local checkpoint and the partitioning's fitted weights."""
    checkpoint = Path(fchk_file).resolve(strict=True)
    if weights.id != record.partitioning_id:
        raise ValueError("ISA weights belong to a different partitioning")

    if not grid.check_hash():
        raise ValueError(
            f"Grid settings produce {grid.make_hash()}, but the grid stores {grid.grid_hash}."
        )
    if record.grid_id != grid.grid_hash:
        raise ValueError(f"Calculation expects grid {record.grid_id}, got {grid.grid_hash}.")

    # Generate the worker input beside its output and log files.
    package_cli = Path(command[-1]).name == "qcp_dens"
    directory = Path(tracker.working_dir)
    solution = directory / "solution.json"
    solution.write_text(weights.to_object().model_dump_json(indent=2))
    output = directory / "RESULTS_KLD.yaml"
    config = directory / "KLD.yaml"
    # The original density CLI accepts only its default Becke recipe with these three overrides.
    flat = {"radial_points": grid.radial_points, "radial_scale": grid.radial_scale,
            "angular_preset": grid.angular_preset}
    if (not package_cli and density_file is None and grid.radial_scale is not None and grid.angular_preset is not None
            and grid_setup(**flat).grid_hash == grid.grid_hash):
        grid_options = flat
    else:
        grid_options = {"grid": grid.to_horton_grid()}
    if density_file is not None:
        grid_options["density_file"] = str(density_file.relative_to(directory))

    # Forward the client's hardware allocation to workers with the KLD hardware schema.
    options = {
        "job": "KLD",
        "wave_function": str(checkpoint.relative_to(directory)),
        "stockholder_weights": solution.name,
        "output_file": output.name,
        **grid_options,
    }
    if package_cli or (worker_version and Version(worker_version) >= Version("0.2.2.dev24")):
        hardware = {"num_threads": tracker.num_threads}
        if tracker.memory_GB is not None:
            hardware["memory_limit"] = str(int(tracker.memory_GB * 1024**3))
        options["hardware_setup"] = hardware
    config.write_text(yaml.safe_dump(options))
    execute = "--execute" if package_cli else "--exe"
    run_shell_command(join([*command, "KLD", "-c", str(config), execute]),
                      stdout_file=str(directory / "kld.out"), stderr_file=str(directory / "kld.err"))

    # Validate the completed ORM row before applying the result to the claimed job.
    result = yaml.safe_load(output.read_text())
    if density_file is not None and "load_density_checkpoint" in result["timings"]:
        message = f"KLD reused the density checkpoint prepared by {density_source}."
        tracker.add_warning(message)
        warn(message)
    updates = dict(KLD=result["kld_global"], KLD_local=result["kld_locals"],
                   KLD_local_aniso=result["kld_anisotropic"], status=RecordStatus.succeeded)
    completed = KLD.model_validate(record.model_dump(), update=updates)
    # Store worker measurements alongside timings for the individual KLD integrations.
    usage = resource_summary(result.get("resource_usage", {}))
    usage["timing_list"] = json.dumps(result["timings"])
    run_data = my_run_data(run_directory=str(directory), resource_usage=usage)
    return tracker, job_results(record=completed, run_data=run_data)
