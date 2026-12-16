#!/usr/bin/env python

import argparse
from contextlib import redirect_stdout
from importlib.metadata import distribution
from importlib.util import find_spec
import json
from pathlib import Path
import re
import shlex
import sys
from urllib.parse import unquote, urlsplit
import warnings

from qcp_global_utils.shell_processes.execution import run_shell_command
from qcp_versioning.helper import get_version_hash
from qcp_versioning.package_docu import main_parser
from ruamel.yaml import YAML

from util.code_version import warn_if_dirty


MAIN_PKG='qcpAPI'
DEPENDENCIES=[
    'qcp_global_utils',
    'qcp_objects',
    'qcp_orm',
    # 'run_camcasp',
    # 'run_psi4',
]


def checkout_git(checkout, *args):
    # Avoid refreshing a dependency's Git index during a read-only check.
    command = shlex.join(["git", "--no-optional-locks", "-C", str(checkout), *args])
    with redirect_stdout(None):
        result = run_shell_command(command, stdout_file=None, stderr_file=None)
    return result["stdout"].rstrip()


def check_dependency(name, pin):
    # Use the same version hash as the exporter and reject dirty installed builds.
    package = distribution(name)
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        warn_if_dirty(name, package.version)
    revision = get_version_hash(package.version, name)
    source = json.loads(package.read_text("direct_url.json") or "{}")
    commit = source.get("vcs_info", {}).get("commit_id", revision)

    # For a pip directory install, verify both the checkout and the installed build.
    url = urlsplit(source.get("url", ""))
    if "dir_info" in source and url.scheme == "file" and url.netloc in ("", "localhost"):
        checkout = Path(unquote(url.path))
        status = checkout_git(checkout, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")
        if status:
            raise ValueError(f"dirty checkout {checkout}\n{status}")
        commit = checkout_git(checkout, "rev-parse", "HEAD")
        if not commit.startswith(revision):
            raise ValueError(f"{checkout} is at {commit}; installed build is {package.version}")

    # A full recipe hash requires a verifiable full commit from pip or Git.
    if not commit.startswith(pin) or not commit.startswith(revision):
        raise ValueError(f"recipe pins {pin}; installed {package.version} ({commit})")
    print(f"[LOC] {name} {package.version} matches {pin}")


def check_environment(path, names):
    # Verify the running interpreter independently of the shell's activation state.
    recipe = YAML(typ="safe").load(path)
    prefix = Path(sys.prefix)
    if prefix.name != recipe["name"] or not (prefix / "conda-meta").is_dir():
        print(f"ERROR: {path} requires Conda environment {recipe['name']}; running Python from {prefix}", file=sys.stderr)
        return 1

    # Use the shared local recipe check before qcpAPI's stricter checkout verification.
    failed = False
    if find_spec("qcp_global_utils.git_hooks") is not None:
        from qcp_global_utils.git_hooks import check_recipe, installed_conda_packages

        installed = installed_conda_packages(prefix)
        issues = check_recipe(path, str(path), prefix, installed, MAIN_PKG, {})
        # Older shared checks reject bare Conda package names containing dots.
        dotted_name_issue = re.escape(str(path)) + r": unsupported Conda dependency spec: ([\w-]+(?:\.[\w-]+)+)"
        for issue in issues:
            match = re.fullmatch(dotted_name_issue, issue)
            if match and match[1] in installed:
                continue
            print(f"ERROR: [LOC] {issue}", file=sys.stderr)
            failed = True

    # Locate each custom Git pin in the recipe's pip requirements.
    requirements = [item for dep in recipe["dependencies"] if isinstance(dep, dict) for item in dep.get("pip", [])]
    for name in names:
        try:
            pattern = rf"git\+[^#]+/{re.escape(name)}\.git@([0-9a-fA-F]{{4,64}})(?:#.*)?"
            pins = [m[1].lower() for item in requirements if (m := re.fullmatch(pattern, item))]
            if len(pins) != 1:
                raise ValueError(f"expected one Git commit pin for {name} in {path}, found {len(pins)}")
            check_dependency(name, pins[0])
        except Exception as error:
            print(f"ERROR: [LOC] {name}: {error}", file=sys.stderr)
            failed = True
    return int(failed)


def main():
    # Keep export and installation options delegated to the shared package exporter.
    if "--check" not in sys.argv[1:]:
        if any(flag in sys.argv[1:] for flag in ("--help", "-h")):
            print("Read-only check: --check -f RECIPE verifies the active environment and installed dependency pins.")
        return main_parser(MAIN_PKG, DEPENDENCIES)

    # Check mode accepts only a recipe and never invokes an updater.
    parser = argparse.ArgumentParser(description="Check installed qcpAPI dependencies against a Conda recipe.")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("-f", "--env-file", required=True, type=Path)
    args = parser.parse_args()
    return check_environment(args.env_file, DEPENDENCIES)


if __name__ == "__main__":
    raise SystemExit(main())
