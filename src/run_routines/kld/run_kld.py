from pathlib import Path
from shlex import join

import yaml
from qcp_global_utils.environment.conda_env import get_python_from_conda_env
from qcp_global_utils.shell_processes.execution import run_shell_command
from orm_import.database_declaration import ISA_Weights
from orm_import.qcAPI_database import RecordStatus

from qcp_orm.linked_tables.linked_tables import KLD_calculation, grid_setup


def run_kld(record: KLD_calculation, fchk_file, weights: ISA_Weights, grid: grid_setup | None = None, *, command=None) -> KLD_calculation:
    """Evaluate KLD from the local checkpoint and the partitioning's fitted weights."""
    checkpoint = Path(fchk_file).resolve(strict=True)
    if weights.id != record.part_id:
        raise ValueError("ISA weights belong to a different partitioning")

    if grid is None:
        grid = grid_setup()

    if not grid.check_hash():
        raise ValueError(
            f"Grid settings produce {grid.make_hash()}, but the grid stores {grid.grid_hash}."
        )
    if record.grid_hash is not None and record.grid_hash != grid.grid_hash:
        raise ValueError(f"Calculation expects grid {record.grid_hash}, got {grid.grid_hash}.")

    directory = checkpoint.parent
    solution = directory / "solution.json"
    solution.write_text(weights.to_object().model_dump_json(indent=2))
    output = directory / "RESULTS_KLD.yaml"
    config = directory / "KLD.yaml"
    config.write_text(yaml.safe_dump({
        "job": "KLD",
        "wave_function": checkpoint.name,
        "stockholder_weights": solution.name,
        "output_file": output.name,
        "radial_points": grid.radial_points,
        "radial_scale": grid.radial_scale,
        "angular_preset": grid.angular_preset,
    }))
    if command is None:
        python = Path(get_python_from_conda_env("qcp_dens"))
        command = (str(python), str(python.with_name("qcp_dens_exe.py")))
    run_shell_command(join([*command, "-c", str(config), "--exe"]),
                      stdout_file=str(directory / "kld.out"), stderr_file=str(directory / "kld.err"))
    result = yaml.safe_load(output.read_text())
    record.KLD = result["kld_global"]
    record.KLD_local = result["kld_locals"]
    record.KLD_local_aniso = result["kld_anisotropic"]
    record.status = RecordStatus.succeeded
    record.grid_hash = grid.grid_hash
    return record
