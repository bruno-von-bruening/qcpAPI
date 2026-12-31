"""Exercise simultaneous HTTP requests against a file-backed SQLite queue."""
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import UUID

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, create_engine

from orm_import.database_declaration import Code, Compound, Conformation, ISD_SRF, Wave_Function
from orm_import.qcAPI_database import RecordStatus, Worker
from server_external.launch_server import app_setup
from server_external.client.push_results.batch import UploadQueue, write_json
from server_internal import job_batch
from server_internal.get.get_ext import return_data
from server_internal.fill import uploads
from server_internal.populate import populate
from server_internal.worker_claims import expire_claims, monitor_claims
from util.config import DEFAULT_WORKER_TIMEOUT
from util.config import qcAPI_storage_info
from util.sqlite_connections import BUSY_TIMEOUT_SECONDS, existing_database


@pytest.fixture
def queue(tmp_path, request):
    # Use distinct database connections so the requests compete for a real SQLite lock.
    path = tmp_path / "jobs.db"
    app = app_setup(path, qcAPI_storage_info(storage_root_directory=str(tmp_path)),
                    worker_timeout=getattr(request, "param", DEFAULT_WORKER_TIMEOUT))
    engine = create_engine(f"sqlite:///{path}")
    try:
        with TestClient(app) as api, Session(engine) as db:
            code = Code(code="fixture", reported_version="1")
            compound = Compound(inchikey="helium", elements=["He"], bonds=[])
            geom = Conformation(compound_id=compound.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
            wfn = Wave_Function(method="hf", basis="sto-3g", conformation_id=geom.id,
                                code_tag=code.tag, status=RecordStatus.succeeded)
            db.add_all([code, compound, geom, wfn])
            db.flush()
            inputs = dict(wave_function_id=wfn.id, code_tag=code.tag)
            db.add_all(ISD_SRF(id=i, spacing=i / 10, **inputs) for i in range(1, 5))
            db.commit()
            yield api, engine, inputs
    finally:
        engine.dispose()


def test_density_claims_isolate_grids_and_exclude_busy_pairs(queue):
    from orm_import.database_declaration import ElectrostaticPartitioning, FCHK_File, grid_setup

    # Two independent grids with two fits each. Also include an ineligible CamCASP job.
    api, engine, inputs = queue
    wave = inputs["wave_function_id"]
    grids = [grid_setup(), grid_setup.from_horton_grid()]
    with Session(engine) as session:
        session.add_all(grids)
        session.add(FCHK_File(id=wave, file_name="he.fchk", size=1, size_unit="KB"))
        for grid in grids:
            for method in ("GISA", "MBIS"):
                session.add(ElectrostaticPartitioning(method=method, grid_id=grid.grid_hash, **inputs))
        session.add(ElectrostaticPartitioning(method="BSISA", **inputs))
        keys = {grid.grid_hash for grid in grids}
        session.commit()

    # Each simultaneous request gets a different pair even with competing sibling jobs.
    path = "/job_batch/density_eval"
    assert api.post(path, json={"wave_ids": ["other"]}).json() == []
    barrier = Barrier(2)

    def claim(_):
        barrier.wait()
        job, = api.post(path, json={"wave_ids": [wave]}).json()
        return job["record"]["grid_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(claim, range(2))) == keys
    assert api.post(path, json={}).json() == []
    assert api.post(path, json={"keys": [[wave, grid] for grid in keys]}).json() == []


def test_density_claims_require_ready_mesh_and_esp_support(queue):
    from orm_import.database_declaration import DNS_ESP_SRF, FCHK_File, ISD_SRF_File, grid_setup

    # The same wave function has two queued ESPs, but only one complete mesh.
    api, engine, inputs = queue
    wave = inputs["wave_function_id"]
    grid = grid_setup()
    with Session(engine) as session:
        session.add(grid)
        session.add(FCHK_File(id=wave, file_name="he.fchk", size=1, size_unit="KB"))
        session.get(ISD_SRF, 2).status = RecordStatus.succeeded
        session.add(ISD_SRF_File(id=2, file_name="surface.json.xz", size=1, size_unit="KB"))
        for key in (1, 2):
            session.add(DNS_ESP_SRF(surface_id=key, grid_id=grid.grid_hash, **inputs))
        session.commit()

    # A legacy client cannot process an ESP. New clients only claim the ready map.
    url = "/job_batch/density_eval"
    assert api.post(url, json={}).json() == []
    job, = api.post(url, params={"include_esp": True}, json={"wave_ids": [wave]}).json()
    assert job["record_type"] == DNS_ESP_SRF.__name__
    assert job["record"]["surface_id"] == 2
    assert api.post(url, params={"include_esp": True}, json={}).json() == []


def age_claims(engine, *jobs):
    # Age both ends of each reservation, as if no heartbeat had arrived since yesterday.
    with Session(engine) as db:
        for job in jobs:
            worker = db.get(Worker, UUID(job["worker_id"]))
            row = db.get(ISD_SRF, job["record"]["id"])
            worker.timestamp = row.timestamp = worker.timestamp - 86400
        db.commit()


def test_progress_counts_recent_claims_per_table(queue):
    # Mix single and batch claims, leaving one stale claim in the database.
    api, engine, _ = queue
    single = api.get("/get_next/ISD_SRF?record_id=1").json()
    batch = api.post("/job_batch/claim/ISD_SRF", json={"ids": [2, 3]}).json()
    age_claims(engine, single)

    # The activity window applies only to claims for the selected table.
    assert len(batch) == 2
    assert api.get("/info/ISD_SRF").json()["recently_active_workers"] == 2
    assert api.get("/info/ISD_SRF?delay=172800").json()["recently_active_workers"] == 3
    assert api.get("/info/Wave_Function").json()["recently_active_workers"] == 0


def test_retry_priority_and_expired_upload(queue):
    api, engine, inputs = queue
    old = api.get("/get_next/ISD_SRF?record_id=1").json()
    batch = api.post("/job_batch/claim/ISD_SRF", json={"ids": [2, 3]}).json()
    age_claims(engine, old, *batch)

    # Renew one claim. Leave the other two to expire together.
    assert api.post("/job_batch/heartbeat", json=[batch[1]["worker_id"]]).json() == 1
    assert expire_claims(engine, 600) == 2
    assert expire_claims(engine, 600) == 0
    counts = api.get("/info/ISD_SRF").json()
    assert counts["worker_lost"] == 2 and counts["running"] == counts["pending"] == 1

    # Even though the retried jobs are older, reserve the fresh job first.
    jobs = api.post("/job_batch/claim/ISD_SRF?limit=2", json={}).json()
    assert [job["record"]["id"] for job in jobs] == [4, 1]
    assert api.get("/get_next/ISD_SRF").json()["record"]["id"] == 2
    assert api.get("/get_next/ISD_SRF").status_code == 204

    # A late owner cannot publish files, finish the job or release the replacement.
    token = old["worker_id"]
    response = api.post(f"/upload_file/FCHK_File/{inputs['wave_function_id']}?worker_id={token}",
                        files={"file": ("sample.fchk", b"stale")})
    assert response.status_code == 412
    payload = {"main_record": {**old["record"], "status": RecordStatus.failed}, "sub_entries": {}}
    assert api.put(f"/fill/ISD_SRF/{token}", json=payload).status_code == 412
    assert api.post(f"/kill_worker/{token}").is_success
    assert api.get("/info/ISD_SRF").json()["running"] == 4


def test_lost_worker_with_filters_and_parent_change(queue):
    api, engine, inputs = queue
    first = api.get("/get_next/ISD_SRF?record_id=1").json()
    api.post(f"/kill_worker/{first['worker_id']}").raise_for_status()
    assert api.get("/get_next/ISD_SRF").json()["record"]["id"] != 1

    # Only matching pending jobs outrank a retry.
    retry, = api.post("/job_batch/claim/ISD_SRF", json={"filters": {"id": ["1"]}}).json()
    assert retry["record"]["id"] == 1
    age_claims(engine, retry)
    with Session(engine) as db:
        db.get(Wave_Function, inputs["wave_function_id"]).status = RecordStatus.failed
        db.commit()
    assert expire_claims(engine, 600) == 1
    assert api.get("/get_status/ISD_SRF/1").json() == RecordStatus.failed_parent
    assert api.get("/get_next/ISD_SRF?record_id=1").status_code == 204


def test_expiration_preserves_finished_and_legacy_jobs(queue):
    api, engine, _ = queue
    done, legacy = api.post("/job_batch/claim/ISD_SRF?limit=2", json={}).json()
    age_claims(engine, done, legacy)
    with Session(engine) as db:
        # A side result arrived and an old single client has only a host address.
        db.get(ISD_SRF, done["record"]["id"]).status = RecordStatus.filled_by_another
        db.get(Worker, UUID(legacy["worker_id"])).hostname = "localhost:1234"
        db.commit()
    assert expire_claims(engine, 600) == 0
    assert api.post("/job_batch/heartbeat", json=[legacy["worker_id"]]).json() == 1
    counts = api.get("/info/ISD_SRF").json()
    assert counts["filled_by_another"] == counts["running"] == 1
    assert counts["worker_lost"] == 0


@pytest.mark.parametrize("queue", [1], indirect=True)
def test_background_expiration(queue):
    # No incoming claim is needed for an idle server to notice a dead client.
    api, engine, _ = queue
    job = api.get("/get_next/ISD_SRF?record_id=1").json()
    age_claims(engine, job)
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if api.get("/get_status/ISD_SRF/1").json() == RecordStatus.worker_lost:
            break
        sleep(0.1)
    assert api.get("/get_status/ISD_SRF/1").json() == RecordStatus.worker_lost


@pytest.mark.parametrize("blocked", [1, 3])
def test_worker_monitor_recovers_after_blocked_read(queue, caplog, monkeypatch, blocked):
    api, engine, _ = queue
    old, active = api.post("/job_batch/claim/ISD_SRF", json={"ids": [1, 2]}).json()
    age_claims(engine, old, active)
    monitor = create_engine(engine.url, connect_args={"timeout": 0.02})
    delays = []

    # Hold an exclusive SQLite lock across monitor checks, then renew one heartbeat.
    async def next_check(delay):
        delays.append(delay)
        if len(delays) == blocked + 1:
            writer.rollback()
            api.post("/job_batch/heartbeat", json=[active["worker_id"]]).raise_for_status()
        if len(delays) == blocked + 2:
            raise StopAsyncIteration

    caplog.set_level(logging.INFO, logger="server_internal.worker_claims")
    with engine.connect() as writer, monkeypatch.context() as context:
        writer.exec_driver_sql("BEGIN EXCLUSIVE")
        context.setattr(anyio, "sleep", next_check)
        with pytest.raises(StopAsyncIteration):
            anyio.run(monitor_claims, monitor, 600, anyio.Lock())
    monitor.dispose()

    # Only the stale job can expire. Resume the normal polling interval after recovery.
    assert delays == [60, *([5] * blocked), 60]
    assert caplog.text.count("SQLite busy during worker expiry check") == int(blocked > 1)
    assert ("resumed after" in caplog.text) == (blocked > 1)
    assert "Traceback" not in caplog.text
    assert api.get("/get_status/ISD_SRF/1").json() == RecordStatus.worker_lost
    assert api.get("/get_status/ISD_SRF/2").json() == RecordStatus.running


def test_simultaneous_claims(queue):
    api, _, _ = queue
    start = Barrier(8, timeout=10)

    def claim(index):
        # Both endpoints compete for the same four jobs.
        start.wait()
        if index % 2:
            reply = api.get("/get_next/ISD_SRF")
            reply.raise_for_status()
            return [] if reply.status_code == 204 else [reply.json()]
        reply = api.post("/job_batch/claim/ISD_SRF?limit=1", json={})
        reply.raise_for_status()
        return reply.json()

    with ThreadPoolExecutor(max_workers=8) as clients:
        jobs = [job for result in clients.map(claim, range(8)) for job in result]
    assert sorted(job["record"]["id"] for job in jobs) == [1, 2, 3, 4]
    assert len({job["worker_id"] for job in jobs}) == 4
    routes = api.get("/timings").json()["routes"]
    for route in ("GET /get_next/ISD_SRF", "POST /job_batch/claim/ISD_SRF"):
        assert routes[route]["ms"]["cascade"]["maximum"] == 0


def test_queued_writes_leave_threads_for_reads(queue, monkeypatch):
    api, _, inputs = queue
    started, release = Event(), Event()
    job = api.get("/get_next/ISD_SRF?record_id=4").json()
    item = dict(model="ISD_SRF", id=4, worker_id=job["worker_id"], timestamp=job["record"]["timestamp"], count=0)

    def hold_writer(model, session, **kwargs):
        # Fail with a transaction open. The next writer must see the rollback.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        session.get(ISD_SRF, 1).status = RecordStatus.failed
        session.flush()
        started.set()
        assert release.wait(timeout=12)
        raise ValueError("injected population failure")

    monkeypatch.setattr(populate, "populate_main", hold_writer)
    with ThreadPoolExecutor(max_workers=10) as clients:
        population = clients.submit(api.post, "/populate/DMP_ESP_SRF", json={})
        try:
            assert started.wait(timeout=3)
            # More writers than the default thread limit, including both upload paths.
            writes = [
                clients.submit(api.get, "/get_next/ISD_SRF?record_id=1"),
                clients.submit(api.post, "/job_batch/claim/ISD_SRF", json={"ids": [2]}),
                clients.submit(api.post, "/job_batch/heartbeat", json=[]),
                clients.submit(api.post, "/reset/ISD_SRF?force=true&ids=3"),
                clients.submit(api.post, f"/upload_file/FCHK_File/{inputs['wave_function_id']}",
                               files={"file": ("sample.fchk", b"fixture")}),
                clients.submit(api.post, "/job_batch/submit", files={"manifest": ("jobs.json", json.dumps([item]))}),
            ]
            lock = api.app.state.writer_lock
            deadline = monotonic() + 3
            while lock.statistics().tasks_waiting < len(writes) and monotonic() < deadline:
                sleep(0.01)
            assert lock.statistics().tasks_waiting == len(writes)

            # Reads and previews see committed state without joining the queue.
            info = clients.submit(api.get, "/info/ISD_SRF").result(timeout=2)
            assert info.json()["pending"] == 3
            status = clients.submit(api.get, "/get_status/ISD_SRF/1").result(timeout=2)
            assert status.json() == RecordStatus.pending
            preview = clients.submit(api.post, "/delete/ISD_SRF").result(timeout=2)
            assert "--force" in preview.json()["message"]
        finally:
            release.set()

        assert population.result().status_code == 500
        for future in writes:
            future.result(timeout=3).raise_for_status()
        assert writes[0].result().json()["record"]["id"] == 1
        assert writes[-1].result().json() == {"errors": {}}

    # In-process queueing is distinct from retries at the SQLite boundary.
    routes = api.get("/timings").json()["routes"]
    assert routes["GET /info/ISD_SRF"]["ms"]["writer_queue"]["maximum"] == 0
    assert routes["POST /job_batch/submit"]["ms"]["writer_queue"]["mean"] > 0
    assert routes["POST /job_batch/submit"]["upload_lock_retries"] == 0
    assert api.get("/info/ISD_SRF").json()["running"] == 2


def test_monitor_can_read_during_bulk_population(queue, monkeypatch):
    api, engine, _ = queue
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE bulk_write (payload BLOB)")

    def bulk_write(model, session, **kwargs):
        # Exceed SQLite's usual 2 MiB cache while the transaction is still open.
        connection = session.connection()
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.exec_driver_sql("INSERT INTO bulk_write VALUES (zeroblob(4194304))")
        assert expire_claims(engine, 600) == 0
        session.rollback()
        return {}

    monkeypatch.setattr(populate, "populate_main", bulk_write)
    response = api.post("/populate/DMP_ESP_SRF", json={})
    assert response.is_success, response.text


def test_info_while_population_waits_for_writer(queue, monkeypatch):
    api, engine, inputs = queue
    started = Event()
    populate_main = populate.populate_main

    def observed_population(*args, **kwargs):
        timeout = args[1].connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        assert timeout == BUSY_TIMEOUT_SECONDS * 1000
        started.set()
        return populate_main(*args, **kwargs)

    # Hold a reserved lock, which permits reads but delays the second writer.
    monkeypatch.setattr(populate, "populate_main", observed_population)
    with ThreadPoolExecutor(max_workers=2) as clients:
        with engine.begin() as writer:
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            payload = {"records": [dict(method="MBIS", **inputs)]}
            population = clients.submit(api.post, "/populate/ElectrostaticPartitioning", json=payload)
            assert started.wait(timeout=5)

            # Check ordering rather than an absolute response-time target.
            info = clients.submit(api.get, "/info/ISD_SRF").result(timeout=3)
            assert info.json()["pending"] == 4
            assert not population.done()
        assert population.result(timeout=5).is_success


@pytest.mark.parametrize("write", [True, False])
def test_maintenance_lock_wait(tmp_path, write):
    # Schema updates and read-only reports use separate raw SQLite connections.
    database = tmp_path / "existing.db"
    database.touch()
    with existing_database(database, write=write) as db:
        assert db.execute("PRAGMA busy_timeout").fetchone() == (BUSY_TIMEOUT_SECONDS * 1000,)
    assert (job_batch.UPLOAD_LOCK_RETRIES + 1) * BUSY_TIMEOUT_SECONDS == 30


@pytest.mark.parametrize("release", [True, False])
def test_upload_waits_for_sqlite_writer(queue, monkeypatch, tmp_path, release, caplog):
    api, engine, _ = queue
    address = "http://testserver"

    # Stage a result archive and a second reservation that needs releasing.
    claimed = api.post("/job_batch/claim/ISD_SRF?limit=2", json={}).json()
    jobs = [return_data(**item) for item in claimed]
    pending = UploadQueue.create(tmp_path, jobs, address)
    worker = jobs[0].worker_id
    folder = pending.path / worker
    folder.mkdir()
    archive = folder / "result.tar"
    archive.write_bytes(b"fixture")
    row = {**claimed[0]["record"], "status": RecordStatus.failed}
    summary = dict(id=row["id"], messages="[]", errors="[]", warnings="[]", machine="host")
    data = dict(main_record=row, sub_entries={"ISD_SRF_Run_Summary": summary})
    write_json(folder / "ready.json", dict(data=data, files=[archive.name]))
    monkeypatch.setattr(httpx, "post", lambda url, files, timeout: api.post(url, files=files))

    # Shorten native SQLite waits and observe the first real timeout on the server.
    busy = Event()
    begin = job_batch.begin_upload

    def short_wait(session, retries_left, item, remaining):
        session.connection().exec_driver_sql("PRAGMA busy_timeout=50")
        event.listen(session, "after_rollback", lambda session: busy.set(), once=True)
        return begin(session, retries_left, item, remaining)

    monkeypatch.setattr(job_batch, "begin_upload", short_wait)
    with ThreadPoolExecutor(max_workers=1) as clients:
        with engine.begin() as writer:
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            upload = clients.submit(pending.flush, address)
            assert busy.wait(timeout=3)
            if not release:
                # Exhaustion must keep the entire unacknowledged suffix available for recovery.
                with pytest.raises(RuntimeError, match=f"SQLite writer still busy.*ISD_SRF row {row['id']}"):
                    upload.result(timeout=3)
                assert len(json.loads((pending.path / "claims.json").read_text())) == 2
                assert archive.read_bytes() == b"fixture"
        if release:
            upload.result(timeout=3)
        else:
            pending.flush(address)

    # Only one copy was published and failed attempts count towards the reported lock wait.
    assert not pending.path.exists()
    assert len(list((tmp_path / "files" / "ISD_SRF_Run_Files").iterdir())) == 1
    report = api.get("/timings").json()["routes"]["POST /job_batch/submit"]
    assert report["ms"]["begin_immediate"]["maximum"] >= 40
    assert 1 <= report["upload_lock_retries"] <= job_batch.UPLOAD_LOCK_RETRIES
    assert report["uploads_deferred"] == (0 if release else 2)
    assert f"SQLite writer busy for 'ISD_SRF' row {row['id']}" in caplog.text
    if release:
        assert "SQLite writer acquired" in caplog.text
    else:
        assert report["upload_lock_retries"] == job_batch.UPLOAD_LOCK_RETRIES
        assert "Leaving 2 batch entries queued" in caplog.text
    assert str(worker) not in caplog.text
    assert api.get("/info/ISD_SRF").json()["pending"] == 3


def test_slow_writer_reports_route_only(queue, monkeypatch, caplog):
    from server_internal import timing

    # A slow writer should be identifiable even if the competing upload succeeds.
    api, _, _ = queue
    monkeypatch.setattr(timing, "SLOW_WRITE_SECONDS", 0.000001)
    response = api.post("/job_batch/claim/ISD_SRF?limit=1", json={})
    job, = response.json()
    assert "Slow SQLite write on POST /job_batch/claim/ISD_SRF" in caplog.text
    assert job["worker_id"] not in caplog.text


def test_slow_upload_does_not_block_claim(queue, monkeypatch, tmp_path):
    api, _, inputs = queue
    copying, resume = Event(), Event()
    copy = uploads.copyfileobj

    def pause(source, target, length):
        copying.set()
        assert resume.wait(timeout=8)
        copy(source, target, length)

    # Hold a multi-chunk upload midway through staging. A claim still needs the writer.
    monkeypatch.setattr(uploads, "copyfileobj", pause)
    url = f"/upload_file/FCHK_File/{inputs['wave_function_id']}"
    content = b"checkpoint" * 250000
    with ThreadPoolExecutor(max_workers=2) as clients:
        upload = clients.submit(api.post, url, files={"file": ("sample.fchk", content)})
        try:
            assert copying.wait(timeout=5)
            claim = clients.submit(api.post, "/job_batch/claim/ISD_SRF?limit=1", json={})
            assert len(claim.result(timeout=3).json()) == 1
        finally:
            resume.set()
        assert upload.result(timeout=5).is_success

    # Verify the original bytes, staging cleanup and the separate server-side copy timing.
    result = api.get("/get_file/FCHK_File", params={"ids": inputs["wave_function_id"]})
    assert result.content == content
    assert not list((tmp_path / "files").glob(".upload-*"))
    stats = api.get("/timings").json()["routes"]["POST /upload_file/FCHK_File"]
    assert stats["ms"]["stage_files"]["mean"] > 0


def test_failed_replacement_preserves_original(tmp_path):
    from io import BytesIO
    from fastapi import UploadFile
    from orm_import.database_declaration import FCHK_File

    # A rejected database update must remove only the newly published file.
    storage = qcAPI_storage_info(storage_root_directory=str(tmp_path))
    with uploads.stage_uploads(storage, [UploadFile(BytesIO(b"first"), filename="w.fchk")]) as files:
        original = Path(files[0].publish(FCHK_File, "w").realpath)
    with pytest.raises(RuntimeError, match="rollback"):
        with uploads.stage_uploads(storage, [UploadFile(BytesIO(b"second"), filename="w.fchk")]) as files:
            replacement = Path(files[0].publish(FCHK_File, "w").realpath)
            assert replacement.read_bytes() == b"second"
            raise RuntimeError("rollback")
    assert original.read_bytes() == b"first"
    assert not replacement.exists()


def test_streamed_download_replaces_only_complete_files(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock

    import requests
    from receiver.get_request import get_file

    # Split a UTF-8 character between chunks to exercise incremental validation.
    response = Mock(headers={"content-disposition": 'attachment; filename="input.fchk"'})
    response.iter_content.return_value = [b"test \xc3", b"\xa9"]
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: nullcontext(response))
    name = str(tmp_path / "input")
    download = get_file.raw_function
    path = Path(download("http://testserver", "FCHK_File", "key", drop_name=name))
    assert path.read_text() == "test é"

    # A truncated second download must leave the first one readable.
    response.iter_content.return_value = [b"partial \xc3"]
    with pytest.raises(UnicodeDecodeError):
        download("http://testserver", "FCHK_File", "key", drop_name=name)
    assert path.read_text() == "test é"
