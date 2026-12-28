"""Execution and result delivery for a bounded block of claimed jobs."""

from contextlib import contextmanager, nullcontext
from shutil import rmtree
from threading import Event, Thread

import requests

from util.http_util import retry_connect
from orm_import.qcAPI_database import RecordStatus
from server_internal.get.get_ext import return_data
from util.job_warnings import capture_job_warnings
from util.run_utils import ClientSettings
from run_routines.surfaces.run_espcmp import SurfaceTask, run_batch

from .body import execute_job_script, get_next_record, wait_for_job_completion
from .prepare_input import prepare, prefetch
from .push_results import process_job_results
from .push_results.batch import UploadQueue


def claim(address, model, size, *, ids=None, method=None, surfaces=None, tag=None, filters=None):
    """Claim up to size pending jobs, optionally restricting their parent or primary keys."""
    # None allows any ID. An empty selection allows none.
    if ids == [] or surfaces == []:
        return []

    # Mesh and producer filters require the batch endpoint even for one job.
    if size == 1 and surfaces is None and tag is None and not filters:
        job = get_next_record(address, property=model.__name__, method=method, record_id=ids[0] if ids else None)
        return [job] if job else []

    # Reserve rows and fetch their metadata in one request.
    response = retry_connect(requests.post, f"{address}/job_batch/claim/{model.__name__}",
                             json={"ids": ids, "surfaces": surfaces, **({"filters": filters} if filters else {})},
                             params={"method": method, "code_tag": tag, "limit": size}, timeout=60)
    response.raise_for_status()
    return [return_data(**item) for item in response.json()]


@contextmanager
def heartbeat(address, jobs, delay):
    """Refresh all claims until the client finishes submitting the block."""
    # Waiting jobs also need heartbeats while all subprocesses are busy.
    stop = Event()

    def refresh():
        while not stop.wait(max(1, delay)):
            try:
                response = requests.post(f"{address}/job_batch/heartbeat",
                                         json=[job.worker_id for job in jobs], timeout=30)
                response.raise_for_status()
            except requests.RequestException as error:
                print(f"Could not refresh job claims: {error}", flush=True)

    thread = Thread(target=refresh, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def run_core(task):
    """Run one prepared task in a subprocess and return its tracker and result."""
    # Preparation failures follow the same reporting path as calculation failures.
    script, tracker, record, failure = task
    if failure is not None:
        return tracker, failure
    return execute_job_script(script, tracker, record)


def load_jobs(jobs, group, settings: ClientSettings, max_iter):
    """Prepare a block in the client before dispatching any calculation."""
    # Resolve all registries first so shared inputs download only once.
    registries = {job.worker_id: group.registry_for(job) for job in jobs}
    if group.size > 1:
        prefetch(jobs, registries)

    # Attach preparation warnings to the job before dispatch.
    tasks = []
    for job in jobs:
        registry = registries[job.worker_id]
        with capture_job_warnings() as messages:
            tracker, script, failure = prepare(job, registry, settings, max_iter)
        for message in messages:
            tracker.add_warning(message)
        tasks.append((script, tracker, job.record, failure))

    return tasks, registries


def task_groups(tasks):
    # Each surface, table and reference gets its own worker call.
    groups = {}
    for task in tasks:
        script = task[0]
        if isinstance(script, SurfaceTask):
            groups.setdefault(script.batch_key, []).append(script)
        else:
            yield task
    yield from groups.values()


def run_group(group):
    if isinstance(group, list):
        return run_batch(group)
    return [run_core(group)]


def run_jobs(pool, tasks, delay, queued):
    """Yield results to the client as soon as each calculation finishes."""
    if queued:
        # Stage fast results without waiting for slower siblings.
        for results in pool.imap_unordered(run_group, list(task_groups(tasks)), chunksize=1):
            yield from results
    else:
        # Poll a single claim in case another worker finishes it first.
        task, = tasks
        _, tracker, record, _ = task
        future = pool.apply_async(run_core, (task,))
        tracker, result, _ = wait_for_job_completion(tracker, record, future, delay)
        yield tracker, result


@contextmanager
def result_delivery(jobs, settings: ClientSettings, keep_workdir, queued, delay):
    """Upload results immediately or stage them for one submission on exit."""
    address = settings.server_address
    if not queued:
        def direct(tracker, result, warnings):
            # Status polling stops before compression and large result transfers.
            with heartbeat(address, jobs, delay):
                process_job_results(tracker, result, address, tracker.worker_id, do_test=settings.test,
                                    delete_local=not keep_workdir, client_warnings=warnings)
        try:
            yield direct
        except KeyboardInterrupt:
            requests.post(f"{address}/kill_worker/{jobs[0].worker_id}", timeout=30)
            raise
        return

    # Save claims before downloading inputs so interrupted jobs can be released.
    uploads = UploadQueue.create(settings.scratch_dir, jobs, address)
    completed = []

    def stage(tracker, result, warnings):
        uploads.stage(tracker, result, warnings)
        completed.append((result.record.status, tracker.working_dir))

    with heartbeat(address, jobs, delay):
        try:
            yield stage
        finally:
            # Submit finished jobs and release unfinished claims, even on interruption.
            uploads.flush(address)

    # Keep failed test runs available for inspection.
    for status, directory in completed:
        if not keep_workdir and not (settings.test and status == RecordStatus.failed):
            rmtree(directory)
    if settings.test and any(status == RecordStatus.failed for status, _ in completed):
        raise RuntimeError(f"Test calculation failed: {completed}")


def process_block(pool, jobs, group, settings: ClientSettings, max_iter, delay, warnings):
    """Load, compute and upload up to batch_size rows from one table."""

    # A final batch of one still uses the configured queue and recovery policy.
    queued = group.size > 1

    # Start tracking claims before the first download.
    with result_delivery(jobs, settings, group.keep_workdir, queued, delay) as deliver:
        # A queued batch already has a heartbeat. Single jobs start polling after preparation.
        with nullcontext() if queued else heartbeat(settings.server_address, jobs, delay):
            tasks, registries = load_jobs(jobs, group, settings, max_iter)

        try:
            for tracker, result in run_jobs(pool, tasks, delay, queued):
                if result is None:  # Another worker completed this record.
                    continue

                # Match out-of-order results by worker ID before cleanup.
                group.retain(registries[tracker.worker_id], tracker, result)

                # Direct mode uploads now. Batch mode flushes on context exit.
                deliver(tracker, result, warnings)

                warnings.clear()  # Avoid repeating warnings in the next summary.

        except BaseException:
            # Stop active calculations before releasing their claims.
            pool.terminate()
            raise
