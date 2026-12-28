"""Run each client workflow through the same worker pool."""

from contextlib import closing
import multiprocessing as mp

from util.config import qcAPI_worker_config
from util.run_utils import ClientSettings

from .job_batch import process_block
from .workflow import configure_chain, workflow_batches


def worker_pool(size):
    # Isolate calculations from the client's working directory and logging.
    return mp.get_context("spawn").Pool(processes=size)


def main(config: qcAPI_worker_config, *, property_chain="wfn", method=None, record_ids=None,
         automatic=False, evaluation_grid=None, filters=None):
    # Resolve every local worker before contacting the server or claiming jobs.
    chain, method, commands = configure_chain(property_chain, method, config)
    settings = ClientSettings.from_config(config)
    config.check_server()

    # Release the pool before removing cached inputs, including on interruption.
    options = config.client
    batches = workflow_batches(chain, method, commands, settings, options, record_ids=record_ids,
                               filters=filters, automatic=automatic, evaluation_grid=evaluation_grid)
    with closing(batches), worker_pool(options.num_subworkers) as pool:
        for block, group, messages in batches:
            process_block(pool, block, group, settings, options.max_iter, options.delay, messages)
