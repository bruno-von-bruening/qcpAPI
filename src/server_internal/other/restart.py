"""Schedule a graceful restart, optionally with offline database maintenance."""

from http import HTTPStatus
import logging
from queue import Full
import sqlite3

from fastapi import BackgroundTasks, FastAPI, HTTPException, Response

from orm_import.schema_cleanup import cleanup_database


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
    async def restart(background_tasks: BackgroundTasks):
        schedule_restart(background_tasks)
        return {"message": "Restart signal sent to server"}

    def inspect_schema(*, check_apply=False, force=False):
        # Always inspect the file opened by the server rather than a client-supplied path.
        try:
            return {"changes": cleanup_database(app.state.database_file, check_apply=check_apply, force=force)}
        except (sqlite3.Error, ValueError) as error:
            raise HTTPException(HTTPStatus.CONFLICT, str(error)) from error

    @app.get("/schema_update")
    def preview_schema_update():
        return inspect_schema()

    @app.post("/schema_update", status_code=HTTPStatus.ACCEPTED)
    def update_schema(background_tasks: BackgroundTasks, response: Response, force: bool = False):
        # Preview before accepting, then recheck under a write lock after shutdown.
        preview = inspect_schema(check_apply=True, force=force)
        if not preview["changes"]:
            response.status_code = HTTPStatus.OK
            return {**preview, "message": "Schema and Meta are already current."}
        database = app.state.database_file

        def update_after_shutdown():
            logger = logging.getLogger("uvicorn.error")
            try:
                cleanup_database(database, apply=True, force=force)
                logger.info("Schema update committed for %s", database)
            except (sqlite3.Error, ValueError):
                logger.exception("Schema update rolled back for %s", database)

        schedule_restart(background_tasks, update_after_shutdown)
        return {**preview, "message": "Schema update scheduled. Check the server log for the result."}
