import json
from pathlib import Path
from shlex import join
from warnings import warn

import yaml
from run_routines.worker_config import evaluation_solution, stockholder_config
from qcp_global_utils.shell_processes.execution import run_shell_command
from orm_import.database_declaration import ISA_Weights
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from run_routines.resource_usage import resource_summary
from util.run_utils import Tracker

from qcp_orm.linked_tables.linked_tables import KLD, grid_setup


def run_kld(tracker: Tracker, record: KLD, fchk_file, weights: ISA_Weights,
            grid: grid_setup, *, command, density_file: Path | None = None,
            method: str | None = None, save_density: bool = False,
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
    directory = Path(tracker.working_dir)
    solution = directory / "solution.json"
    solution.write_text(evaluation_solution(weights, method, tracker).model_dump_json(indent=2))
    output = directory / "RESULTS_KLD.yaml"
    config = directory / "KLD.yaml"
    saved = "density.npz" if save_density else None
    stockholder_config(command, "KLD", tracker, grid, checkpoint, density_file, output.name, save_density=saved)
    run_shell_command(join([*command, "KLD", "-c", str(config), "--execute"]),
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
    if saved:
        run_data.files["density"] = str(directory / saved)
    return tracker, job_results(record=completed, run_data=run_data)
