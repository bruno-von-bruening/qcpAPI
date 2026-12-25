from pathlib import Path

from . import *

from orm_import.database_declaration import grid_setup, KLD
from util.config import load_worker_config
from util.http_util import check_address

from .body import get_next_record, run_job
from .push_results import process_job_results
from .util import DENSITY_COMMANDS, PROPERTY_WORKERS, cd, worker_commands
from receiver.get_request import get_row
from run_routines.surfaces.workflow import SURFACE_WORKERS
from .registry import ChainRegistry, registry_directory
from run_routines.part.run_partitioning import read_horton_manifest
from util.code_version import populate_code_tag
from util.job_warnings import capture_job_warnings


def claim_followup_kld(registry, part, grid):
    # Populate the grid and get the exact KLD ID, including on an idempotent retry.
    address = registry.address
    response = requests.post(f"{address}/populate/grid_setup", json={"records": [grid.model_dump(mode="json")]},
                             timeout=30)
    response.raise_for_status()
    inputs = {"partitioning_id": part.id, "grid_id": grid.grid_hash,
              "code_tag": populate_code_tag(address, registry.commands["qcp_dens"])}

    # Apply normal population rules, including reuse across producer versions.
    response = requests.post(f"{address}/populate/KLD",
                             json={"records": [inputs]}, timeout=30)
    response.raise_for_status()
    population = response.json()
    ids = population["ids"]
    record_id, = ids["succeeded"] + ids["omitted"]

    if ids["omitted"]:
        print_flush(population["message"])
        if registry.resolve(KLD, record_id).code_tag != inputs["code_tag"]:
            return None

    # Claim only our follow-up. A competing worker may already own or have completed it.
    return get_next_record(address, property="KLD", method=None, record_id=record_id,
                           for_production=False)


def claim_surface_kld(registry, surface_id, reference):
    # Use only successful ESP quadratures and stockholder fits for the same wave function.
    if reference is None:
        response = get_row(registry.address, DNS_ESP_SRF.__name__, ids="all",
                           filters={"surface_id": surface_id, "status": RecordStatus.succeeded.value})
        references = [DNS_ESP_SRF(**row) for row in json.loads(response["json"])["record"]]
    else:
        references = [reference]
    if not references:
        return
    # The server pairs each grid with eligible stockholder fits on its wave function.
    tag = populate_code_tag(registry.address, registry.commands["qcp_dens"])
    by_grid = {row.grid_id: row for row in references if row.eval_type == "grid"}
    for grid_id, row in by_grid.items():
        sampled = registry.staging / f"density-{grid_id}.npz"
        if sampled.is_file():
            registry.sampled_densities[row.wave_function_id, grid_id] = sampled
        response = requests.post(f"{registry.address}/populate/KLD",
                                 json={"code_tag": tag, "density_map_id": row.id}, timeout=30)
        response.raise_for_status()
        population = response.json()
        print_flush(population["message"])
        ids = population["ids"]
        for key in ids["succeeded"] + ids["omitted"]:
            if key in ids["omitted"] and registry.resolve(KLD, key).code_tag != tag:
                continue
            job = get_next_record(registry.address, property="KLD", method=None, record_id=key)
            if job is not None:
                yield job


def claim_surface_jobs(registry, stages, surface_id, reference):
    # Populate one stage at a time so comparisons see the committed input maps.
    for model in stages:
        if model is KLD:
            yield from claim_surface_kld(registry, surface_id, reference)
            continue

        worker, = PROPERTY_WORKERS[model]
        tag = populate_code_tag(registry.address, registry.commands[worker])
        response = requests.post(f"{registry.address}/populate/{model.__name__}", params={"ids": surface_id},
                                 json={"code_tag": tag}, timeout=30)
        response.raise_for_status()
        print_flush(response.json()["message"])

        # Include explicitly queued rank and centre choices on this mesh, with an atomic claim per row.
        rows = get_row(registry.address, model.__name__, ids="all",
                       filters={"surface_id": surface_id, "status": RecordStatus.pending.value})
        for row in json.loads(rows["json"])["record"]:
            if row["code_tag"] != tag:
                continue
            job = get_next_record(registry.address, property=model.__name__, record_id=row["id"], method=None)
            if job is not None:
                yield job


def main_single(
    data: return_data, meta_info: dict, max_iter: int, delay: float,
    do_test: bool, registry: ChainRegistry, pool=None,
) -> tuple[Tracker, job_results | None]:

    # Workers using systemd memory scopes inherit a cap only when the client supplies one.
    horton = isinstance(data.record, ElectrostaticPartitioning) and data.record.method in ("LISA", "MBIS")
    density_worker = any(worker in DENSITY_COMMANDS for worker in PROPERTY_WORKERS.get(type(data.record), ()))
    if meta_info.get("memory_GB") is None and not (horton or density_worker or isinstance(data.record, KLD)):
        meta_info = {**meta_info, "memory_GB": 4}
    tracker = Tracker(
        record_type=type(data.record),
        worker_id=data.worker_id,
        main_record_id=get_primary_key(data.record),
        **meta_info,
    )

    Path(tracker.working_dir).mkdir(exist_ok=True)
    with cd(tracker.working_dir):
        tracker, results, job_already_done = run_job(tracker, data, max_iter, delay, do_test, registry, pool)

    if job_already_done:
        print_flush("Job already completed by another worker. Requesting the next job.")
        return tracker, None
    return tracker, results


def main(
    config_file: pdtc_file,
    num_threads: int,
    mem_GB: float | None,
    max_iter: int,
    delay: float,
    target_dir: pdtc_directory | None = None,
    do_test: bool = False,
    property_chain: str | type[SQLModel] | list[str | type[SQLModel]] = 'wfn',
    method: str | None = None,
    record_id: str | int | None = None,
    keep_workdir: bool = False,
):
    """Process queued jobs and prepare any requested follow-up from each successful job."""
    properties = property_chain if isinstance(property_chain, list) else [property_chain]
    chain = [get_object_for_tag(prop) for prop in properties]
    if not chain:
        raise ValueError("Provide at least one property.")
    join_maps = len(chain) > 1 and chain[0] in SURFACE_WORKERS and all(
        model in SURFACE_WORKERS or model is KLD for model in chain)
    if join_maps and KLD in chain and DNS_ESP_SRF not in chain:
        raise ValueError("Include density_esp before KLD to select its integration grid")
    if join_maps:
        stage_order = {ISD_SRF: 0, DNS_ESP_SRF: 1, MOL_ESP_SRF: 1, DMP_ESP_SRF: 1,
                       MOL_vs_DNS_ESP_SRF: 2, DMP_vs_DNS_ESP_SRF: 2, KLD: 2}
        if len(set(chain)) != len(chain) or chain != sorted(chain, key=stage_order.get):
            raise ValueError("Request each surface stage once in dependency order")
    elif len(chain) > 1 and chain != [ElectrostaticPartitioning, KLD]:
        raise ValueError("Choose surface stages in dependency order or 'part kld'.")

    # Load the local worker configuration and its imports before contacting the server.
    config = load_worker_config(config_file)
    tags = []
    for model in chain:
        workers = PROPERTY_WORKERS.get(model, ())
        if model is ElectrostaticPartitioning and method:
            workers = ("camcasp",) if method.upper() in {"GDMA", "BSISA"} else ("horton",)
        tags.extend(workers)
    commands = worker_commands(config, tags)

    # Contact the server only after all requested stages have local commands.
    address = config.address
    check_address(address)

    meta_info = dict(
        server_address=address,
        target_dir=os.path.realpath(target_dir or os.getcwd()),
        num_threads=num_threads,
        memory_GB=mem_GB,
        test=do_test,
        config_file=os.path.realpath(config_file),
    )

    def run_surface_chain(registry, first, client_warnings, pool):
        # A completed lead can resume a chain when another stage is added or retried.
        if first is None:
            lead = registry.resolve(chain[0], int(record_id))
            if lead.status != RecordStatus.succeeded:
                return False
        else:
            lead = first.record
        surface_id = lead.id if isinstance(lead, ISD_SRF) else lead.surface_id

        # Upload each stage before populating its children. Keep local inputs available to later jobs.
        def jobs():
            if first is not None:
                yield first
            reference = lead if isinstance(lead, DNS_ESP_SRF) else None
            yield from claim_surface_jobs(registry, chain[1:], surface_id, reference)

        for job in jobs():
            for entry in job.sub_entries.values():
                registry.register(entry)
            try:
                tracker, result = main_single(job, meta_info, max_iter, delay, do_test, registry, pool)
            except KeyboardInterrupt:
                requests.post(f"{address}/kill_worker/{job.worker_id}")
                raise
            if result is None:
                break
            succeeded = result.record.status == RecordStatus.succeeded
            if succeeded:
                for model, path in result.files_for_entries.items():
                    registry.retain_map_output(model, result.record.id, path)
            process_job_results(tracker, result, address, tracker.worker_id, do_test=do_test,
                                delete_local=not keep_workdir, client_warnings=client_warnings)
            client_warnings.clear()
            if job is first and not succeeded:
                break
        return True

    def main_core(property_chain: list[type[SQLModel]], client_warnings) -> bool:
        data = None
        try:
            data = get_next_record(address, method=method, property=get_unique_tag(property_chain[0]), record_id=record_id)
            if data is None and not (join_maps and record_id is not None):
                return False
            with registry_directory(meta_info["target_dir"], data.worker_id if data else None) as staging:
                registry = ChainRegistry(address, staging, commands=commands,
                                         join_kld=KLD in property_chain[1:], join_maps=join_maps)
                if join_maps:
                    first, data = data, None
                    with mp.Pool(1) as pool:
                        return run_surface_chain(registry, first, client_warnings, pool)
                for entry in data.sub_entries.values():
                    registry.register(entry)

                # Execute and submit every claimed job through the same worker routine.
                while data is not None:
                    tracker, result = main_single(data, meta_info, max_iter, delay, do_test, registry)
                    if result is None:
                        break

                    # Preserve the successful partitioning inputs before its directory is cleaned up.
                    part = result.record
                    followup = (len(property_chain) > 1 and isinstance(part, ElectrostaticPartitioning)
                                and part.status == RecordStatus.succeeded and ISA_Weights.__name__ in result.sub_entries)
                    if followup:
                        registry.register_completed(part)
                        for entry in result.sub_entries.values():
                            if isinstance(entry, SQLModel):
                                registry.register(entry)
                        retained_inputs = registry.stage_files(keep_sources=keep_workdir)
                        tracker.archive_exclusions.extend(retained_inputs)
                        # Join KLD to the quadrature on which Horton actually sampled this density.
                        grid = grid_setup()
                        if density := result.run_data.files.get("density"):
                            manifest = read_horton_manifest(Path(tracker.working_dir))
                            grid = grid_setup.from_horton_grid(manifest["settings"]["grid"])
                            registry.stage_density(part.wave_function_id, grid.grid_hash, Path(density))
                    process_job_results(tracker, result, address, tracker.worker_id, do_test=do_test,
                                        delete_local=not keep_workdir, client_warnings=client_warnings)
                    if not followup:
                        break

                    # Give the follow-up its own worker and warning collection.
                    client_warnings.clear()
                    registry.register(grid)
                    data = claim_followup_kld(registry, part, grid)
            return True
        except KeyboardInterrupt:
            if data is not None:
                requests.post(f"{address}/kill_worker/{data.worker_id}")
            raise

    if mp.get_start_method(allow_none=True) is None:
        mp.set_start_method("spawn")
    while True:
        # Include diagnostics from claiming and decoding the record before its tracker exists.
        with capture_job_warnings() as client_warnings:
            if not main_core(chain, client_warnings) or record_id is not None:
                return
