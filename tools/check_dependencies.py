"""Install a project's Conda recipe and optionally its registered worker recipes."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from packaging.requirements import Requirement
from ruamel.yaml import YAML


from push_progress import live_check, progress


class PushCheckpoint:
    """One completion marker per successful step, shared by retries of one commit."""

    def __init__(self, directory):
        self.directory = Path(directory) if directory else None
        if self.directory is not None:
            self.directory.mkdir(parents=True, exist_ok=True)

    def check(self, key, label, action, *args):
        # Show each step and skip only markers created after it completed successfully.
        marker = self.directory / key if self.directory is not None else None
        if marker is not None and marker.is_file():
            progress(f"Checking {label} ... Already checked\n")
            return []

        with live_check(label):
            try:
                failures = action(*args) or []
            except (OSError, subprocess.CalledProcessError) as error:
                failures = [f"{label}: {error}"]
        if failures:
            progress("Failed\n")
            return failures

        # Empty marker creation is atomic across concurrent pushes of the same commit.
        if marker is not None:
            marker.touch()
        progress("Done\n")
        return []


def pip_requirements(recipe):
    # Conda stores pip requirements in a nested dependency group.
    return [item for dep in recipe["dependencies"] if isinstance(dep, dict) for item in dep.get("pip", [])]


def worker_recipe(recipes, worker, entry):
    # Match the registry environment to the name inside its generated recipe.
    name = entry["python_env"]
    matches = [(path, recipe) for path, recipe in recipes if recipe["name"] == name]
    if len(matches) != 1:
        raise ValueError(f"{worker}: expected one generated recipe for {name}, found {len(matches)}")
    path, recipe = matches[0]
    source = re.search(r"^# https://github\.com/([\w.-]+/[\w.-]+)/blob/([0-9a-f]{40})/(.+)$",
                       path.read_text(), re.MULTILINE)
    if source is None:
        raise ValueError(f"{path}: missing pinned upstream recipe URL")
    repo, commit, filename = source.groups()
    revision = re.search(r"\+g([0-9a-f]+)(?:\.|$)", entry["expected_version"])
    if not revision or not commit.startswith(revision[1]):
        raise ValueError(f"{worker}: upstream commit {commit} differs from {entry['expected_version']}")
    pin = f"git+ssh://git@github.com/{repo}.git@{revision[1]}"
    pins = (pin, pin.replace("git+ssh://git@", "git+https://"))
    if not any(package.split("#")[0] in pins for package in pip_requirements(recipe)):
        raise ValueError(f"{path}: missing {pin}")

    return path, f"ssh://git@github.com/{repo}.git", revision[1], commit, filename


def check_git(remote, revisions, temporary):
    # Clone advertised history once per remote so abbreviated pins resolve as they do for pip.
    failures = []
    print(f"[NET] Check {remote}", flush=True)
    with TemporaryDirectory(dir=temporary) as checkout:
        clone = subprocess.run(["git", "clone", "--quiet", "--bare", "--filter=blob:none", remote, checkout])
        if clone.returncode:
            failures.append(f"Could not clone {remote}")
            return failures
        for revision, filenames in revisions.items():
            git = ["git", "-C", checkout]
            result = subprocess.run([*git, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"],
                                    capture_output=True, text=True)
            if result.returncode:
                failures.append(f"{remote}: commit {revision} is unavailable")
                continue
            for expected, filename in filenames:
                if result.stdout.strip() != expected:
                    failures.append(f"{remote}: {revision} does not resolve to {expected}")
                    continue
                read = subprocess.run([*git, "show", f"{expected}:{filename}"], stdout=subprocess.DEVNULL)
                if read.returncode:
                    failures.append(f"{remote}: missing recipe {filename} at {revision}")
    return failures


def check_pip(path, recipe, indexes):
    failures = []
    # Use the worker's declared Python version when checking package candidates.
    deps = recipe["dependencies"]
    version = next((dep.split("=", 1)[1] for dep in deps if isinstance(dep, str)
                    and re.fullmatch(r"python=\d+(?:\.\d+)*", dep)), None)
    print(f"[NET] Check pip package availability for {path.name}", flush=True)
    for item in pip_requirements(recipe):
        if item.startswith("git+"):
            continue
        if item.startswith((".", "/")):
            if not (path.parent / item).exists():
                failures.append(f"{path.name}: missing local requirement {item}")
            continue
        requirement = Requirement(item)
        cmd = [sys.executable, "-m", "pip", "--no-cache-dir", "index", "versions", "--json", requirement.name]
        if version:
            cmd.extend(["--python-version", version])
        key = tuple(cmd)
        if key not in indexes:
            result = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
            indexes[key] = json.loads(result.stdout)["versions"] if result.returncode == 0 else []
        if not any(requirement.specifier.filter(indexes[key])):
            failures.append(f"{path.name}: pip index has no matching release for {item}")
    return failures


def install(recipe, temporary):
    # Use a new prefix for every recipe and fresh download caches for this run.
    print(f"[NET] Download dependencies for {recipe} and install into a temporary local environment", flush=True)
    with TemporaryDirectory(dir=temporary) as staging:
        prefix = Path(staging) / "env"
        env = dict(os.environ, CONDA_PKGS_DIRS=str(temporary / "packages"), PIP_NO_CACHE_DIR="1")
        subprocess.run([os.environ.get("CONDA_EXE") or "conda", "env", "create", "--prefix", prefix,
                        "--file", recipe], cwd=recipe.parent, env=env, check=True)
        print(f"[LOC] Run pip check for {recipe.name}", flush=True)
        subprocess.run([prefix / "bin/python", "-m", "pip", "check"], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recipe", type=Path)
    parser.add_argument("--registry", type=Path)
    args = parser.parse_args()

    # Resolve and install the same files locally and in CI.
    with TemporaryDirectory() as work:
        temporary = Path(work)
        failures = []
        checkpoint = PushCheckpoint(os.environ.get("QCPAPI_PRE_PUSH_CHECKPOINT"))
        yaml = YAML(typ="safe")
        project = args.recipe.resolve()
        recipes = {project: yaml.load(project)}
        targets = {}

        # Collect worker recipe paths and source files before processing any installation.
        if args.registry:
            registry = args.registry.resolve()
            entries = yaml.load(registry)["environment"]
            generated = {p: yaml.load(p) for p in (registry.parent / "run_envos").glob("*.yaml")}
            for worker, settings in entries.items():
                try:
                    path, remote, revision, commit, filename = worker_recipe(generated.items(), worker, settings)
                    recipes[path] = generated[path]
                    targets.setdefault(remote, {}).setdefault(revision, set()).add((commit, filename))
                except (KeyError, ValueError) as error:
                    failures.append(f"{worker}: {error}")

        # Check every distinct Git dependency, including pins in the main project.
        for recipe in recipes.values():
            for item in pip_requirements(recipe):
                if item.startswith("git+"):
                    remote, revision = item[4:].split("#", 1)[0].rsplit("@", 1)
                    targets.setdefault(remote, {}).setdefault(revision, set())
        for remote, revisions in targets.items():
            repository = remote.rsplit("/", 1)[-1].removesuffix(".git")
            key = "git-" + sha256(remote.encode()).hexdigest()
            label = f"{repository} Git pins ({', '.join(sorted(revisions))})"
            failures.extend(checkpoint.check(key, label, check_git, remote, revisions, temporary))

        # Cache network probes individually and share pip index responses across recipes.
        if not failures:
            indexes = {}
            for path, recipe in recipes.items():
                key = "project" if path == project else f"worker-{path.name}"
                name = recipe["name"]
                failures.extend(checkpoint.check(f"{key}-pip", f"{name} pip packages", check_pip, path, recipe, indexes))
        if failures:
            print("ERROR: Dependency reachability check failed", file=sys.stderr)
            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)
            raise SystemExit("No environments were installed.")

        # Install only after preflight succeeds for the whole set of environments.
        for path, recipe in recipes.items():
            key = "project" if path == project else f"worker-{path.name}"
            failures.extend(checkpoint.check(f"{key}-install", f"{recipe['name']} Conda environment",
                                             install, path, temporary))
        if failures:
            print("ERROR: Environment installation check failed", file=sys.stderr)
            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)
        raise SystemExit(bool(failures))


if __name__ == "__main__":
    main()
