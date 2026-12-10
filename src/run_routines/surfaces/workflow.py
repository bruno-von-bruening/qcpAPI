"""Run the configured surface and potential executables in the worker's job directory."""

import json
from pathlib import Path
from shlex import join

import yaml
from qcp_global_utils.shell_processes.execution import run_shell_command

from orm_import.database_declaration import (
    DMP_ESP_Map, DMP_ESP_MAP_Stats, DMP_MAP_File, DMP_vs_RHO_ESP_Map, DMP_vs_RHO_MAP_File,
    DMP_vs_RHO_MAP_Stats, IsoDens_Surface, IsoDens_Surf_File, MOM_File, RHO_ESP_Map, RHO_ESP_MAP_Stats,
    RHO_MAP_File, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from receiver.get_request import get_file


def run_command(command, arguments):
    # Scripts manage their own runtime settings.
    argv = [*command, *map(str, arguments)]
    run_shell_command(join(argv), stdout_file="calculation.out", stderr_file="calculation.err")


def surface(record, command, registry, settings, directory):
    # The installed marching-cubes CLI fixes the bounding-box margin at eight bohr.
    if settings.algorithm != "marching_cubes" or settings.margin != 8:
        raise ValueError("calc_IsoDensSurf.py supports marching_cubes with an 8-bohr margin")
    checkpoint = registry.checkpoint(record.wave_function_id, directory)
    path = directory / "surface.json"
    run_command(command, [checkpoint, "--iso_dens", settings.iso_density, "--grid_spacing", settings.spacing,
                          "-o", path])

    # Read back what the worker actually computed.
    report = json.loads(Path("results.json").read_text())
    spacing, = report["spacings"]
    mesh = json.loads(path.read_text())
    record.num_faces, record.num_vertices = len(mesh["faces"]), len(mesh["vertices"])
    record.achieved_spacing = spacing
    return {IsoDens_Surf_File.__name__: str(path)}, {}


def input_file(registry, model, key, directory):
    # Each map uses its own resolved parent file, including its original suffix.
    return get_file(registry.address, model.__name__, key, drop_name=str(directory / model.__name__))


def density_map(record, command, registry, settings, directory):
    # calc_esp integrates with its built-in atom-centred quadrature.
    if settings.grid_hash != grid_setup().grid_hash:
        raise ValueError("calc_esp.py supports only the default atom-centred grid")
    checkpoint = registry.checkpoint(record.wave_function_id, directory)
    mesh = input_file(registry, IsoDens_Surf_File, record.surface_id, directory)
    path = directory / "density.json"
    run_command(command, ["--dens", checkpoint, "--surf", mesh, "-o", path])
    return map_result(record, path, RHO_MAP_File, RHO_ESP_MAP_Stats)


def multipole_map(record, command, registry, settings, directory):
    # The CLI expresses a contiguous rank selection as maxN.
    highest = record.rank_mask.bit_length() - 1
    if record.rank_mask != (1 << (highest + 1)) - 1 or highest < 0:
        raise ValueError(f"compute_dmp_esp.py requires consecutive ranks starting at zero, got mask {record.rank_mask}")
    DMP_ESP_Map.mask_for_ranks(range(highest + 1))
    mesh = input_file(registry, IsoDens_Surf_File, record.surface_id, directory)
    moments = input_file(registry, MOM_File, record.partitioning_id, directory)
    path = directory / "multipolar.json"
    run_command(command, ["--mom", moments, "--grid", mesh, "--ranks", f"max{highest}", "-o", path])
    return map_result(record, path, DMP_MAP_File, DMP_ESP_MAP_Stats)


def difference_map(record, command, registry, settings, directory):
    # Pass the multipolar potential as the trial and the density potential as the reference.
    trial = input_file(registry, DMP_MAP_File, record.dmp_map_id, directory)
    reference = input_file(registry, RHO_MAP_File, record.rho_map_id, directory)
    run_command(command, ["--trial", trial, "--ref", reference])
    report = yaml.safe_load(Path("results.yaml").read_text())
    return map_result(record, Path(report["files"]["map"]).resolve(), DMP_vs_RHO_MAP_File, DMP_vs_RHO_MAP_Stats)


def map_result(record, path, file_model, stats_model):
    # Persist statistics from the exact map being attached to the calculation.
    data = json.loads(path.read_text())
    stats = stats_model.model_validate({"id": record.id, **data["statistics"]})
    return {file_model.__name__: str(path)}, {stats_model.__name__: stats}


SURFACE_WORKERS = {
    IsoDens_Surface: surface,
    RHO_ESP_Map: density_map,
    DMP_ESP_Map: multipole_map,
    DMP_vs_RHO_ESP_Map: difference_map,
}


def run_surface_job(tracker, record, command, registry, settings):
    # Use the standard result uploader for all four stages.
    directory = Path(tracker.working_dir).resolve()
    calculate = SURFACE_WORKERS[type(record)]
    files, sub_entries = {}, {}
    try:
        files, sub_entries = calculate(record, command, registry, settings, directory)
        record.status = RecordStatus.succeeded
    except Exception as exc:
        tracker.add_error(f"Could not complete {type(record).__name__}: {exc}")
        record.status = RecordStatus.failed
    return tracker, job_results(record=record, run_data=my_run_data(run_directory=str(directory)),
                                sub_entries=sub_entries, files_for_entries=files)
