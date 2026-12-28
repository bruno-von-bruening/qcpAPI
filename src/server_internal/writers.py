"""Queue database writers before they take a request thread or SQLite connection."""
from contextlib import asynccontextmanager
from time import monotonic

from fastapi import Depends, Request

from .timing import writer_waited


@asynccontextmanager
async def writer_slot(request, needed=True):
    # Previews and status reads can proceed alongside a reserved SQLite writer.
    if not needed:
        yield
        return

    started = monotonic()
    async with request.app.state.writer_lock:
        writer_waited(monotonic() - started)
        yield


async def write_request(request: Request):
    async with writer_slot(request):
        yield


async def forced_operation(request: Request, force: bool = False):
    async with writer_slot(request, force):
        yield


async def status_request(request: Request, worker_id: str | None = None):
    async with writer_slot(request, worker_id is not None):
        yield


# Route dependencies wrap the session and release before the network response.
write_access = Depends(write_request, scope="function")
write_if_forced = Depends(forced_operation, scope="function")
write_if_heartbeat = Depends(status_request, scope="function")
