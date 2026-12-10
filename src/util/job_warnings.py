"""Collect emitted diagnostics from a job's Python code and scientific executables."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import logging
from pathlib import Path
import re
import sys
import warnings


LOG_SUFFIXES = {".log", ".err", ".out", ".psi4out", ".stderr", ".stdout"}
# Match emitted diagnostics, including tagged Fortran output and Python's file:line format.
_WARNING = re.compile(
    r"^(?:.*?:\d+:\s*\w*Warning:\s*|WARNING:[\w.-]+:|\w*Warning:\s*|"
    r"\[(?:WARN|WARNING)\]\s*|WARN:\s*|WARNING\s+)"
    r"(?P<message>.+)$", re.IGNORECASE,
)
_TAGGED_WARNING = re.compile(r"^(?:[\w.-]+:\s*)?!WARNING!\s+.+", re.IGNORECASE)


def warning_message(line):
    line = line.strip()
    match = _WARNING.match(line)
    if match:
        return match["message"].strip()
    if _TAGGED_WARNING.match(line):
        return line
    return None


def job_log_warnings(directory):
    # Stream nested program output without following links to other jobs' inputs.
    for path in sorted(Path(directory).rglob("*")):
        if path.suffix.lower() in LOG_SUFFIXES and not path.is_symlink() and path.is_file():
            with path.open(errors="replace") as lines:
                for line in lines:
                    if message := warning_message(line):
                        yield path, line.strip(), message


class _WarningStream:
    def __init__(self, stream, messages):
        self.stream = stream
        self.messages = messages
        self.pending = ""

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, text):
        # Forward each write immediately. Classify only complete diagnostic lines.
        written = self.stream.write(text)
        lines = (self.pending + text).split("\n")
        self.pending = lines.pop()
        for line in lines:
            self.record(line)
        return written

    def record(self, line):
        if message := warning_message(line):
            self.messages.setdefault(message)


@contextmanager
def capture_job_warnings():
    # Observe Python diagnostics without changing the application's logging configuration.
    messages = {}
    stdout = _WarningStream(sys.stdout, messages)
    stderr = _WarningStream(sys.stderr, messages)
    original_factory = logging.getLogRecordFactory()

    def log_record(*args, **kwargs):
        record = original_factory(*args, **kwargs)
        if record.levelno == logging.WARNING:
            message = record.getMessage()
            messages.setdefault(warning_message(message) or message)
        return record

    # Keep multiline Python warnings intact and forward them to their usual destination.
    with warnings.catch_warnings(), redirect_stdout(stdout), redirect_stderr(stderr):
        original = warnings.showwarning

        def showwarning(message, category, filename, lineno, file=None, line=None):
            messages.setdefault(str(message))
            with redirect_stderr(stderr.stream):
                original(message, category, filename, lineno, file=file, line=line)

        warnings.showwarning = showwarning
        logging.setLogRecordFactory(log_record)
        try:
            yield messages
        finally:
            logging.setLogRecordFactory(original_factory)
            for stream in (stdout, stderr):
                stream.record(stream.pending)
