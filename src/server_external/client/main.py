from pathlib import Path
from tempfile import TemporaryDirectory

from . import *

from orm_import.database_declaration import grid_setup, KLD_calculation
from util.config import qcAPI_server_config

from .body import get_next_record, run_job
from .push_results import process_job_results
from .util import cd, get_python_exc_and_script
from .registry import ChainRegistry
from run_routines.part.run_partitioning import read_horton_manifest
from util.code_version import populate_code_tag
from util.job_warnings import capture_job_warnings


def claim_followup_kld(registry, config, part, grid):
    # Populate the grid and get the exact KLD ID, including on an idempotent retry.
    address = registry.address
    response = requests.post(f"{address}/populate/grid_setup", json={"records": [grid.model_dump(mode="json")]},
                             timeout=30)
    response.raise_for_status()
    inputs = {"partitioning_id": part.id, "grid_id": grid.grid_hash,
              "code_tag": populate_code_tag(address, get_python_exc_and_script(config, "qcp_dens"))}

    # Apply normal population rules, including reuse across producer versions.
    response = requests.post(f"{address}/populate/KLD_calculation",
                             json={"records": [inputs]}, timeout=30)
    response.raise_for_status()
    population = response.json()
    ids = population["ids"]
    record_id, = ids["succeeded"] + ids["omitted"]

    if ids["omitted"]:
        print_flush(population["message"])
        if registry.resolve(KLD_calculation, record_id).code_tag != inputs["code_tag"]:
            return None

    # Claim only our follow-up. A competing worker may already own or have completed it.
    return get_next_record(address, property="KLD_calculation", method=None, record_id=record_id,
                           for_production=False)


def main_single(
    data: return_data, meta_info: dict, max_iter: int, delay: float,
    do_test: bool, registry: ChainRegistry,
) -> tuple[Tracker, job_results | None]:

    # Horton and KLD enter a systemd memory scope only for an explicit limit.
    horton = isinstance(data.record, ElectrostaticPartitioning) and data.record.method in ("LISA", "MBIS")
    if meta_info.get("memory_GB") is None and not horton and not isinstance(data.record, KLD_calculation):
        meta_info = {**meta_info, "memory_GB": 4}
    tracker = Tracker(
        record_type=type(data.record),
        worker_id=data.worker_id,
        main_record_id=get_primary_key(data.record),
        **meta_info,
    )

    Path(tracker.working_dir).mkdir(exist_ok=True)
    with cd(tracker.working_dir):
        tracker, results, job_already_done = run_job(tracker, data, max_iter, delay, do_test, registry)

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
    if len(chain) > 1 and chain != [ElectrostaticPartitioning, KLD_calculation]:
        raise ValueError("The supported follow-up chain is 'part kld'.")

    address = qcAPI_server_config(config_file).address
    meta_info = dict(
        server_address=address,
        target_dir=os.path.realpath(target_dir or os.getcwd()),
        num_threads=num_threads,
        memory_GB=mem_GB,
        test=do_test,
        config_file=os.path.realpath(config_file),
    )

    def main_core(property_chain: list[type[SQLModel]], client_warnings) -> bool:
        data = None
        try:
            data = get_next_record(address, method=method, property=get_unique_tag(property_chain[0]), record_id=record_id)
            if data is None:
                return False
            with TemporaryDirectory(dir=meta_info["target_dir"]) as staging:
                registry = ChainRegistry(address, Path(staging), join_kld=len(property_chain) > 1)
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
                    data = claim_followup_kld(registry, config_file, part, grid)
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
