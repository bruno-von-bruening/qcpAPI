import json
from pathlib import Path
from shlex import join

import yaml
from qcp_global_utils.shell_processes.execution import run_shell_command
from orm_import.database_declaration import ISA_Weights
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from util.run_utils import Tracker

from qcp_orm.linked_tables.linked_tables import KLD_calculation, grid_setup


def run_kld(tracker: Tracker, record: KLD_calculation, fchk_file, weights: ISA_Weights,
            grid: grid_setup, *, command) -> tuple[Tracker, job_results]:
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
    directory = Path(tracker.working_dir)
    solution = directory / "solution.json"
    solution.write_text(weights.to_object().model_dump_json(indent=2))
    output = directory / "RESULTS_KLD.yaml"
    config = directory / "KLD.yaml"
    config.write_text(yaml.safe_dump({
        "job": "KLD",
        "wave_function": str(checkpoint.relative_to(directory)),
        "stockholder_weights": solution.name,
        "output_file": output.name,
        "radial_points": grid.radial_points,
        "radial_scale": grid.radial_scale,
        "angular_preset": grid.angular_preset,
    }))
    run_shell_command(join([*command, "KLD", "-c", str(config), "--exe"]),
                      stdout_file=str(directory / "kld.out"), stderr_file=str(directory / "kld.err"))

    # Validate the completed ORM row before applying the result to the claimed job.
    result = yaml.safe_load(output.read_text())
    updates = dict(KLD=result["kld_global"], KLD_local=result["kld_locals"],
                   KLD_local_aniso=result["kld_anisotropic"], status=RecordStatus.succeeded)
    completed = KLD_calculation.model_validate(record.model_dump(), update=updates)
    run_data = my_run_data(run_directory=str(directory),
                           resource_usage={"timing_list": json.dumps(result["timings"])})
    return tracker, job_results(record=completed, run_data=run_data)
