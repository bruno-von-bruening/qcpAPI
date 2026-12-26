import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest
import requests
from sqlmodel import Session, SQLModel, create_engine
import yaml

import qcpAPI
import qcp_orm
import uvicorn
from orm_import.database_declaration import Code, Compound, Conformation, ISD_SRF, Meta, Wave_Function
from orm_import.qcAPI_database import RecordStatus
from server_external import launch_server
from server_external.launch_server import app_setup
from util.config import qcAPI_server_config, qcAPI_storage_info


@pytest.mark.parametrize("existing_file", [False, True], ids=["missing", "file"])
def test_invalid_storage_root_fails_at_startup(tmp_path, existing_file):
    # Construct the app before the server needs storage.
    root = tmp_path / "storage"
    if existing_file:
        root.touch()
    db_file = tmp_path / "server.db"
    app = app_setup(db_file, qcAPI_storage_info(storage_root_directory=str(root)))

    # Startup must identify the invalid root before creating the database.
    async def start_app():
        async with app.router.lifespan_context(app):
            pass

    with pytest.raises(ValueError, match="storage_info.storage_root_directory") as error:
        asyncio.run(start_app())
    assert str(root) in str(error.value)
    assert not db_file.exists()


@pytest.mark.parametrize("choice", ["w", "i", "a", ""], ids=["write", "ignore", "abort", "default"])
def test_accept_migrated_db_without_qcp_meta(tmp_path, monkeypatch, choice):
    api_version = "0.2.0.dev42+ga7f22b0"
    orm_version = "0.1.0.dev55+g1e2a8d5"
    monkeypatch.setattr(qcpAPI, "__version__", api_version)
    monkeypatch.setattr(qcp_orm, "__version__", orm_version)

    migration_info = {"migration": {"source": "legacy.db", "qcp_orm_version": orm_version}}
    db_file = tmp_path / "migrated.db"
    engine = create_engine(f"sqlite:///{db_file}")
    try:
        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(Meta(qcpAPI_version="", qcp_orm_version=orm_version, other_info=migration_info))
            session.commit()

        app = app_setup(db_file, qcAPI_storage_info(storage_root_directory=str(tmp_path)))
        read_choice = Mock(return_value=choice)
        monkeypatch.setattr("builtins.input", read_choice)

        async def start_app():
            async with app.router.lifespan_context(app):
                pass

        if choice in ("w", "i"):
            asyncio.run(start_app())
        else:
            with pytest.raises(SystemExit, match="User aborted"):
                asyncio.run(start_app())

        read_choice.assert_called_once()
        prompt = read_choice.call_args.args[0]
        for text in ("Warning", api_version, "[w]", "[i]", "[a]", "default: a"):
            assert text in prompt

        with Session(engine) as session:
            meta = session.get(Meta, 1)
            assert meta is not None
            assert meta.qcpAPI_version == (api_version if choice == "w" else "")
            assert meta.qcp_orm_version == orm_version
            assert meta.other_info == migration_info

        if choice in ("w", "i"):
            read_choice.reset_mock()
            asyncio.run(start_app())
            if choice == "w":
                read_choice.assert_not_called()
            else:
                read_choice.assert_called_once_with(prompt)
    finally:
        engine.dispose()


def test_startup_compares_an_old_release_with_a_development_build(tmp_path, monkeypatch):
    # Start once with release versions so the database records the old build.
    monkeypatch.setattr(qcpAPI, "__version__", "0.1.0")
    monkeypatch.setattr(qcp_orm, "__version__", "0.3.0")
    startup_input = Mock(return_value="y")
    app = app_setup(tmp_path / "old.db", qcAPI_storage_info(storage_root_directory=str(tmp_path)),
                    startup_input=startup_input)

    async def start_app():
        async with app.router.lifespan_context(app):
            pass

    asyncio.run(start_app())
    startup_input.assert_not_called()

    # Reopen with a different API build and the same ORM release.
    monkeypatch.setattr(qcpAPI, "__version__", "0.1.1.dev1+g1234567")
    asyncio.run(start_app())

    startup_input.assert_called_once()
    prompt = startup_input.call_args.args[0]
    assert "qcpAPI_version: database has 0.1.0, current code has 1234567" in prompt
    assert "qcp_orm_version" not in prompt
    assert app.state.version_key == "1234567:0.3.0"


def test_startup_timeout_pauses_for_metadata_prompts(tmp_path, monkeypatch):
    db_file = tmp_path / "migrated.db"
    engine = create_engine(f"sqlite:///{db_file}")
    try:
        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(Meta(qcpAPI_version="", qcp_orm_version="0.1.0+g1234567"))
            session.commit()
    finally:
        engine.dispose()
    monkeypatch.setattr(qcp_orm, "__version__", "0.1.0+g7654321")

    config = qcAPI_server_config.model_construct(
        database_file=str(db_file),
        max_threads=3,
        storage_info=qcAPI_storage_info(storage_root_directory=str(tmp_path)),
    )
    clock = 100.0
    monkeypatch.setattr(launch_server, "monotonic", lambda: clock)
    prompts = []

    def answer(prompt):
        nonlocal clock
        prompts.append(prompt)
        clock += 20
        time.sleep(0.15)  # Let the launcher poll while the simulated prompt is open.
        return "i" if len(prompts) == 1 else "y"

    async def serve_without_socket(server, sockets=None):
        from anyio.to_thread import current_default_thread_limiter

        app = server.config.app
        limiter = current_default_thread_limiter()
        original = limiter.total_tokens
        async with app.router.lifespan_context(app):
            assert limiter.total_tokens == 3
            server.started = True
            while not server.should_exit:
                await asyncio.sleep(0.01)
        assert limiter.total_tokens == original

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(uvicorn.Server, "serve", serve_without_socket)

    with launch_server.start_server(config) as thread:
        assert thread.is_alive()
    assert len(prompts) == 2
    assert "[w/i/a]" in prompts[0]
    assert "qcp_orm_version" in prompts[1]


@pytest.fixture
def live_server(tmp_path):
    # Start the public launcher with a wildcard bind and an isolated database.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    address = f"http://127.0.0.1:{port}"
    config = tmp_path / "server.yaml"
    settings = {
        "host": "0.0.0.0", "port": port, "database_file": str(tmp_path / "first.db"),
        "storage_info": {"storage_root_directory": str(tmp_path)},
    }
    config.write_text(yaml.safe_dump(settings))
    src = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (str(src), os.getenv("PYTHONPATH"))))}
    cli = [sys.executable, "-B", "-m", "qcpAPI"]
    log_path = tmp_path / "server.log"
    with log_path.open("w") as log:
        server = subprocess.Popen([*cli, "run", "-c", str(config)], stdout=log, stderr=log, env=env)

        def wait_ready(condition):
            # Wait for the intended app or schema to be ready before requesting the server.
            deadline = time.monotonic() + 15
            while server.poll() is None and time.monotonic() < deadline:
                if condition():
                    try:
                        if requests.get(address, timeout=0.5).ok:
                            return
                    except requests.RequestException:
                        pass
                time.sleep(0.05)
            pytest.fail(log_path.read_text())

        def run_cli(*args):
            result = subprocess.run([*cli, *args], env=env, capture_output=True, text=True, timeout=15)
            assert result.returncode == 0, result.stderr
            return result.stdout

        try:
            wait_ready(Path(settings["database_file"]).exists)
            yield config, settings, address, run_cli, wait_ready
        finally:
            server.terminate()
            server.wait(timeout=10)


def test_restart_cli_reloads_config_and_rebinds_port(tmp_path, live_server):
    # Both target forms restart the launcher and reload an edited configuration.
    config, settings, address, run_cli, wait_ready = live_server
    for filename, target in (("second.db", ["-c", str(config)]), ("third.db", ["-a", address])):
        database = tmp_path / filename
        settings["database_file"] = str(database)
        config.write_text(yaml.safe_dump(settings))
        run_cli("restart", *target)
        wait_ready(database.exists)
    assert (tmp_path / "first.db").exists()


def test_schema_update_cli_applies_after_shutdown(live_server):
    # Add a legacy table while the test server is running so the endpoint can preview it.
    config, settings, _, run_cli, wait_ready = live_server
    database = Path(settings["database_file"])
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE partitioning (id INTEGER PRIMARY KEY)")
        connection.execute("UPDATE meta SET qcpAPI_version = 'old-api'")

    assert "Remove partitioning" in run_cli("schema_update", "-c", str(config))

    def metadata_and_tables_are_current():
        with closing(sqlite3.connect(database)) as connection:
            version = connection.execute("SELECT qcpAPI_version FROM meta").fetchone()
            legacy_table = connection.execute("SELECT 1 FROM sqlite_schema WHERE name = 'partitioning'").fetchone()
            return version != ("old-api",) and legacy_table is None

    # A preview leaves the old database intact. Applying restarts only when there is work.
    assert not metadata_and_tables_are_current()
    assert "scheduled" in run_cli("schema_update", "-c", str(config), "--apply")
    wait_ready(metadata_and_tables_are_current)
    assert "already current" in run_cli("schema_update", "-c", str(config), "--apply")


def test_structural_update_rechecks_claims_after_shutdown(tmp_path):
    from orm_import.schema_cleanup import OfflineUpdateRequired, cleanup_database

    # A worker can claim a job after the preview but before the last request drains.
    database = tmp_path / "jobs.db"
    database.touch()
    cleanup_database(database, apply=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE partitioning (id INTEGER PRIMARY KEY)")
    with pytest.raises(OfflineUpdateRequired):
        cleanup_database(database, apply=True, check_apply=True, metadata_only=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO worker (id, hostname, timestamp) VALUES (hex(randomblob(16)), 'local', 1)")
    with pytest.raises(ValueError, match="worker claims"):
        cleanup_database(database, apply=True, check_apply=True)
    assert "Remove partitioning" in cleanup_database(database)


def test_restart_preserves_claims_and_explicit_reset_requeues(live_server):
    config, settings, address, run_cli, wait_ready = live_server
    database = settings["database_file"]

    # Reserve one surface through each of the two client protocols.
    engine = create_engine(f"sqlite:///{database}")
    with Session(engine) as session:
        code = Code(code="fixture", reported_version="1")
        compound = Compound(inchikey="helium", elements=["He"], bonds=[])
        geom = Conformation(compound_id=compound.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
        wave = Wave_Function(method="hf", basis="sto-3g", conformation_id=geom.id,
                             code_tag=code.tag, status=RecordStatus.succeeded)
        session.add_all([code, compound, geom, wave])
        session.flush()
        session.add_all(ISD_SRF(id=i, spacing=i / 10, wave_function_id=wave.id, code_tag=code.tag)
                        for i in (1, 2))
        session.commit()
    engine.dispose()
    single = requests.get(f"{address}/get_next/ISD_SRF?record_id=1", timeout=5).json()
    batch, = requests.post(f"{address}/job_batch/claim/ISD_SRF?limit=1", json={}, timeout=5).json()
    workers = [single["worker_id"], batch["worker_id"]]

    def last_started():
        with closing(sqlite3.connect(database)) as db:
            return db.execute("SELECT max(last_started) FROM qcpapi_version").fetchone()[0]

    # Online metadata maintenance should neither recycle the server nor drop reservations.
    started = last_started()
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE meta SET qcpAPI_version='previous'")
    assert "without restarting" in run_cli("schema_update", "-c", str(config), "--apply")
    assert last_started() == started
    with closing(sqlite3.connect(database)) as db, db:
        assert db.execute("SELECT qcpAPI_version FROM meta").fetchone() == (qcpAPI.__version__,)
        db.execute("CREATE TABLE partitioning (id INTEGER PRIMARY KEY)")
    blocked = requests.post(f"{address}/schema_update?force=true", timeout=5)
    assert blocked.status_code == 409 and "worker claims" in blocked.text
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("DROP TABLE partitioning")
        db.execute("UPDATE meta SET qcpAPI_version='previous'")

    # Reconnect to the same database. Both reservations and the original timestamp survive.
    run_cli("restart", "-c", str(config))
    wait_ready(lambda: last_started() > started)
    assert requests.post(f"{address}/job_batch/heartbeat", json=workers, timeout=5).json() == 2
    assert requests.get(f"{address}/get_next/ISD_SRF", timeout=5).status_code == 204
    data = {"main_record": {**single["record"], "status": RecordStatus.succeeded}, "sub_entries": {}}
    reply = requests.put(f"{address}/fill/ISD_SRF/{workers[0]}", json=data, timeout=5)
    assert reply.ok, reply.text
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT timestamp FROM isd_srf WHERE id=2").fetchone() == (batch["record"]["timestamp"],)

    # The explicit reset releases only unfinished work and invalidates the old batch token.
    started = last_started()
    run_cli("restart", "-a", address, "--reset-workers")
    wait_ready(lambda: last_started() > started)
    assert requests.post(f"{address}/job_batch/heartbeat", json=workers, timeout=5).json() == 0
    info = requests.get(f"{address}/info/ISD_SRF", timeout=5).json()
    assert info["succeeded"] == info["pending"] == 1
    replacement, = requests.post(f"{address}/job_batch/claim/ISD_SRF?limit=1", json={}, timeout=5).json()
    assert replacement["record"]["id"] == 2
    old = dict(model="ISD_SRF", id=2, worker_id=workers[1], timestamp=batch["record"]["timestamp"], count=0)
    response = requests.post(f"{address}/job_batch/submit", files={"manifest": ("batch.json", json.dumps([old]))},
                             timeout=5)
    assert "Expired claim" in response.json()["errors"][workers[1]]
