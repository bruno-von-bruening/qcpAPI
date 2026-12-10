from pathlib import Path
from tempfile import TemporaryDirectory

from . import *

from orm_import.database_declaration import grid_setup
from util.config import qcAPI_server_config

from .body import get_next_record, run_job
from .push_results import process_job_results, populate_kld
from .util import cd
from .registry import ChainRegistry
from .prepare_input import prepare_kld_script
from util.job_warnings import capture_job_warnings


# I already have a function for that somewhere else!! Use the old one!
def identify_property(prop: str | type[SQLModel]) -> type[SQLModel]:
    if isinstance(prop, SQLModelMetaclass):
        return prop
    if prop.lower() in {"kld", "kld_calculation"}:
        from qcp_orm.linked_tables.linked_tables import KLD_calculation

        return KLD_calculation
    return get_object_for_tag(get_unique_tag(prop))


def get_from_old_results(record, grid, registry, worker_id, meta_info):
    tracker = Tracker(record_type=type(record), main_record_id=record.part_id,
                      worker_id=worker_id, **meta_info)
    Path(tracker.working_dir).mkdir(exist_ok=True)
    with cd(tracker.working_dir):
        script = prepare_kld_script(tracker, record, registry, grid)
        return tracker, script()


def main_single(
    data: return_data, meta_info: dict, max_iter: int, delay: float,
    do_test: bool, registry: ChainRegistry,
) -> tuple[Tracker, job_results | None]:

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
    mem_GB: float,
    max_iter: int,
    delay: float,
    target_dir: pdtc_directory | None = None,
    do_test: bool = False,
    property_chain: str | type[SQLModel] | list[str | type[SQLModel]] = 'wfn',
    method: str | None = None,
):
    """Process queued jobs and prepare any requested follow-up from each successful job."""
    properties = property_chain if isinstance(property_chain, list) else [property_chain]
    chain = [identify_property(prop) for prop in properties]
    if not chain:
        raise ValueError("Provide at least one property.")
    if len(chain) > 1 and chain != [ElectrostaticPartitioning, identify_property("kld")]:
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
            data = get_next_record(address, method=method, property=get_unique_tag(property_chain[0]))
            if data is None:
                return False
            with TemporaryDirectory(dir=meta_info["target_dir"]) as staging:
                registry = ChainRegistry(address, Path(staging))
                for entry in data.sub_entries.values():
                    registry.register(entry)

                # A queued KLD already has a grid. A follow-up KLD needs to be populated.
                queued_kld = type(data.record).__name__ == "KLD_calculation"
                if queued_kld:
                    kld = data.record
                    grid = registry.resolve(grid_setup, kld.grid_hash)
                elif len(property_chain) > 1:
                    grid = grid_setup()
                    kld = property_chain[1](part_id=data.record.id, grid_hash=grid.grid_hash)
                    populate_kld(address, kld, grid)

                # Compute each step and submit it before moving to the next calculation.
                for index, _ in enumerate(property_chain):
                    if index == 0 and not queued_kld:
                        tracker, result = main_single(data, meta_info, max_iter, delay, do_test, registry)
                        if result is None:
                            return True
                    else:
                        if index > 0 and kld.status == RecordStatus.succeeded:
                            break
                        tracker, result = get_from_old_results(kld, grid, registry, data.worker_id, meta_info)

                    # Stage the next step's inputs before result submission removes the scratch directory.
                    record = result.record if isinstance(result, job_results) else result
                    succeeded = record.status == RecordStatus.succeeded
                    if succeeded and isinstance(result, job_results):
                        registry.register_completed(record)
                        if index + 1 < len(property_chain):
                            for entry in result.sub_entries.values():
                                if isinstance(entry, SQLModel):
                                    registry.register(entry)
                            registry.stage_files()

                    process_job_results(tracker, result, address, tracker.worker_id, do_test=do_test,
                                        client_warnings=client_warnings)
                    client_warnings.clear()
                    if not succeeded:
                        break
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
            if not main_core(chain, client_warnings):
                return
