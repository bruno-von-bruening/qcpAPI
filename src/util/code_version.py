"""Identify the executable used by a worker and register its version."""
from pathlib import Path
import re
from subprocess import run
from warnings import warn

import requests

from util.http_util import retry_connect
from orm_import.database_declaration import Code, Wave_Function


def warn_if_dirty(name, version, tracker=None):
    # setuptools-scm marks uncommitted changes with a date or an explicit dirty suffix.
    if re.search(r"(?:[+.]d[0-9]{8}|[+.-]dirty)$", version, re.IGNORECASE):
        message = f"{name} version {version} is dirty. The working tree had uncommitted changes."
        if tracker is not None:
            tracker.add_warning(message)
        warn(message, stacklevel=2)


def probe_version(command):
    """Read a version or a 'name version' pair from the actual worker executable."""
    script = Path(command[-1])
    probe = run([*command, "--version"], capture_output=True, text=True)
    if probe.returncode:
        detail = probe.stderr.strip() or probe.stdout.strip()
        raise ValueError(f"{script.name} --version exited with status {probe.returncode}: {detail}")

    # Read the reported identity. A worker may append its full Git revision in parentheses.
    output = probe.stdout.strip()
    report = re.sub(r"[ \t]+\(g?[0-9a-fA-F]{7,64}\)$", "", output)
    fields = report.split()
    if len(report.splitlines()) != 1 or len(fields) not in (1, 2):
        raise ValueError(f"{script.name} --version must print 'version' or 'name version', got {output!r}")
    name = fields[0] if len(fields) == 2 else script.stem
    return name, fields[-1]


def executable_version(executable, tracker=None):
    # Emit diagnostics for every job, even when tests reuse a worker report.
    command = (str(executable),) if isinstance(executable, (str, Path)) else tuple(map(str, executable))
    name, version = probe_version(command)
    warn_if_dirty(name, version, tracker)
    return name, version


def populate_code_tag(address, executable):
    # Identify the same executable at population and execution.
    name, version = executable_version(executable)
    response = retry_connect(requests.post, f"{address}/populate/Code", json={"code": name, "reported_version": version}, timeout=30)
    response.raise_for_status()
    return response.json()["tag"]


def register_code_version(executable, tracker, record, expected=None):
    """Verify the worker command against an optional Code row or reported version."""
    name, version = executable_version(executable, tracker)
    expected_version = expected.reported_version if isinstance(expected, Code) else expected

    # Compare the verbatim version before registering the producer.
    if expected_version is not None and expected_version != version:
        raise ValueError(f"{name} version mismatch: expected {expected_version}, detected {version}")
    if isinstance(expected, Code) and expected.code != name:
        raise ValueError(f"Expected executable for {expected.code}, detected {name}")

    tag = getattr(record, "code_tag", None)
    if isinstance(expected, Code) and tag and tag != expected.tag:
        raise ValueError(f"Job requires {tag}, supplied code is {expected.tag}")
    code = expected if isinstance(expected, Code) else Code(code=name, tag=tag, reported_version=version)
    # The claim can already contain the registered producer. Validate it locally.
    claimed = getattr(tracker, "claimed_producer", None)
    if claimed is not None:
        if claimed != (code.tag, name, version):
            raise ValueError(f"Worker {name} {version} does not match claimed producer {claimed}")
        return code

    response = retry_connect(requests.post, f"{tracker.server_address}/populate/Code",
                             json=code.model_dump(mode="json"), timeout=30)
    response.raise_for_status()
    saved = Code.model_validate(response.json())
    if (saved.tag, saved.code, saved.reported_version) != (code.tag, name, version):
        raise ValueError(f"Server returned a different code identity for {code.tag}")
    if isinstance(record, Wave_Function) and "code_tag" in type(record).model_fields and tag is None:
        # An existing untagged wave function already has its own primary key.
        tracker.add_message(f"Producer for untagged wave function: {saved.tag}")
    elif "code_tag" in type(record).model_fields:
        record.code_tag = saved.tag
    else:
        message = f"{type(record).__name__} has no code_tag field. Code {saved.tag}, version {version}"
        tracker.add_warning(message)
        warn(message)
    return saved
