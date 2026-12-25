"""Exercise delivery without any scientific model or server."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from util.run_utils import ClientSettings
from server_external.client import job_batch
from server_external.client.push_results.batch import UploadQueue, write_json


def test_prepare_before_compute_and_submit_once(monkeypatch, tmp_path):
    events = []
    jobs = [SimpleNamespace(worker_id=i, record=i) for i in range(3)]

    def prepare(job, *args):
        events.append(("load", job.record))
        tracker = SimpleNamespace(worker_id=job.worker_id, working_dir=tmp_path)
        return tracker, None, None

    def execute(script, tracker, record):
        events.append(("run", record))
        return tracker, SimpleNamespace(record=SimpleNamespace(status=1))

    # A pool can complete tasks in any order. Each must use its own registry.
    pool = SimpleNamespace(imap_unordered=lambda fn, tasks, chunksize: map(fn, reversed(tasks)))
    group = SimpleNamespace(size=10, keep_workdir=True, registry_for=lambda job: job.worker_id,
                            retain=lambda key, tracker, result: events.append(("retain", key, tracker.worker_id)))
    uploads = SimpleNamespace(stage=lambda tracker, *args: events.append(("stage", tracker.worker_id)),
                              flush=lambda address: events.append("submit"))
    monkeypatch.setattr(job_batch, "prepare", prepare)
    monkeypatch.setattr(job_batch, "prefetch", lambda *args: events.append("fetch"))
    monkeypatch.setattr(job_batch, "execute_job_script", execute)
    monkeypatch.setattr(UploadQueue, "create", lambda *args: uploads)
    settings = ClientSettings(server_address="local", scratch_dir=str(tmp_path))
    job_batch.process_block(pool, jobs, group, settings, 100, 60, [])
    expected = ["fetch", ("load", 0), ("load", 1), ("load", 2)]
    for key in (2, 1, 0):
        expected.extend([("run", key), ("retain", key, key), ("stage", key)])
    assert events == [*expected, "submit"]


def test_partial_acknowledgement_preserves_dependencies(tmp_path, monkeypatch):
    # Both jobs have a staged file. The job registry keeps an independent link.
    queue = UploadQueue(tmp_path / "uploads")
    queue.path.mkdir()
    first, second = [str(uuid4()) for _ in range(2)]
    manifest = queue.path / "claims.json"
    write_json(manifest, [{"worker_id": first}, {"worker_id": second}])
    for key in (first, second):
        directory = queue.path / key
        directory.mkdir()
        (directory / "result").write_text(key)
        write_json(directory / "ready.json", {"files": ["result"]})
    retained = tmp_path / "retained"
    retained.hardlink_to(queue.path / first / "result")

    # Retry only the rejected job and clean up once the server accepts it.
    monkeypatch.setattr(queue, "submit", lambda address: {second: "transient"})
    with pytest.raises(RuntimeError, match="resume-batch"):
        queue.flush("local")
    assert json.loads(manifest.read_text()) == [{"worker_id": second}]
    assert not (queue.path / first).exists()
    assert (queue.path / second / "result").read_text() == second
    monkeypatch.setattr(queue, "submit", lambda address: {})
    queue.flush("local")
    assert not queue.path.exists()
    assert retained.read_text() == first
