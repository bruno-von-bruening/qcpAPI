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
    """Record each completed check in its own marker file."""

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


def environment_checkpoint(checkpoint, path, legacy_key):
    """Share pip and install results for identical recipes across local pushes."""
    if checkpoint.directory is None:
        return checkpoint

    # The recipe includes the environment name, upstream pins, channels and dependencies.
    content = path.read_bytes()
    digest = sha256(content).hexdigest()
    root = checkpoint.directory.parent
    registry = PushCheckpoint(root / "environments" / digest)

    # Recover prior successes only when the old commit contained the exact recipe bytes.
    if not path.is_relative_to(Path.cwd()):
        return registry
    relative = path.relative_to(Path.cwd())
    for step in ("pip", "install"):
        marker = registry.directory / step
        if marker.exists():
            continue
        for old in root.glob(f"*/{legacy_key}-{step}"):
            commit = old.parent.name
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
                continue
            result = subprocess.run(["git", "show", f"{commit}:{relative}"], capture_output=True)
            if result.returncode == 0 and result.stdout == content:
                marker.touch()
                break
    return registry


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
    recorded = re.search(r"\+g([0-9a-f]+)(?:\.|$)", entry["expected_version"])
    revision = entry.get("expected_revision") or (recorded[1] if recorded else None)
    if not revision or not commit.startswith(revision):
        raise ValueError(f"{worker}: upstream commit {commit} differs from {entry['expected_version']}")
    pin = f"git+ssh://git@github.com/{repo}.git@{revision}"
    pins = (pin, pin.replace("git+ssh://git@", "git+https://"))
    if not any(package.split("#")[0] in pins for package in pip_requirements(recipe)):
        raise ValueError(f"{path}: missing {pin}")

    return path, f"ssh://git@github.com/{repo}.git", revision, commit, filename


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


def check_git_pins(checkpoint, remote, revisions, temporary):
    """Probe outstanding pins in one clone and share successful hash checks across pushes."""
    repository = remote.rsplit("/", 1)[-1].removesuffix(".git")
    label = f"{repository} Git pins ({', '.join(sorted(revisions))})"
    if checkpoint.directory is None:
        return checkpoint.check("", label, check_git, remote, revisions, temporary)

    # A legacy marker covers every pin and recipe checked for this remote in this snapshot.
    remote_key = sha256(remote.encode()).hexdigest()
    legacy = (checkpoint.directory / f"git-{remote_key}").is_file()
    registry = checkpoint.directory.parent / "git-pins" / remote_key
    registry.mkdir(parents=True, exist_ok=True)
    pending = {}
    markers = []
    for revision, files in revisions.items():
        # Only commit hashes are immutable. Branch names and tags get a fresh probe.
        if re.fullmatch(r"[0-9a-fA-F]{7,64}", revision):
            digest = sha256(json.dumps(sorted(files)).encode()).hexdigest()
            marker = registry / f"{revision}-{digest}"
            if legacy:
                marker.touch()
            if marker.is_file():
                continue
            markers.append(marker)
        pending[revision] = files

    if not pending:
        progress(f"Checking {label} ... Already checked\n")
        return []

    # Publish markers only after verifying the revisions and their required upstream files.
    failures = PushCheckpoint(None).check("", label, check_git, remote, pending, temporary)
    if not failures:
        for marker in markers:
            marker.touch()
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
            failures.extend(check_git_pins(checkpoint, remote, revisions, temporary))

        # Reuse environment checks across pushes with identical recipe content.
        environments = {
            path: environment_checkpoint(checkpoint, path, "project" if path == project else f"worker-{path.name}")
            for path in recipes
        }

        # Cache network probes individually and share pip index responses across recipes.
        skip_pip = os.environ.get("QCPAPI_SKIP_PIP_CHECKS") == "1"
        if skip_pip:
            progress("Skipping pip package availability checks (QCPAPI_SKIP_PIP_CHECKS=1)\n")
        elif not failures:
            indexes = {}
            for path, recipe in recipes.items():
                name = recipe["name"]
                failures.extend(environments[path].check("pip", f"{name} pip packages", check_pip, path, recipe, indexes))
        if failures:
            print("ERROR: Dependency reachability check failed", file=sys.stderr)
            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)
            raise SystemExit("No environments were installed.")

        # Install only after preflight succeeds for the whole set of environments.
        if skip_pip or os.environ.get("QCPAPI_SKIP_ENV_BUILDS") == "1":
            progress("Skipping all Conda environment builds\n")
            raise SystemExit(0)
        if os.environ.get("QCPAPI_SKIP_WORKER_BUILDS") == "1" and args.registry:
            progress("Skipping worker environment builds (QCPAPI_SKIP_WORKER_BUILDS=1)\n")
            recipes = {project: recipes[project]}
        for path, recipe in recipes.items():
            failures.extend(environments[path].check("install", f"{recipe['name']} Conda environment",
                                                    install, path, temporary))
        if failures:
            print("ERROR: Environment installation check failed", file=sys.stderr)
            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)
        raise SystemExit(bool(failures))


if __name__ == "__main__":
    main()
