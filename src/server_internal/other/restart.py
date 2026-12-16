"""Schedule a graceful restart after the HTTP response is sent."""

from fastapi import BackgroundTasks, FastAPI, HTTPException
from http import HTTPStatus


def add_restart_function(app: FastAPI):
    def trigger_restart(server, restart_requested):
        # Record the reason before shutdown can finish and wake the launcher.
        restart_requested.set()
        server.should_exit = True

    @app.post("/restart_server")
    async def restart(background_tasks: BackgroundTasks):
        # Embedded app instances have no launcher to bring them back.
        restart_requested = getattr(app.state, "restart_requested", None)
        if restart_requested is None:
            raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, "Start the server with qcp_api run to enable restart")

        background_tasks.add_task(trigger_restart, app.state.server, restart_requested)
        return {"message": "Restart signal sent to server"}
