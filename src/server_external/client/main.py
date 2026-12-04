from pathlib import Path
from tempfile import TemporaryDirectory

from . import *

from util.config import qcAPI_server_config

from .body import get_next_record, run_job
from .push_results import process_job_results, populate_kld, push_kld_result
from .util import cd
from .registry import ChainRegistry
from .prepare_input import prepare_kld_script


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
    if len(chain) > 1 and chain != [Hirshfeld_Partitioning, identify_property("kld")]:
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

    def main_core(property_chain: list[type[SQLModel]]) -> bool:
        data = None
        try:
            data = get_next_record(address, method=method, property=get_unique_tag(property_chain[0]))
            if data is None:
                return False
            with TemporaryDirectory(dir=meta_info["target_dir"]) as staging:
                registry = ChainRegistry(address, Path(staging))
                # KLD uses a composite key and its dedicated result upload path.
                if type(data.record).__name__ == "KLD_calculation":
                    from orm_import.database_declaration import grid_setup

                    for entry in data.sub_entries.values():
                        registry.register(entry)
                    grid = registry.resolve(grid_setup, data.record.grid_hash)
                    tracker, result = get_from_old_results(
                        data.record, grid, registry, data.worker_id, meta_info
                    )
                    push_kld_result(address, result, tracker)
                    return True
                if len(property_chain) > 1:
                    from orm_import.database_declaration import grid_setup

                    grid = grid_setup()
                    kld = property_chain[1](part_id=data.record.id, grid_hash=grid.grid_hash)
                    populate_kld(address, kld, grid)
                for index, _ in enumerate(property_chain):
                    if index == 0:
                        for entry in data.sub_entries.values():
                            registry.register(entry)
                        tracker, result = main_single(data, meta_info, max_iter, delay, do_test, registry)
                        if result is None:
                            return True
                        succeeded = result.record.status == RecordStatus.succeeded
                        if succeeded:
                            registry.register_completed(result.record)
                        if succeeded and index + 1 < len(property_chain):
                            for entry in result.sub_entries.values():
                                if isinstance(entry, SQLModel):
                                    registry.register(entry)
                            registry.stage_files()
                        with cd(tracker.working_dir):
                            process_job_results(tracker, result, address, tracker.worker_id, do_test=do_test)
                        if not succeeded:
                            break
                    else:
                        if kld.status != RecordStatus.succeeded:
                            tracker, result = get_from_old_results(kld, grid, registry, data.worker_id, meta_info)
                            push_kld_result(address, result, tracker)
            return True
        except KeyboardInterrupt:
            if data is not None:
                requests.post(f"{address}/kill_worker/{data.worker_id}")
            raise

    if mp.get_start_method(allow_none=True) is None:
        mp.set_start_method("spawn")
    while True:
        if not main_core(chain):
            return
