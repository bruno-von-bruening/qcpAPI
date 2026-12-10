"""Collect diagnostics from the grand test process and its scientific clients."""

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import os
import warnings
from unittest.mock import patch

from util.job_warnings import job_log_warnings, warning_message


_report = None
_command = ContextVar("workflow_command", default="pytest")
_job_messages = ContextVar("job_messages", default=None)


def record(source, message):
    # Keep one copy of each diagnostic per source and command, including multiline messages.
    if (messages := _job_messages.get()) is not None:
        messages.add(warning_message(str(message)) or str(message))
    if _report is not None:
        test = os.environ.get("PYTEST_CURRENT_TEST", "pytest").split(" (")[0]
        _report[test][_command.get()][source, str(message).strip()] = None


@contextmanager
def reported_job_warnings():
    # Compare this job's independently observed diagnostics with the uploaded summary.
    messages = set()
    token = _job_messages.set(messages)
    try:
        yield messages
    finally:
        _job_messages.reset(token)


@contextmanager
def warning_report(path):
    global _report
    _report = defaultdict(lambda: defaultdict(dict))
    path.write_text("Grand workflow warnings\n", encoding="utf-8")
    try:
        yield
    finally:
        # Write before releasing the run directory, even when a test failed.
        with path.open("a", encoding="utf-8") as output:
            for test, commands in _report.items():
                print(f"\nTest {test}", file=output)
                for command, messages in commands.items():
                    print(f"  While running {command}", file=output)
                    for source, message in messages:
                        print(f"    [{source}] " + message.replace("\n", "\n      "), file=output)
            if not _report:
                print("No warnings recorded.", file=output)
        _report = None


class WarningHandler(logging.Handler):
    def emit(self, entry):
        if entry.levelno == logging.WARNING:
            record(entry.name, entry.getMessage())


@contextmanager
def capture_python_warnings():
    # Forward Python warnings to pytest as usual and also collect warning-level logs.
    original = warnings.showwarning
    def showwarning(message, category, filename, lineno, file=None, line=None):
        record(f"{filename}:{lineno}", f"{category.__name__}: {message}")
        original(message, category, filename, lineno, file, line)

    handler = WarningHandler(logging.WARNING)
    logger = logging.getLogger()
    logger.addHandler(handler)
    try:
        with patch.object(warnings, "showwarning", showwarning):
            yield
    finally:
        logger.removeHandler(handler)


@contextmanager
def warning_command(command):
    token = _command.set(command)
    try:
        yield
    finally:
        _command.reset(token)


def record_output(source, lines):
    if _report is not None:
        for line in lines:
            if warning_message(line):
                record(source, line)


def record_client_files(directory):
    # Some programs write diagnostics only to their own logs or result summaries.
    if _report is None:
        return
    for path, line, _ in job_log_warnings(directory):
        record(str(path.relative_to(directory.parent)), line)
    for path in sorted(directory.rglob("results_for_database.json")):
        if path.is_symlink() or not path.is_file():
            continue
        source = str(path.relative_to(directory.parent))
        try:
            result = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        for key in ("run_info", "run_summary"):
            messages = result.get(key, {}).get("warnings", [])
            for message in ([messages] if isinstance(messages, str) else messages):
                if message:
                    record(source, message)
