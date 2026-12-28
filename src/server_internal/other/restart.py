"""Schedule a graceful restart, optionally with offline database maintenance."""

from functools import partial
from http import HTTPStatus
import logging
from queue import Full
import sqlite3

from fastapi import BackgroundTasks, FastAPI, HTTPException, Response

from sqlalchemy import delete, update

from orm_import.qcAPI_database import RecordStatus, Worker
from orm_import.schema_cleanup import OfflineUpdateRequired, cleanup_database
from orm_import.utils import object_mapper
from server_internal.dependencies import refresh_dependencies
from server_internal.writers import write_access
from util.sqlite_connections import database_engine


def reset_worker_claims(database):
    # Reset the database that accepted the request, even if the YAML now points elsewhere.
    engine = database_engine(database)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            connection.execute(delete(Worker))
            for model in set(object_mapper.values()):
                if "status" in model.__table__.c:
                    connection.execute(update(model).where(model.status == RecordStatus.running)
                                       .values(status=RecordStatus.pending))

            # A requeued calculation may have lost a parent during its run.
            refresh_dependencies(connection)
    finally:
        engine.dispose()


def add_restart_function(app: FastAPI):
    def schedule_restart(background_tasks, action=None):
        # Embedded app instances have no launcher to bring them back.
        restart_actions = getattr(app.state, "restart_actions", None)
        if restart_actions is None:
            raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, "Start the server with qcp_api run to enable restart")
        try:
            restart_actions.put_nowait(action)
        except Full as error:
            raise HTTPException(HTTPStatus.CONFLICT, "A restart is already scheduled") from error

        # Give the client its response before closing the listener.
        background_tasks.add_task(setattr, app.state.server, "should_exit", True)

    @app.post("/restart_server")
    async def restart(background_tasks: BackgroundTasks, reset_workers: bool = False):
        action = partial(reset_worker_claims, app.state.database_file) if reset_workers else None
        schedule_restart(background_tasks, action)
        return {"message": "Restart signal sent to server"}

    @app.get("/schema_update")
    def preview_schema_update():
        # Always inspect the file opened by the server rather than a client-supplied path.
        try:
            return {"changes": cleanup_database(app.state.database_file)}
        except (sqlite3.Error, ValueError) as error:
            raise HTTPException(HTTPStatus.CONFLICT, str(error)) from error

    @app.post("/schema_update", dependencies=[write_access])
    def update_schema(background_tasks: BackgroundTasks, response: Response, force: bool = False):
        # A metadata-only update can finish online, including while workers hold claims.
        database = app.state.database_file
        try:
            changes = cleanup_database(database, apply=True, metadata_only=True, check_apply=True, force=force)
        except OfflineUpdateRequired as error:
            changes = list(error.args)
        except (sqlite3.Error, ValueError) as error:
            raise HTTPException(HTTPStatus.CONFLICT, str(error)) from error
        else:
            message = "Updated Meta without restarting." if changes else "Schema and Meta are already current."
            return {"changes": changes, "message": message}

        # Repeat the safety checks after the last in-flight request finishes.
        def update_after_shutdown():
            cleanup_database(database, apply=True, check_apply=True, force=force)
            logging.getLogger("uvicorn.error").info("Schema update committed for %s", database)

        schedule_restart(background_tasks, update_after_shutdown)
        response.status_code = HTTPStatus.ACCEPTED
        return {"changes": changes, "message": "Schema update scheduled. Check the server log for the result."}
