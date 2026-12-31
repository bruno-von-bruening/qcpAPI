"""Show calculation progress for the selected tables on one server."""

from contextlib import ExitStack
from http import HTTPStatus
from shutil import get_terminal_size
import sys
import time
from typing import NamedTuple

import requests
from tqdm import tqdm

from orm_import.qcAPI_database import RecordStatus


class Progress(NamedTuple):
    processed: int
    total: int
    remaining: int
    failed: int
    workers: int
    waiting: int
    blocked: int
    lost: int

    @property
    def counters(self):
        return (f"r,f,w={self.remaining},{self.failed},{self.workers}  "
                f"wait_prnt,fail_prnt,lost_wrkr={self.waiting},{self.blocked},{self.lost}")


def progress_counts(body):
    # Keep wire names stable and accept replies from servers without the newer states.
    waiting = body.get(RecordStatus.waiting_for_parent.name, 0)
    blocked = body.get(RecordStatus.failed_parent.name, 0)
    lost = body.get(RecordStatus.worker_lost.name, 0)

    # Lost-worker retries belong to the remaining queue. Count them only once.
    failed = body[RecordStatus.failed.name]
    processed = body[RecordStatus.succeeded.name] + failed
    remaining = body[RecordStatus.pending.name] + body[RecordStatus.running.name] + lost
    total = processed + remaining + waiting + blocked
    return Progress(processed, total, remaining, failed, body["recently_active_workers"], waiting, blocked, lost)


def read_progress(address, table, delay, *, retry=False):
    response = requests.get(f"{address}/info/{table}?delay={delay}", timeout=10)
    if response.status_code != HTTPStatus.OK:
        if retry:
            return None
        detail = response.json()
        raise ValueError(f"Could not read {table} progress ({response.status_code}): {detail.get('detail', detail)}")
    return progress_counts(response.json())


def print_legend(stream, delay):
    print("Progress = (succeeded + failed) / total", file=stream)
    print("r = remaining (including retries)   f = failed", file=stream)
    print(f"w = worker claims per table active in the last {delay / 60:g} min", file=stream)
    print("wait_prnt = waiting for parents   fail_prnt = failed or missing parent", file=stream)
    print("lost_wrkr = retry after worker loss\n", file=stream)


def print_rows(stream, rows, width):
    # Align percentages and fractions across tables of different sizes.
    fractions = [f"{row.processed}/{row.total}" for row in rows.values()]
    digits = max(map(len, fractions))
    for (name, row), fraction in zip(rows.items(), fractions):
        percent = 100 * row.processed / row.total if row.total else 0
        percentage = f"[{percent:.2f}%]"
        print(f"{name:<{width}}  {percentage:>9} {fraction:>{digits}}  {row.counters}", file=stream)


def update_bar(bar, name, row):
    # Prefer the counts over the time estimate on narrow terminals.
    columns = get_terminal_size().columns
    label = f"{name}  {row.processed}/{row.total}"
    space = columns - len(label) - len(row.counters)
    timing = " [{elapsed}<{remaining}, {rate_fmt}]" if space >= 43 else ""
    meter = " {percentage:3.0f}%|{bar}|" if space >= 14 and row.total else ""
    bar.bar_format = "{desc}" + meter + timing + "  " + row.counters
    bar.ncols = columns if meter else None
    bar.total = row.total
    bar.set_description_str(label, refresh=False)
    if not bar.update(row.processed - bar.n):
        bar.refresh()


def monitor(rows, stream, width, refresh, poll):
    # Keep one bar per table, in the requested order. Redirects get plain rows.
    live = stream.isatty()
    with ExitStack() as stack:
        bars = {}
        if live:
            for position, (name, row) in enumerate(rows.items()):
                bars[name] = stack.enter_context(tqdm(
                    total=row.total, initial=row.processed, position=position, desc=name,
                    bar_format="{desc}", file=stream, leave=False,
                ))

        # A table can gain jobs while other stages are still running.
        while any(row.remaining for row in rows.values()):
            if live:
                for name, row in rows.items():
                    update_bar(bars[name], name.ljust(width), row)
            else:
                print_rows(stream, rows, width)
            time.sleep(refresh)
            for name in rows:
                rows[name] = poll(name, retry=True) or rows[name]


def probe_server(address, delay, refresh, property, method=None):
    # Keep single-table callers and snapshot output compatible with shell scripts.
    tables = [property] if isinstance(property, str) else property
    width = max(map(len, tables))
    stream = sys.stdout if refresh <= 0 else sys.stderr
    def poll(name, *, retry=False):
        return read_progress(address, name, delay, retry=retry)

    rows = {name: poll(name) for name in tables}
    print_legend(stream, delay)

    try:
        if refresh > 0:
            monitor(rows, stream, width, refresh, poll)
    except KeyboardInterrupt:
        pass

    # Leave the final counts in the original order after clearing the live bars.
    print_rows(stream, rows, width)
