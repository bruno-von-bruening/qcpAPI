"""One client loop for all supported calculations and property chains."""

import multiprocessing as mp
import os

from util.server_communication import check_server, normalize_address
from util.run_utils import ClientSettings

from . import SQLModel, pdtc_directory, pdtc_file
from .job_batch import process_block
from .density import DENSITY_EVAL, density_batches
from .registry import esp_grid_directory, registry_directory, trim_esp_grids
from .workflow import JobGroup, configure_chain, iter_job_batches


def main(
    config_file: pdtc_file,
    num_threads: int,
    mem_GB: float | None,
    max_iter: int,
    delay: float,
    scratch_dir: pdtc_directory | None = None,
    do_test: bool = False,
    property_chain: str | type[SQLModel] | list[str | type[SQLModel]] = 'wfn',
    method: str | None = None,
    record_ids: list[str] | None = None,
    keep_workdir: bool = False,
    automatic: bool = False,
    evaluation_grid: str | None = None,
    batch_size: int = 1,
    num_subworkers: int = 1,
    filters: dict | None = None,
    output: dict | None = None,
) -> None:
    """Finish each batch and its follow-ups before claiming more jobs.

    With automatic enabled, part requests KLD for stockholder fits and
    adds DMP for BS-ISA. Explicit chains select their own follow-ups.
    """

    # Resolve every worker before reserving jobs.
    chain, method, config, commands = configure_chain(property_chain, method, config_file)
    address = normalize_address(config.address)
    check_server(address)

    # Thread and memory limits apply per subprocess.
    settings = ClientSettings(
        server_address=address,
        scratch_dir=os.path.realpath(scratch_dir or os.getcwd()),
        num_threads=num_threads,
        memory_GB=mem_GB,
        test=do_test,
        output={**config.output.model_dump(), **(output or {})},
        config_file=os.path.realpath(config_file),
    )

    # The generator stops on an empty queue or after the last requested ID.
    with (
        esp_grid_directory(settings.scratch_dir, chain) as grids,
        mp.get_context("spawn").Pool(processes=num_subworkers) as pool,
    ):
        if chain == [DENSITY_EVAL]:
            if evaluation_grid or filters or method:
                raise ValueError("density_eval uses the grids and methods of queued jobs")
            for block, group, messages in density_batches(address, commands, settings, batch_size, record_ids, keep_workdir):
                process_block(pool, block, group, settings, max_iter, delay, messages)
            return

        for (job, id, tags), messages in iter_job_batches(
            address, chain, commands, method, record_ids, batch_size, filters
        ):

            # Keep cached inputs until the last follow-up finishes.
            with registry_directory(settings.scratch_dir) as staging:
                # JobGroup tracks successful parents and the inputs their children need.
                group = JobGroup(
                    address, chain, commands, staging, batch_size,
                    automatic=automatic, evaluation_grid=evaluation_grid, keep_workdir=keep_workdir,
                    esp_grids=grids,
                )

                # Selected IDs may include completed parents with pending children.
                for block in group.blocks(job, id, tags):
                    # Wait for each upload before requesting dependent rows.
                    process_block(pool, block, group, settings, max_iter, delay, messages)

            # Evict only after all map and KLD consumers have finished.
            trim_esp_grids(grids)
