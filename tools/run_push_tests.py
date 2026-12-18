"""Run the push snapshot's pytest suite with the installed scientific workers."""

import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from shlex import join
from tempfile import TemporaryDirectory

import pytest
import yaml
from qcp_global_utils.environment.conda_env import get_conda_base
from qcp_global_utils.shell_processes.execution import run_shell_command
from setuptools_scm import get_version
from server_external.client.util import configured_command
from util.code_version import executable_version
from util.config import env_entry


def test_worker_registry(root):
    # Match each registered worker to the committed recipe by Conda environment name.
    install = root / "install"
    registry = yaml.safe_load((install / "env_setup.yml").read_text())
    recipes = {yaml.safe_load(path.read_text())["name"]: path for path in (install / "run_envos").glob("*.yaml")}
    environments = Path(get_conda_base()) / "envs"

    # Reuse workers tested by their own repositories and build any missing test environments.
    for name, entry in registry["environment"].items():
        recipe = recipes[entry["python_env"]]
        test_env = f"test_{entry['python_env']}"
        if not (environments / test_env / "bin/python").is_file():
            print(f"Creating {test_env} from {recipe.name}", flush=True)
            run_shell_command(join([os.environ["CONDA_EXE"], "env", "create", "-n", test_env,
                                    "-f", str(recipe), "--yes"]), stdout_file=None, stderr_file=None)
        entry["python_env"] = test_env
        _, version = executable_version(configured_command(env_entry(**entry)))

        # Release versions must match. SCM builds can describe the same commit from different tag histories.
        expected = entry["expected_version"]
        if version != expected:
            revision = re.search(r"\.dev\d+\+g([0-9a-f]{7,40})$", expected)
            installed = re.search(r"\.dev\d+\+g([0-9a-f]{7,40})$", version)
            if entry.get("expected_revision") or not revision or not installed or revision[1] != installed[1]:
                raise ValueError(f"{test_env} reports {version}, expected {expected} from {recipe}")
            entry["expected_version"] = version
        print(f"pytest worker {name}: {test_env} ({version})", flush=True)
    return registry


def environment_hash(prefix):
    # Conda records identify builds; wheel manifests identify installed Python files.
    digest = sha256()
    for record in sorted((prefix / "conda-meta").glob("*.json")):
        data = json.loads(record.read_text())
        digest.update(json.dumps([record.name, data.get("sha256") or data.get("md5")]).encode())
    for record in sorted(prefix.glob("lib/python*/site-packages/*.dist-info/RECORD")):
        digest.update(str(record.relative_to(prefix)).encode())
        # A fresh checkout changes the installation URL even for identical package files.
        with record.open(newline="") as manifest:
            for row in sorted(csv.reader(manifest)):
                if not row[0].endswith(".dist-info/direct_url.json"):
                    digest.update(json.dumps(row).encode())
        source = record.with_name("direct_url.json")
        if source.is_file():
            origin = json.loads(source.read_text())
            if origin.get("dir_info", {}).get("editable"):
                return None
            if "vcs_info" in origin:
                digest.update(json.dumps(origin["vcs_info"], sort_keys=True).encode())
    return digest.hexdigest()


def pytest_checkpoint(registry):
    # The push hook scopes this directory to the immutable qcpAPI commit under test.
    directory = os.environ.get("QCPAPI_PRE_PUSH_CHECKPOINT")
    if not directory:
        return None
    environments = Path(get_conda_base()) / "envs"
    prefixes = [Path(sys.prefix), *(environments / entry["python_env"] for entry in registry["environment"].values())]
    hashes = {prefix.name: environment_hash(prefix) for prefix in prefixes}
    if None in hashes.values():
        return None
    key = sha256(json.dumps([registry, hashes], sort_keys=True).encode()).hexdigest()
    checkpoint = Path(directory)
    return checkpoint.parent / "environments" / key / "pytest" / checkpoint.name


def main():
    # Supply build-time metadata for tests which import the pushed source checkout.
    root = Path.cwd()
    get_version(root=str(root), write_to="src/qcpAPI/_version.py")

    # Give every workflow fixture the same test registry for the duration of pytest.
    with TemporaryDirectory() as directory:
        path = Path(directory) / "env_setup.yml"
        registry = test_worker_registry(root)
        path.write_text(yaml.safe_dump(registry, sort_keys=False))
        os.environ["QCPAPI_WORKER_CONFIG"] = str(path)
        marker = pytest_checkpoint(registry)
        if marker is not None and marker.is_file():
            print(f"Reusing successful pytest run: {marker}", flush=True)
            return 0

        # Publish a success marker only after pytest has completed without errors.
        status = pytest.main(["-v", "--durations=10", "tests"])
        if status == 0 and marker is not None:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        return status


if __name__ == "__main__":
    sys.exit(main())
