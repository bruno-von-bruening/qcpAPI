import asyncio
import time
from unittest.mock import Mock

import pytest
from sqlmodel import Session, SQLModel, create_engine

import qcpAPI
import qcp_orm
import uvicorn
from orm_import.database_declaration import Meta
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
        app = server.config.app
        async with app.router.lifespan_context(app):
            server.started = True
            while not server.should_exit:
                await asyncio.sleep(0.01)

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(uvicorn.Server, "serve", serve_without_socket)

    with launch_server.start_server(config) as thread:
        assert thread.is_alive()
    assert len(prompts) == 2
    assert "[w/i/a]" in prompts[0]
    assert "qcp_orm_version" in prompts[1]
