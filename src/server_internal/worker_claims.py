"""Release abandoned reservations without scanning calculation tables."""

import logging
import sqlite3
import time

import anyio
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from orm_import.qcAPI_database import RecordStatus, Worker
from orm_import.utils import object_mapper
from .dependencies import refresh_before_commit, track_changes


log = logging.getLogger(__name__)
JOB_MODELS = {model.__name__: model for model in object_mapper.values() if "status" in model.__table__.c}


def release_claim(session, worker):
    # Legacy single workers have no job identifier. Never guess from a timestamp.
    session.delete(worker)
    parts = worker.hostname.rsplit("/", 2)
    if len(parts) != 3 or parts[1] not in JOB_MODELS:
        return False

    # A reset, reassignment or completed side result can supersede an old worker.
    _, name, key = parts
    row = session.get(JOB_MODELS[name], key)
    if row is None or row.status != RecordStatus.running or row.timestamp > worker.timestamp:
        return False
    row.status = RecordStatus.worker_lost
    return True


def expire_claims(engine, timeout):
    # Query the heartbeat index first. Idle checks need no SQLite writer lock.
    cutoff = time.time() - timeout
    stale = select(Worker).where(Worker.timestamp <= cutoff, Worker.hostname.like("%/%/%"))
    with Session(engine) as session:
        if session.exec(stale.limit(1)).first() is None:
            return 0
        session.rollback()

        # Recheck under the same lock used by claims, heartbeats and fills.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        event.listen(session, "after_flush", track_changes)
        event.listen(session, "before_commit", refresh_before_commit)
        with session.no_autoflush:
            count = sum(release_claim(session, worker) for worker in session.exec(stale).all())
        session.commit()
        return count


async def monitor_claims(engine, timeout, writer_lock):
    # Allow reconnects after restart. Retry a busy check with a fresh session and cutoff.
    interval = min(60, timeout)
    retry_delay = min(5, interval)
    busy_checks = 0
    while True:
        await anyio.sleep(retry_delay if busy_checks else interval)
        try:
            # Even the initial heartbeat read can be blocked during a large write.
            async with writer_lock:
                count = await anyio.to_thread.run_sync(expire_claims, engine, timeout)
            if busy_checks >= 2:
                log.info("Worker expiry check resumed after %d busy checks", busy_checks)
            busy_checks = 0
            if count:
                log.info("Released %d jobs after worker timeout", count)
        except Exception as error:
            # A single miss is harmless. Report persistent contention once per episode.
            if isinstance(error, OperationalError) and getattr(error.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
                busy_checks += 1
                if busy_checks == 2:
                    log.warning("SQLite busy during worker expiry check. Retrying in %ds.", retry_delay)
                continue
            busy_checks = 0
            log.exception("Could not check expired worker claims")
