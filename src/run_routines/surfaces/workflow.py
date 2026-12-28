"""Run the configured surface and potential executables in the worker's job directory."""

import json
from copy import copy
from pathlib import Path
from shlex import join

import yaml
from qcp_global_utils.environment.file_handling import load_json_or_yaml
from qcp_global_utils.shell_processes.execution import run_shell_command

from orm_import.database_declaration import (
    DMP_ESP_SRF, DMP_ESP_SRF_Stats, DMP_ESP_SRF_File, DMP_vs_DNS_ESP_SRF, DMP_vs_DNS_ESP_SRF_File,
    DMP_vs_DNS_ESP_SRF_Stats, ISD_SRF, ISD_SRF_File, MOM_File, DNS_ESP_SRF, DNS_ESP_SRF_Stats,
    DNS_ESP_SRF_File, FCHK_File, Distributed_Multipoles, Molecular_Multipoles,
    MOL_ESP_SRF, MOL_ESP_SRF_File, MOL_ESP_SRF_Stats, MOL_vs_DNS_ESP_SRF,
    MOL_vs_DNS_ESP_SRF_File, MOL_vs_DNS_ESP_SRF_Stats, Wave_Function, Conformation, Compound,
)
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from run_routines.resource_usage import resource_summary
from run_routines.worker_config import density_config
from util.producers import Producer


def surface_report(directory):
    # The current density worker writes .yml and earlier releases used .yaml.
    path = directory / "results.yml"
    return yaml.safe_load((path if path.exists() else directory / "results.yaml").read_text())


def read_mesh(path):
    if path.suffix == ".npz":
        from qcp_objects.objects.surface_files import read_surface_file
        return read_surface_file(path)
    return load_json_or_yaml(str(path))


def run_command(command, arguments):
    # Scripts manage their own runtime settings.
    argv = [*command, *map(str, arguments)]
    run_shell_command(join(argv), stdout_file="calculation.out", stderr_file="calculation.err")


def surface_config(command, job, path, *, store_map=True, **changes):
    # Ask the worker to write only products this job or a later comparison needs.
    from qcp_global_utils.environment.file_handling import OutputFormat
    stem, fmt = OutputFormat.split_path(path)
    output = dict(filename=str(stem), format=fmt.value)
    if job != "ISODENS_SURF":
        output.update(store_map=store_map, store_statistics=True)
    return density_config(command[:2], job, output=output, **changes)


def surface(record, command, registry, settings, directory):
    # The adaptive worker manages its bounding box and accepts the standard setup.
    if record.algorithm != "marching_cubes":
        raise ValueError("ISODENS_SURF requires marching_cubes")
    if record.dens_eval != "analytic" or record.grid_id is not None:
        raise ValueError("ISODENS_SURF requires analytic wave-function density evaluation")

    # Pass the percentage deviation from the target density directly to the worker.
    checkpoint = registry.surface_input(FCHK_File, record.wave_function_id, directory)
    path = registry.surface_output(directory, "surface", temporary=not registry.store_surface_density)
    targets = dict(iso_density=record.iso_density, grid_spacing=record.spacing,
                   refinement_tol_perc=record.relative_refinement_prc)
    config = surface_config(command, "ISODENS_SURF", path, job_targets=targets,
                            density_evaluation={"wave_function": str(checkpoint)})
    source = directory / "ISODENS_SURF.yml"
    source.write_text(yaml.safe_dump(config, sort_keys=False))
    run_command(command, ["-c", source])

    # Read back what the worker actually computed.
    report = surface_report(directory)
    spacing, = report["spacings"]
    mesh = read_mesh(path)
    record.num_faces, record.num_vertices = len(mesh["faces"]), len(mesh["vertices"])
    # Older workers omitted topology. Clear stale values when rerunning with one.
    meta = mesh.get("meta", {})
    record.num_bodies = meta.get("num_bodies")
    record.genus = meta.get("genus")
    if spacing != record.spacing:
        raise ValueError(f"Worker returned spacing {spacing}, expected {record.spacing}")
    return {ISD_SRF_File.__name__: str(path)}, {}


def density_map(record, command, registry, settings, directory):
    # Validate the registered integration grid before sampling the shared surface.
    if settings is None or not settings.check_hash() or record.grid_id != settings.grid_hash:
        raise ValueError("Density ESP requires its registered grid setup")
    checkpoint = registry.surface_input(FCHK_File, record.wave_function_id, directory)
    mesh = registry.surface_input(ISD_SRF_File, record.surface_id, directory)
    path = registry.surface_output(directory, "density", temporary=registry.join_maps)
    if read_mesh(mesh)["length_units"].upper() != "BOHR":
        raise ValueError("qcp_dens ESP requires surface coordinates in bohr")
    # Use the exact kernel recipe stored with the row, including an explicitly disabled switch.
    if record.settings is None:
        raise ValueError("Historical density ESP settings are unknown; queue a job with an explicit recipe")
    config = directory / "ESP.yml"
    document = surface_config(command, "ESP", path,
                              density_evaluation={"wave_function": str(checkpoint)},
                              job_targets=dict(surfaces=[str(mesh)], range_separation=record.settings["range_sep"]))
    config.write_text(yaml.safe_dump(document, sort_keys=False))

    # Sample the registered quadrature once, independently of mesh and ESP kernel.
    def sample(sampled, kld):
        setup = directory / "quadrature.json"
        threads = int(command[command.index("--threads") + 1]) if "--threads" in command else None
        source = registry.sampled_densities.get((record.wave_function_id, record.grid_id))
        setup.write_text(json.dumps({"grid": settings.to_horton_grid(), "threads": threads,
                                     "density_file": str(source) if source else None}))
        run_command([command[0], str(Path(__file__).with_name("sample_grid.py"))],
                    [checkpoint, setup, sampled, *([kld] if kld else [])])

    # Surface vertices and their local corrections are specific to this map.
    sampled = registry.esp_grid(checkpoint, record, sample)
    run_command(command, ["-c", config, "--read-grid", sampled])
    outputs = surface_report(directory)["files"]["esp-maps"]
    fields = load_json_or_yaml(str(directory / outputs[str(path)]["statistics"]))
    return map_result(record, path, DNS_ESP_SRF_File, DNS_ESP_SRF_Stats, fields)


def multipole_map(record, command, registry, settings, directory):
    # A YAML list preserves nonconsecutive ranks in the dispatcher configuration.
    ranks = [rank for rank in range(record.rank_mask.bit_length()) if record.rank_mask & (1 << rank)]
    if DMP_ESP_SRF.mask_for_ranks(ranks) != record.rank_mask:
        raise ValueError(f"Invalid multipole rank mask {record.rank_mask}")
    mesh = registry.surface_input(ISD_SRF_File, record.surface_id, directory)
    if record.distributed_multipoles_id is None:
        moments = registry.surface_input(MOM_File, record.partitioning_id, directory)
    else:
        source = registry.resolve(Distributed_Multipoles, record.distributed_multipoles_id)
        moments = directory / "recomputed.mom"
        source.to_object().write_orient_moment_file(str(moments), decimal_places=17)
    path, fields = run_multipole_worker(record, command, registry, directory, "multipolar", ranks, mesh, moments)
    return map_result(record, path, DMP_ESP_SRF_File, DMP_ESP_SRF_Stats, fields)


def run_multipole_worker(record, command, registry, directory, stem, ranks, mesh, moments, center=None):
    temporary = type(record) in registry.trial_sources
    write = registry.store_map or temporary
    path = registry.surface_output(directory, stem, temporary=temporary)


    # Only an untranslated source needs an expansion center in the worker.
    targets = {"multipoles": str(moments), "grid": str(mesh), "ranks": ranks}
    if center is not None:
        targets["expansion_center"] = list(center)
    config = directory / (stem + ".yml")
    document = surface_config(command, "MUL_ESP", path, job_targets=targets, store_map=write)
    config.write_text(yaml.safe_dump(document, sort_keys=False))
    run_command(command, ["-c", config])

    # Read the statistics object named by this job's result manifest.
    fields = load_json_or_yaml(str(directory / surface_report(directory)["files"]["statistics"]))
    return path if write else None, fields


def molecular_map(record, command, registry, settings, directory):
    # Serialize the source at its full precision, including its actual expansion sites.
    ranks = [rank for rank in range(record.rank_mask.bit_length()) if record.rank_mask & (1 << rank)]
    center = record.expansion_center
    source = registry.resolve(Molecular_Multipoles, record.molecular_multipoles_id).validated()
    if source.evaluated_through == Molecular_Multipoles.eval_kind.distributed:
        # The stored sum is already centered. Only Psi4 needs translation in the worker.
        if tuple(center) != source.expansion_center:
            raise ValueError("Molecular ESP center differs from the stored sum")
        request = source.as_site().model_dump(mode="json")
        center = None
    else:
        wfn = registry.resolve(Wave_Function, source.wfn_id)
        conf = registry.resolve(Conformation, wfn.conformation_id)
        request = {"charge": registry.resolve(Compound, conf.compound_id).charge, "psi4": source.model_dump(mode="json")}

    # Evaluate at the original mesh vertices with the registered qcp_dens producer.
    inputs = directory / "moments.json"
    inputs.write_text(json.dumps(request, allow_nan=False))
    mesh = registry.surface_input(ISD_SRF_File, record.surface_id, directory)
    path, fields = run_multipole_worker(record, command, registry, directory, "molecular", ranks, mesh,
                                        inputs, center)
    return map_result(record, path, MOL_ESP_SRF_File, MOL_ESP_SRF_Stats, fields)


def trial_input(model, key, file_model, registry, directory):
    # Prefer the exact trial linked by a preceding stage, then a stored file.
    trial = registry.records.get((model, key))
    cached = registry.staging / file_model.__name__ / str(key)
    if trial is None or any(cached.glob("input.*")):
        return registry.surface_input(file_model, key, directory)

    # A statistics-only trial can also be compared after its original registry expired.
    if trial.status != RecordStatus.succeeded:
        raise ValueError(f"Trial {model.__name__} {key} has not succeeded")
    command = (*registry.commands[Producer.DENSITY], "MUL_ESP", "--execute", *registry.replay_options)
    replay = copy(registry)
    replay.trial_sources = {model}
    files, _ = SURFACE_WORKERS[model](trial, command, replay, None, directory)
    return Path(files[file_model.__name__])


def difference_map(record, command, registry, settings, directory):
    # Pass the multipolar potential as the trial and the density potential as the reference.
    if isinstance(record, MOL_vs_DNS_ESP_SRF):
        trial = trial_input(MOL_ESP_SRF, record.mol_map_id, MOL_ESP_SRF_File, registry, directory)
        output, stats = MOL_vs_DNS_ESP_SRF_File, MOL_vs_DNS_ESP_SRF_Stats
    else:
        trial = trial_input(DMP_ESP_SRF, record.dmp_map_id, DMP_ESP_SRF_File, registry, directory)
        output, stats = DMP_vs_DNS_ESP_SRF_File, DMP_vs_DNS_ESP_SRF_Stats
    reference = registry.surface_input(DNS_ESP_SRF_File, record.rho_map_id, directory)
    mesh = registry.surface_input(ISD_SRF_File, record.surface_id, directory)
    path = registry.surface_output(directory, "difference")
    statistics = directory / "difference_statistics.json"
    arguments = ["--surface", mesh, "--trial", trial, "--ref", reference, "--statistics", statistics]
    if registry.store_map:
        arguments.extend(["-o", path])
    run_command(command, arguments)

    # Read statistics computed with the verified surface in the density environment.
    fields = load_json_or_yaml(str(statistics))
    return map_result(record, path if registry.store_map else None, output, stats, fields)


def map_result(record, path, file_model, stats_model, fields):
    # Attach the measured fields to the same row as the compressed values.
    if "avr" in fields:
        fields.setdefault("mean", fields.pop("avr"))
    stats = stats_model.model_validate({"id": record.id, **fields})
    files = {file_model.__name__: str(path)} if path else {}
    return files, {stats_model.__name__: stats}


SURFACE_WORKERS = {
    ISD_SRF: surface,
    DNS_ESP_SRF: density_map,
    DMP_ESP_SRF: multipole_map,
    MOL_ESP_SRF: molecular_map,
    DMP_vs_DNS_ESP_SRF: difference_map,
    MOL_vs_DNS_ESP_SRF: difference_map,
}


def portable_outputs(record, files, run_data, registry, directory):
    # Scratch arrays may feed several comparisons. Only portable files can enter the upload.
    run_data.stats_only = not (registry.store_map or isinstance(record, (ISD_SRF, DNS_ESP_SRF)))
    uploads = {}
    for model, path in files.items():
        path = Path(path)
        if path.suffix == ".npz":
            run_data.registry_files[model] = str(path)
            if run_data.stats_only:
                continue
            from qcp_objects.objects.surface_files import read_surface_file, write_surface_file
            target = directory / path.with_suffix(".json.xz").name
            path = write_surface_file(target, read_surface_file(path))
        uploads[model] = str(path)
    return uploads


def run_surface_job(tracker, record, command, registry, settings):
    # Use the standard result uploader for each stage.
    directory = Path(tracker.working_dir).resolve()
    calculate = SURFACE_WORKERS[type(record)]
    files, sub_entries = {}, {}
    run_data = my_run_data(run_directory=str(directory))
    try:
        products, sub_entries = calculate(record, command, registry, settings, directory)

        # Each density invocation writes one whole-job process-tree report in its own directory.
        reports = list((directory / "results_supp").glob("*_resources.yml"))
        timings = {}
        if reports:
            report, = reports
            usage = yaml.safe_load(report.read_text())
            run_data.resource_usage = resource_summary(usage)
            timings.update(usage.get("import_timings", {}))

        # Older density workers supply stage timings only for the surface itself.
        if isinstance(record, ISD_SRF):
            timings.update(surface_report(directory).get("wall_seconds") or {})
        if timings:
            run_data.resource_usage["timing_list"] = json.dumps(timings)

        # Local copies of registered parents are already available from their file tables.
        tracker.archive_exclusions.append("inputs")
        files = portable_outputs(record, products, run_data, registry, directory)
        record.status = RecordStatus.succeeded
    except Exception as exc:
        tracker.add_error(f"Could not complete {type(record).__name__}: {exc}")
        record.status = RecordStatus.failed
    finally:
        # NPZ is local scratch, even if a calculation or JSON conversion failed.
        tracker.archive_exclusions.extend(str(path.relative_to(directory)) for path in directory.rglob("*.npz"))
    return tracker, job_results(record=record, run_data=run_data,
                                sub_entries=sub_entries, files_for_entries=files)
