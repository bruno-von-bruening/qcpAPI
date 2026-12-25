"""Prepare and collect an independent stockholder multipole evaluation."""
import json
from functools import partial
from pathlib import Path
from shlex import join

import yaml
from qcp_global_utils.shell_processes.execution import run_shell_command
from qcp_objects.objects.properties import DistributedMultipoleMoments
from orm_import.database_declaration import Distributed_Multipoles, ISA_Weights, grid_setup
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from run_routines.resource_usage import resource_summary
from util.code_version import register_code_version


def prepare_dmp(tracker, record, registry):
    # Use the same chain inputs as KLD, including its validated density checkpoint.
    inputs = Path(tracker.working_dir) / "inputs"
    inputs.mkdir(exist_ok=True)
    tracker.archive_exclusions.append(inputs.name)
    command = registry.commands["qcp_dens"]
    register_code_version(command, tracker, record)
    checkpoint = registry.checkpoint(record.wave_function_id, inputs)
    grid = registry.resolve(grid_setup, record.grid_id)
    weights = registry.resolve(ISA_Weights, record.partitioning_id)
    if not grid.check_hash() or weights.id != record.partitioning_id:
        raise ValueError("Invalid DMP dependencies")
    density = registry.density_for(record.wave_function_id, grid.grid_hash, inputs)
    return partial(run_dmp, tracker, record, command, checkpoint, grid, weights, density, registry.join_kld)


def run_dmp(tracker, record, command, checkpoint, grid, weights, density, save_density):
    # Keep all numerical inputs except the checkpoint and cached samples in the archive.
    directory = Path(tracker.working_dir)
    solution = weights.to_object()
    Path("solution.json").write_text(solution.model_dump_json())
    saved = "density.npz" if save_density and not density else None
    config = {
        "job": "DMP",
        "job_targets": {"stockholder_weights": "solution.json", "grid": grid.to_horton_grid(),
                        "max_rank": record.max_rank},
        "density_evaluation": {"wave_function": str(checkpoint.relative_to(directory)),
                               "density_file": str(density.relative_to(directory)) if density else None,
                               "save_density": saved},
        "hardware": {"threads": tracker.num_threads or 1},
        "output_file": "RESULTS_DMP.json",
    }
    if tracker.memory_GB is not None:
        config["hardware"]["memory_limit"] = str(int(tracker.memory_GB * 1024**3))
    Path("DMP.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    run_shell_command(join([*command, "DMP", "-c", "DMP.yaml", "--execute"]),
                      stdout_file="dmp.out", stderr_file="dmp.err")

    # Keep the claimed job identity and fill its tensor and site fields in place.
    result = json.loads(Path(config["output_file"]).read_text())
    distribution = DistributedMultipoleMoments(**result["distribution"])
    moments = Distributed_Multipoles.from_object(distribution, partitioning_id=record.partitioning_id)
    for field in ("multipoles", "multipole_decimals", "ranks", "convention",
                  "representation", "traceless", "length_units", "site_types", "site_coordinates", "site_length_units"):
        setattr(record, field, getattr(moments, field))
    record.to_object()
    record.status = RecordStatus.succeeded
    usage = resource_summary(yaml.safe_load(Path("results_supp/DMP_resources.yml").read_text()))
    usage["timing_list"] = json.dumps(result["timings"])
    data = my_run_data(run_directory=str(directory), resource_usage=usage)
    if saved:
        data.files["density"] = str(directory / saved)
    return tracker, job_results(record=record, run_data=data)
