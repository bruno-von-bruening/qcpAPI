"""Exercise delivery without any scientific model or server."""
from orm_import.qcAPI_database import RecordStatus
import json
from contextlib import contextmanager
import runpy
import sys

import httpx
from types import SimpleNamespace
from uuid import uuid4

import pytest

from util.run_utils import ClientSettings
from server_external.client import job_batch
from server_external.client.push_results.batch import UploadQueue, write_json


def test_single_transfers_refresh_claim(monkeypatch, tmp_path):
    # Protect downloads and uploads without duplicating the calculation's own polling.
    events = []
    job = SimpleNamespace(worker_id="single")
    group = SimpleNamespace(size=1, keep_workdir=False, retain=lambda *args: None)
    settings = ClientSettings(server_address="local", scratch_dir=str(tmp_path))

    @contextmanager
    def heartbeat(address, jobs, delay):
        assert jobs == [job]
        events.append("start")
        yield
        events.append("stop")

    def load(*args):
        events.append("load")
        return [], {job.worker_id: None}

    def compute(*args):
        events.append("poll")
        yield job, object()

    monkeypatch.setattr(job_batch, "heartbeat", heartbeat)
    monkeypatch.setattr(job_batch, "load_jobs", load)
    monkeypatch.setattr(job_batch, "run_jobs", compute)
    monkeypatch.setattr(job_batch, "process_job_results", lambda *args, **kwargs: events.append("upload"))
    job_batch.process_block(None, [job], group, settings, 100, 60, [])
    assert events == ["start", "load", "stop", "poll", "start", "upload", "stop"]


@pytest.mark.parametrize("command", ["client", "spawn_workers"])
@pytest.mark.parametrize("flag", ["--scratch-dir", "--scratch_dir"])
def test_invalid_scratch_dir_stops_before_startup(tmp_path, capsys, command, flag):
    from qcpAPI.cli import main

    # Neither a missing path nor a regular file can hold job directories.
    config = tmp_path / "client.yml"
    config.write_text("{}")
    for path in (tmp_path / "missing", config):
        with pytest.raises(SystemExit) as error:
            main([command, "-c", str(config), "-p", "part_nokld", flag, str(path)])
        assert error.value.code == 2
        message = capsys.readouterr().err
        assert "--scratch-dir" in message and str(path) in message


def test_prepare_before_compute_and_submit_once(monkeypatch, tmp_path):
    events = []
    jobs = [SimpleNamespace(worker_id=i, record=i) for i in range(3)]

    def prepare(job, *args):
        events.append(("load", job.record))
        tracker = SimpleNamespace(worker_id=job.worker_id, working_dir=tmp_path)
        return tracker, None, None

    def execute(script, tracker, record):
        events.append(("run", record))
        return tracker, SimpleNamespace(record=SimpleNamespace(status=RecordStatus.succeeded))

    # A pool can complete tasks in any order. Each must use its own registry.
    pool = SimpleNamespace(imap_unordered=lambda fn, tasks, chunksize: map(fn, reversed(tasks)))
    group = SimpleNamespace(size=10, keep_workdir=True, registry_for=lambda job: job.worker_id,
                            retain=lambda key, tracker, result: events.append(("retain", key, tracker.worker_id)))
    uploads = SimpleNamespace(stage=lambda tracker, *args: events.append(("stage", tracker.worker_id)),
                              flush=lambda address, **kwargs: events.append("submit"))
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
    monkeypatch.setattr(queue, "submit", lambda address, **kwargs: {second: "transient"})
    with pytest.raises(RuntimeError, match="resume-batch"):
        queue.flush("local")
    assert json.loads(manifest.read_text()) == [{"worker_id": second}]
    assert not (queue.path / first).exists()
    assert (queue.path / second / "result").read_text() == second
    monkeypatch.setattr(queue, "submit", lambda address, **kwargs: {})
    queue.flush("local")
    assert not queue.path.exists()
    assert retained.read_text() == first

@pytest.mark.parametrize("args", [["retry", "--wait"], ["discard"], ["discard", "--offline"]])
def test_recovery_script(tmp_path, monkeypatch, args):
    from server_external.client.push_results import batch

    # Start with a completed result and an unavailable server.
    key = str(uuid4())
    job = SimpleNamespace(record_type="KLD", worker_id=key, record=SimpleNamespace(id=1, timestamp=2))
    queue = UploadQueue.create(tmp_path, [job], "http://testserver")
    script = queue.path / "recover.py"
    folder = queue.path / key
    folder.mkdir()
    (folder / "result").write_bytes(b"output")
    write_json(folder / "ready.json", dict(data={"result": 1}, files=["result"]))
    calls = []

    def upload(url, files, timeout):
        calls.append(url)
        if len(calls) == 1:
            # A lost response requires explicit recovery after the request was sent.
            raise httpx.ReadError("offline")
        item, = json.loads(files[-1][1][1])
        if args[0] == "retry":
            assert files[0][1][1].read() == b"output"
            assert item["data"] == {"result": 1}
        else:
            assert len(files) == 1 and item["discard"] and "data" not in item
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"errors": {}})

    monkeypatch.setattr(httpx, "post", upload)
    with pytest.raises(RuntimeError, match="recover.py"):
        queue.flush("http://testserver")
    assert (folder / "result").read_bytes() == b"output"

    # Execute the generated script. Offline discard must never contact the server.
    waits = []
    monkeypatch.setattr(batch, "sleep", waits.append)
    monkeypatch.setattr(sys, "argv", [str(script), *args])
    if "--wait" in args:
        calls.clear()
    runpy.run_path(str(script))
    assert waits == ([30] if "--wait" in args else [])
    assert len(calls) == (1 if "--offline" in args else 2)
    assert not queue.path.exists()
