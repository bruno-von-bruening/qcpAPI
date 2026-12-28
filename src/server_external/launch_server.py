import datetime, copy
import logging
from collections.abc import Callable
from pathlib import Path
from queue import Queue
from time import monotonic, sleep
import yaml, sys
import uuid
from typing import Annotated
from contextlib import asynccontextmanager
from typing import List

from fastapi import FastAPI, HTTPException, Request,Depends
from anyio import Lock as AsyncLock, create_task_group
from anyio.to_thread import current_default_thread_limiter
import contextlib # allows to run e.g. with calling server trough a with statment.
from sqlmodel import SQLModel, func, col, select, Session,create_engine,update
from sqlalchemy.orm import load_only
from fastapi.encoders import jsonable_encoder
from http import HTTPStatus

from util.import_helper import *

# from data_base.database_declaration import (
#     Compound,
#     Conformation,
#     Wave_Function,
#     ElectrostaticPartitioning,
#     ISA_Weights,
#     Distributed_Multipoles,
#     #get_conformation_id,
#     #QCRecord,
#     #get_record_id,
#     #RecordStatus,
#     #Distributed_Multipoles,
# )

from server_internal.populate.populate import populate_functions
from server_internal.get.get import get_functions
from server_internal.job_batch import add_job_batches
from server_internal.fill.fill import  add_upload_functions
from server_internal.operations import operation_functions
from server_internal.get.info import info_functions

from server_internal.worker_claims import monitor_claims
from util.config import DEFAULT_SERVER_THREADS, DEFAULT_WORKER_TIMEOUT, load_server_config, qcAPI_server_config, qcAPI_storage_info
import os
from orm_import.result_provenance import register_server_version, server_version_key, upgrade_version_table
from orm_import.database_declaration import Meta


DEFAULT_CONFIG_FILE="auto_config.yaml"
def make_auto_config_file(host:str|None, port:int|None, **kwargs):

    # Set defaults for this server directory.
    if not 'storage_info' in kwargs:
        kwargs['storage_info']=qcAPI_storage_info(
            storage_root_directory=f"{os.getcwd()}/storage",
        )
    if not 'database_file' in kwargs:
        kwargs['database_file']=f"{os.path.basename(os.getcwd())}.db"
    config=qcAPI_server_config.model_construct(
        host=host,
        port=port,
        **kwargs,
    )
    # Show how to import a manual configuration.
    with open(DEFAULT_CONFIG_FILE, 'w') as f:
        yaml.safe_dump(config.model_dump(exclude_unset=True), f)
        f.write("\n# To import additional settings manually, uncomment and edit this path.\n")
        f.write("# imports: /path/to/config.yml\n")
    return DEFAULT_CONFIG_FILE

def make_app_functions(app, SessionDep, storage_info):
    """ Add all the methods to the app """
    get=get_functions(app, SessionDep)

    populate=populate_functions(app, SessionDep)

    add_upload_functions(app, SessionDep, storage_info)
    add_job_batches(app, SessionDep, storage_info)

    operation_functions(app, SessionDep, storage_info)

    info_functions(app, SessionDep, storage_info)

    from server_internal.other.restart import add_restart_function
    add_restart_function(app)


    return app



def make_favicon(app):
    """Item to be displayed in browser as item when accessing the server
    generate with favicon generator
    """

    
    import os
    favicon_path=f"{os.path.dirname(__file__)}/favicon.ico"
    from fastapi.responses import FileResponse
    if os.path.isfile(favicon_path):
        @app.get('/favicon.ico', include_in_schema=False)
        async def favicon():
            return FileResponse(favicon_path)
    else:
        print(f"Could not find favicon under {favicon_path}")
    return app


def app_setup(db_file, storage_info, *, startup_input=None, max_threads=DEFAULT_SERVER_THREADS,
              worker_timeout=DEFAULT_WORKER_TIMEOUT):
    from server_internal.dependencies import ensure_dependency_indexes, refresh_before_commit, refresh_dependencies, track_changes
    from server_internal.timing import install_timings, session_started
    # Start a session
    def start_engine(db_file):
        sqlite_url = f"sqlite:///{db_file}"
        connect_args = {"check_same_thread": False}
        engine = create_engine(sqlite_url, connect_args=connect_args, echo=False)
        return engine
    def update_meta_table(engine):
        import qcpAPI
        import qcp_orm
        read_input = input if startup_input is None else startup_input
        with Session(engine) as session:
            # Check if meta table has entry
            current_meta= Meta(
                    qcp_orm_version=qcp_orm.__version__,
                    qcpAPI_version=qcpAPI.__version__,
            )

            old_meta=session.exec(select(Meta)).all()

            # If not meta exist then make it
            if len(old_meta)==0:
                try:
                    session.merge(current_meta)
                    session.commit()
                except Exception as ex:
                    raise Exception(f"Warning: could not create meta table entry: {ex}") from ex
            # There can only be one!
            elif len(old_meta)>1:
                raise Exception(f"Error: more than one meta table entry found ({len(old_meta)}). There should be only one.")
            # The current meta should agree with the stored one! (otherwise we need complex migrations etc)
            else:
                stored_meta = old_meta[0]
                excluded_fields = {"created_on", "last_updated", "id", "other_info"}
                write_api_version = False
                if not (stored_meta.qcpAPI_version or "").strip():
                    prompt = (
                        "Warning: The database metadata has no qcpAPI version.\n"
                        "The server cannot compare it with the running version.\n\n"
                        f"Running qcpAPI version: {current_meta.qcpAPI_version}\n\n"
                        "  [w] Write the running qcpAPI version to the database metadata and start.\n"
                        "  [i] Start this time and leave the stored version blank.\n"
                        "  [a] Abort startup.\n\n"
                        "Choose [w/i/a] (default: a): "
                    )
                    try:
                        choice = read_input(prompt).strip().lower()
                    except EOFError:
                        choice = "a"
                    if choice not in ("w", "i"):
                        sys.exit("User aborted: not using this database.")
                    excluded_fields.add("qcpAPI_version")
                    write_api_version = choice == "w"

                # Compare Git revisions where available and release versions otherwise.
                stored_fields = stored_meta.model_dump(exclude=excluded_fields)
                current_fields = current_meta.model_dump(exclude=excluded_fields)
                disagreements = {}
                for field, stored_version in stored_fields.items():
                    try:
                        stored_key = server_version_key(stored_version, field)
                        current_key = server_version_key(current_fields[field], field)
                    except Exception as ex:
                        raise ValueError(f"Could not compare versions for meta field {field}: {ex}") from ex
                    if stored_key != current_key:
                        disagreements[field] = (stored_key, current_key)

                if len(disagreements)>0:
                    msg="Meta table entry differs from current code version."
                    for key in disagreements.keys():
                        msg += f"\n - field {key}: database has {disagreements[key][0]}, current code has {disagreements[key][1]}"
                    msg += "\n Confirm if you want to continue using this database with the current code version by typing 'y' (otherwise type 'n' to abort): "
                    # Get input y or n
                    user_input = read_input(msg)
                    if user_input.lower() != 'y':
                        quit("User aborted: not using this database.")
                    else:
                        print("User confirmed: continuing with this database.")

                if write_api_version:
                    server_version_key(current_meta.qcpAPI_version, "running qcpAPI")
                    result = session.exec(
                        update(Meta)
                        .where(
                            col(Meta.id) == stored_meta.id,
                            col(Meta.qcpAPI_version) == stored_meta.qcpAPI_version,
                            col(Meta.qcp_orm_version) == stored_meta.qcp_orm_version,
                        )
                        .values(
                            qcpAPI_version=current_meta.qcpAPI_version,
                            last_updated=datetime.datetime.now(datetime.timezone.utc).timestamp(),
                        )
                    )
                    if result.rowcount != 1:
                        raise RuntimeError("Database version metadata changed during startup. Start the server again.")
                    session.commit()


    def get_session():
        # FastAPI dispatches synchronous database routes to its thread pool.
        # Each request owns a session, including its dependency change tracker.
        session_started()
        with Session(engine) as session:
            # Population can also create a molecular tensor at a newly requested center.
            session.info["version_key"] = app.state.version_key
            event.listen(session, "after_flush", track_changes)
            event.listen(session, "before_commit", refresh_before_commit)
            yield session

    # lifespan window (will run at begining and end of server's life) https://fastapi.tiangolo.com/advanced/events/
    def create_db_and_tables():
        SQLModel.metadata.create_all(engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Check the upload root before changing the database or accepting jobs.
        storage_root = storage_info.storage_root_directory
        if not os.path.isdir(storage_root):
            raise ValueError(f"storage_info.storage_root_directory must be an existing directory: {storage_root!r}")

        # Only a restart of this database can update version metadata unattended.
        previous = os.environ.pop("QCPAPI_RESTART_DATABASE", None)
        if previous == os.path.realpath(db_file):
            from orm_import.schema_cleanup import OfflineUpdateRequired, cleanup_database
            try:
                cleanup_database(db_file, apply=True, metadata_only=True)
            except OfflineUpdateRequired as error:
                raise RuntimeError("Schema changes require an explicit schema_update: " + ", ".join(error.args)) from error

        create_db_and_tables()
        update_meta_table(engine)

        # Pin the accepted server version for all results submitted to this app.
        import qcpAPI
        import qcp_orm
        with Session(engine) as session:
            upgrade_version_table(session)
            app.state.version_key = register_server_version(session, qcpAPI.__version__, qcp_orm.__version__)
            ensure_dependency_indexes(session.connection())
            refresh_dependencies(session.connection())
            session.commit()

        # Bound blocking work in this event loop and restore the host's limit at shutdown.
        limiter = current_default_thread_limiter()
        previous_limit = limiter.total_tokens
        limiter.total_tokens = max_threads
        app.state.writer_lock = AsyncLock()
        try:
            # Stop the monitor before disposing the database on shutdown or restart.
            async with create_task_group() as tasks:
                tasks.start_soon(monitor_claims, engine, worker_timeout, app.state.writer_lock)
                try:
                    yield
                finally:
                    tasks.cancel_scope.cancel()
        finally:
            limiter.total_tokens = previous_limit
            engine.dispose()

    # SQL session
    engine=start_engine(db_file)

    from sqlalchemy import event
    @event.listens_for(engine, "connect")
    def configure_sqlite(dbapi_conn, conn_record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON;")
        # Give bulk population room to defer dirty page spills and their exclusive lock.
        dbapi_conn.execute("PRAGMA cache_size=-16384")
    # Close or roll back the session before handing the writer to another request.
    SessionDep = Annotated[Session, Depends(get_session, scope="function")]
    ### LAUNCH the server via uvicorn
    # Make the app
    app = FastAPI(lifespan=lifespan)
    install_timings(app, engine)
    app.state.database_file = Path(db_file).resolve()
    app=make_app_functions(app, SessionDep, storage_info)
    app=make_favicon(app)
    return app
    

import uvicorn
@contextlib.contextmanager
def start_server(
    config: pdtc_file | qcAPI_server_config, *,
    restart_actions: Queue[Callable[[], None] | None] | None = None,
):
    if isinstance(config, str):
        try:
            config=load_server_config(config)
        except Exception as ex:
            raise Exception(f"Could not load config from file {config}: {ex}") from ex
    sqlite_file_name=config.database_file
    storage_info=config.storage_info
    try:
        import uvicorn
        from uvicorn import Config
        import threading

        startup_deadline = 0.0

        def read_startup_input(prompt):
            nonlocal startup_deadline
            deadline = startup_deadline
            wait_started = monotonic()
            startup_deadline = None
            try:
                return input(prompt)
            finally:
                startup_deadline = deadline + (monotonic() - wait_started)

        app = app_setup(
            db_file=sqlite_file_name, storage_info=storage_info, startup_input=read_startup_input,
            max_threads=config.max_threads, worker_timeout=config.worker_timeout,
        )
        conf = Config(app=app, host=config.host, port=config.port, log_level="info")

        class Server(uvicorn.Server):
            def run_in_thread(self):
                nonlocal startup_deadline

                def _runner():
                    self.run()

                thread = threading.Thread(target=_runner, daemon=True)
                startup_deadline = monotonic() + 10
                thread.start()

                while not self.started:
                    if not thread.is_alive():
                        raise RuntimeError("Server thread died before becoming ready.")
                    now = monotonic()
                    deadline = startup_deadline
                    if deadline is not None and now > deadline:
                        raise RuntimeError("Timed out waiting for server to start.")
                    sleep(0.05)

                return thread

        server = Server(config=conf)

        # The route can restart only a server owned by the launcher loop.
        app.state.server = server
        app.state.restart_actions = restart_actions
        thread = server.run_in_thread()
        try:
            yield thread
        finally:
            print("Stopping server...")
            server.should_exit = True
            thread.join(timeout=5)

            # If still alive -> force it
            if thread.is_alive():
                print("Force stopping server...")
                server.force_exit = True
                thread.join()
    except Exception as ex:
        raise Exception(f"Error starting server: {ex}")

def main(config: pdtc_file | qcAPI_server_config, *, max_threads=None, on_restart=None):
    """Serve until the launcher is stopped, restarting on request."""
    restart_actions = Queue(maxsize=1)
    while True:
        # Reload edited YAML on restart and keep any command-line override.
        current = load_server_config(config, max_threads=max_threads) if isinstance(config, str) else config
        if not isinstance(config, str) and max_threads is not None:
            current = current.model_copy(update={"max_threads": max_threads})

        # Finish shutdown before database maintenance or rebinding the server.
        with start_server(current, restart_actions=restart_actions) as thread:
            while thread.is_alive():
                sleep(0.1)
        if restart_actions.empty():
            return
        action = restart_actions.get_nowait()
        if action is not None:
            try:
                action()
            except Exception:
                # The transaction rolled back. Serve the original schema with the loaded code.
                logging.getLogger("uvicorn.error").exception("Maintenance rolled back for %s", current.database_file)
                continue

        # Only the public CLI owns its interpreter. Embedded launchers can loop in place.
        if on_restart is not None:
            on_restart(current.database_file)

