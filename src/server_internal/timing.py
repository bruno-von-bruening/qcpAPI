"""Per-process HTTP and database timing, grouped by route and calculation model."""
from collections import Counter, defaultdict
from contextvars import ContextVar
import logging
from math import sqrt
from threading import Lock
from time import monotonic

from sqlalchemy import event

from orm_import.utils import object_mapper


_current = ContextVar("request_timing", default=None)
log = logging.getLogger(__name__)
_COUNTS = ("received_bytes", "sent_bytes", "statements", "upload_lock_retries", "uploads_deferred")
SLOW_WRITE_SECONDS = 5
_MODELS = {alias.lower(): model.__name__ for alias, model in object_mapper.items()}
_PHASES = ("dispatch", "receive", "execute", "send", "writer_queue", "sql", "begin_immediate",
           "cascade", "stage_files", "total")


def route_name(scope):
    # Bound cardinality to known route templates and models. Never store IDs or query strings.
    path = getattr(scope.get("route"), "path", "unmatched")
    for field in ("property", "object", "the_property", "file_type", "name", "prop"):
        value = scope.get("path_params", {}).get(field)
        if value is not None:
            path = path.replace("{" + field + "}", _MODELS.get(str(value).lower(), "unknown"))
    return scope["method"] + " " + path.removesuffix("/{worker_id}").removesuffix("/{id}")


class RequestTimings:
    def __init__(self):
        self.minutes = {}
        self.lock = Lock()

    def expire(self, minute):
        # Drop buckets outside the current minute and the 59 previous minutes.
        while self.minutes and next(iter(self.minutes)) <= minute - 60:
            del self.minutes[next(iter(self.minutes))]

    def record(self, name, values, failed):
        with self.lock:
            minute = int(monotonic() // 60)
            self.expire(minute)
            if minute not in self.minutes:
                self.minutes[minute] = defaultdict(Counter)
            bucket = self.minutes[minute][name]
            bucket["count"] += 1
            bucket["errors"] += int(failed)
            for field in _COUNTS:
                bucket[field] += values[field]

            # Keep raw sums so unequal minute counts have the correct weight.
            for phase in _PHASES:
                ms = values[phase] * 1000
                bucket[phase] += ms
                bucket[phase + "_sq"] += ms * ms
                bucket[phase + "_max"] = max(bucket[phase + "_max"], ms)

    def snapshot(self):
        # Copy under the lock and calculate summaries outside the request path.
        with self.lock:
            self.expire(int(monotonic() // 60))
            groups = defaultdict(list)
            for minute in self.minutes.values():
                for name, stats in minute.items():
                    groups[name].append(stats.copy())

        result = {}
        for name, buckets in sorted(groups.items()):
            totals = Counter()
            for bucket in buckets:
                totals.update(bucket)
            count = totals["count"]
            report = {key: totals[key] for key in ("count", "errors", *_COUNTS)}
            report["ms"] = {
                phase: dict(mean=totals[phase] / count, rms=sqrt(totals[phase + "_sq"] / count),
                            maximum=max(bucket[phase + "_max"] for bucket in buckets))
                for phase in _PHASES
            }
            result[name] = report
        return {"window_minutes": 60, "routes": result}


def session_started():
    # Time from ASGI entry to the database dependency, excluding body reads.
    values = _current.get()
    if values is not None:
        values["dispatch"] = monotonic() - values["start"] - values["receive"]


def writer_waited(seconds):
    # Sum the waits for individually committed items in a batch.
    values = _current.get()
    if values is not None:
        values["writer_queue"] += seconds


def staging_finished(seconds):
    values = _current.get()
    if values is not None:
        values["stage_files"] += seconds


def cascade_finished(seconds):
    values = _current.get()
    if values is not None:
        values["cascade"] += seconds


def upload_contention(*, retries, deferred=0):
    # Individual upload errors can appear in an otherwise successful HTTP response.
    values = _current.get()
    if values is not None:
        values["upload_lock_retries"] += retries
        values["uploads_deferred"] += deferred


def install_timings(app, engine):
    tracker = RequestTimings()
    app.add_middleware(TimingMiddleware, tracker=tracker)
    app.get("/timings")(tracker.snapshot)

    # Cursor timings include SQLite lock acquisition. Never collect SQL text or parameters.
    @event.listens_for(engine, "before_cursor_execute")
    def begin(conn, cursor, statement, parameters, context, many):
        values = _current.get()
        if values is not None:
            values["statements"] += 1
            context.started_at = monotonic()

    @event.listens_for(engine, "after_cursor_execute")
    def end(conn, cursor, statement, parameters, context, many):
        record_sql(context, statement)
        values = _current.get()
        if values is not None and statement[:15].upper() == "BEGIN IMMEDIATE":
            values["writer_started", id(conn)] = monotonic()

    @event.listens_for(engine, "commit")
    @event.listens_for(engine, "rollback")
    def finish_write(conn):
        # Measure from successful acquisition to the start of commit or rollback.
        values = _current.get()
        if values is None:
            return
        started = values.pop(("writer_started", id(conn)), None)
        if started is not None:
            values["longest_write"] = max(values["longest_write"], monotonic() - started)

    @event.listens_for(engine, "handle_error")
    def failed(error):
        # A timed-out BEGIN never reaches after_cursor_execute. Include its wait in the total.
        if hasattr(error.execution_context, "started_at"):
            record_sql(error.execution_context, error.statement or "")

    def record_sql(context, statement):
        values = _current.get()
        if values is not None:
            elapsed = monotonic() - context.started_at
            values["sql"] += elapsed
            if statement[:15].upper() == "BEGIN IMMEDIATE":
                values["begin_immediate"] += elapsed


class TimingMiddleware:
    def __init__(self, app, tracker):
        self.app = app
        self.tracker = tracker

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/timings":
            return await self.app(scope, receive, send)

        # Measure actual ASGI reads and writes without buffering streamed files.
        values = Counter(start=monotonic(), status=500)
        token = _current.set(values)

        async def read():
            start = monotonic()
            message = await receive()
            values["receive"] += monotonic() - start
            values["received_bytes"] += len(message.get("body", b""))
            return message

        async def write(message):
            if message["type"] == "http.response.start":
                values["status"] = message["status"]
            values["sent_bytes"] += len(message.get("body", b""))
            start = monotonic()
            await send(message)
            values["send"] += monotonic() - start

        # A failed stream may already have sent a successful HTTP header.
        failed = True
        try:
            await self.app(scope, read, write)
            failed = values["status"] >= 400
        finally:
            _current.reset(token)
            values["total"] = monotonic() - values["start"]
            values["execute"] = max(0, values["total"] - values["dispatch"] - values["receive"] - values["send"])
            route = route_name(scope)
            self.tracker.record(route, values, failed)
            if values["longest_write"] >= SLOW_WRITE_SECONDS:
                log.warning("Slow SQLite write on %s held the writer for at least %.2fs", route, values["longest_write"])
