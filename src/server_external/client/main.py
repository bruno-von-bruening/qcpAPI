"""Run each client workflow through the same worker pool."""

import multiprocessing as mp

from util.config import qcAPI_worker_config
from util.run_utils import ClientSettings

from .job_batch import process_block
from .density import DENSITY_EVAL, density_batches
from .registry import esp_grid_directory, registry_directory, trim_esp_grids
from .workflow import JobGroup, configure_chain, iter_job_batches


def main(config: qcAPI_worker_config, *, property_chain="wfn", method=None, record_ids=None,
         automatic=False, evaluation_grid=None, filters=None):
    # Resolve every local worker before contacting the server or claiming jobs.
    chain, method, commands = configure_chain(property_chain, method, config)
    settings = ClientSettings.from_config(config)
    config.check_server()

    address, options = settings.server_address, config.client
    batch_size, num_subworkers = options.batch_size, options.num_subworkers
    keep_workdir = options.keep_workdir

    # The generator stops on an empty queue or after the last requested ID.
    with (
        esp_grid_directory(settings.scratch_dir, chain) as grids,
        mp.get_context("spawn").Pool(processes=num_subworkers) as pool,
    ):
        if chain == [DENSITY_EVAL]:
            if evaluation_grid or filters or method:
                raise ValueError("density_eval uses the grids and methods of queued jobs")
            for block, group, messages in density_batches(address, commands, settings, batch_size, record_ids, keep_workdir):
                process_block(pool, block, group, settings, options.max_iter, options.delay, messages)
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
                    process_block(pool, block, group, settings, options.max_iter, options.delay, messages)

            # Evict only after all map and KLD consumers have finished.
            trim_esp_grids(grids)
