"""Identify the executable used by a worker and register its version."""
from hashlib import sha256
from pathlib import Path
import re
from shlex import join
from warnings import warn

import requests
from qcp_global_utils.shell_processes.execution import run_shell_command
from qcp_versioning.foreign_version import get_foreign_version

from orm_import.database_declaration import Code


# Legacy entry points whose package names differ from the script name.
PACKAGES = {
    "run_psi4_exe": "run_psi4",
    "run_horton_wpart": "qcp_run_horton",
    "qcp_dens_exe": "qcp_density_operations",
}


def fallback_version(python, script):
    package = PACKAGES.get(script.stem)
    if package:
        try:
            return get_foreign_version(python, package)
        except Exception:
            # Some older packages publish distribution metadata but no __version__.
            query = "from importlib.metadata import version; import sys; print(version(sys.argv[1]))"
            metadata = run_shell_command(join([python, "-c", query, package]), stdout_file=None,
                                         stderr_file=None, uncritical=True)
            if metadata["returncode"] == 0 and metadata["stdout"].strip():
                return metadata["stdout"].strip()
    return "sha256-" + sha256(script.read_bytes()).hexdigest()


def executable_version(executable, tracker=None):
    """Read a version or a 'name version' pair from the actual worker executable."""
    if isinstance(executable, (str, Path)):
        command = [str(executable)]
    else:
        command = list(map(str, executable))
    script = Path(command[-1])
    name = PACKAGES.get(script.stem, script.stem)
    probe = run_shell_command(join([*command, "--version"]), stdout_file=None,
                              stderr_file=None, uncritical=True)
    words = probe["stdout"].strip().split()
    if probe["returncode"] == 0:
        if len(words) == 1:
            return name, words[0]
        if len(words) == 2 and words[0] in {name, script.stem}:
            return name, words[1]

    message = f"{script.name} did not report a version with --version. Using the legacy fallback."
    if tracker is not None:
        tracker.add_warning(message)
    warn(message)
    python = command[0] if len(command) > 1 else str(script.with_name("python"))
    return name, fallback_version(python, script)


def register_code_version(executable, tracker, record, expected=None):
    """Verify the worker command against an optional Code row or version hash."""
    name, version = executable_version(executable, tracker)
    prior_hash = expected.version_hash if isinstance(expected, Code) else expected
    # Older Psi4 rows store the package version, while the CLI reports the commit.
    if name == "run_psi4" and prior_hash and prior_hash != version:
        match = re.search(r"\+(g[0-9a-f]+)(?:\.|$)", prior_hash)
        if match and match.group(1) == version:
            python = (str(Path(executable).with_name("python")) if isinstance(executable, (str, Path))
                      else str(executable[0]))
            if get_foreign_version(python, name) == prior_hash:
                version = prior_hash
    if prior_hash is not None and prior_hash != version:
        raise ValueError(f"{name} version mismatch: expected {prior_hash}, detected {version}")
    if isinstance(expected, Code) and expected.code != name:
        raise ValueError(f"Expected executable for {expected.code}, detected {name}")

    tag = getattr(record, "code_tag", None)
    if isinstance(expected, Code) and tag and tag != expected.tag:
        raise ValueError(f"Job requires {tag}, supplied code is {expected.tag}")
    code = expected if isinstance(expected, Code) else Code(code=name, tag=tag, version_hash=version)
    response = requests.post(f"{tracker.server_address}/populate/Code",
                             json=code.model_dump(mode="json"), timeout=30)
    response.raise_for_status()
    saved = Code(**response.json())
    if (saved.tag, saved.code, saved.version_hash) != (code.tag, name, version):
        raise ValueError(f"Server returned a different code identity for {code.tag}")
    if "code_tag" in type(record).model_fields:
        record.code_tag = saved.tag
    else:
        message = f"{type(record).__name__} has no code_tag field. Code {saved.tag}, version {version}"
        tracker.add_warning(message)
        warn(message)
    return saved
