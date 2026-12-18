from pathlib import Path
import sys

import pytest


@pytest.mark.parametrize("matches", [True, False])
def test_push_worker_uses_pinned_release(tmp_path, monkeypatch, matches):
    # Point the runner at a synthetic installed worker and its committed release pin.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import run_push_tests as runner

    install = tmp_path / "install"
    recipes = install / "run_envos"
    recipes.mkdir(parents=True)
    entry = dict(python_env="sample_worker", script="sample_worker", expected_version="2.0", expected_revision="a" * 40)
    (install / "env_setup.yml").write_text(runner.yaml.safe_dump({"environment": {"sample_worker": entry}}))
    (recipes / "sample_worker_env.yaml").write_text("name: sample_worker\n")
    python = tmp_path / "envs/test_sample_worker/bin/python"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(runner, "get_conda_base", lambda: tmp_path)
    monkeypatch.setattr(runner, "configured_command", lambda settings: settings.python_env)
    version = entry["expected_version"] if matches else "1.0"
    monkeypatch.setattr(runner, "executable_version", lambda command: (command, version))

    # Keep the release pin intact and stop before pytest if the installed worker differs.
    if matches:
        registry = runner.test_worker_registry(tmp_path)
        assert registry["environment"]["sample_worker"] == {**entry, "python_env": "test_sample_worker"}
    else:
        with pytest.raises(ValueError, match="test_sample_worker reports"):
            runner.test_worker_registry(tmp_path)


def test_resume_aborted_environment_install(tmp_path, monkeypatch):
    # Use two recipes and exercise the same check sequence as a push.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import check_dependencies as checker

    flags = ["QCPAPI_SKIP_PIP_CHECKS", "QCPAPI_SKIP_ENV_BUILDS", "QCPAPI_SKIP_WORKER_BUILDS"]
    for flag in flags:
        monkeypatch.delenv(flag, raising=False)
    project = tmp_path / "project.yaml"
    project.write_text("name: qcpAPI_restore-run\ndependencies: []\n")
    registry = tmp_path / "registry.yaml"
    registry.write_text("environment: {run_psi4: {}}\n")
    worker = tmp_path / "run_envos" / "psi4.yaml"
    worker.parent.mkdir()
    worker.write_text("name: run_psi4\ndependencies: []\n")
    monkeypatch.setattr(sys, "argv", ["checker", str(project), "--registry", str(registry)])
    monkeypatch.setattr(checker, "worker_recipe", lambda *args: (worker, "remote", "8554ee071", "commit", "recipe"))

    # Interrupt the second install after preflight and the project install have succeeded.
    calls = []

    def check_git(*args):
        calls.append("git")
        return []

    def check_packages(path, *args):
        calls.append(f"pip-{path.name}")
        return []

    def install(path, temporary):
        calls.append(path.name)
        if path == worker:
            raise KeyboardInterrupt

    monkeypatch.setattr(checker, "check_git", check_git)
    monkeypatch.setattr(checker, "check_pip", check_packages)
    monkeypatch.setattr(checker, "install", install)
    monkeypatch.setenv("QCPAPI_PRE_PUSH_CHECKPOINT", str(tmp_path / ".qcpapi-pre-push" / "commit-a"))
    with pytest.raises(KeyboardInterrupt):
        checker.main()
    all_steps = ["git", "pip-project.yaml", "pip-psi4.yaml", project.name, worker.name]
    assert calls == all_steps

    # Retry, repeat, change commits, then perform a manual check with no checkpoint.
    monkeypatch.setattr(checker, "install", lambda path, tmp: calls.append(path.name))
    for key, expected in [("commit-a", [worker.name]), ("commit-a", []), ("commit-b", []), ("", all_steps)]:
        monkeypatch.setenv("QCPAPI_PRE_PUSH_CHECKPOINT", str(tmp_path / ".qcpapi-pre-push" / key) if key else "")
        calls.clear()
        with pytest.raises(SystemExit) as done:
            checker.main()
        assert done.value.code == 0
        assert calls == expected

    # Changing only the worker recipe leaves the qcpAPI result reusable.
    worker.write_text("name: run_psi4\ndependencies: [numpy]\n")
    monkeypatch.setenv("QCPAPI_PRE_PUSH_CHECKPOINT", str(tmp_path / ".qcpapi-pre-push" / "commit-c"))
    calls.clear()
    with pytest.raises(SystemExit) as done:
        checker.main()
    assert done.value.code == 0
    assert calls == ["pip-psi4.yaml", worker.name]

    # Use a fresh registry to verify what each skip flag leaves pending.
    monkeypatch.setenv("QCPAPI_PRE_PUSH_CHECKPOINT", str(tmp_path / "quick" / "commit"))
    for flag, expected in zip([*flags, None], [["git"], all_steps[1:3], [project.name], [worker.name]], strict=True):
        if flag:
            monkeypatch.setenv(flag, "1")
        calls.clear()
        with pytest.raises(SystemExit) as done:
            checker.main()
        assert done.value.code == 0
        assert calls == expected
        if flag:
            monkeypatch.delenv(flag)


def test_failed_preflight_step_is_retried(tmp_path, monkeypatch):
    # Record the completed Git check while a dependency resolution fails.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import check_dependencies as checker

    directory = tmp_path / "commit"
    checkpoint = checker.PushCheckpoint(directory)
    calls = []

    def probe(step, failures):
        calls.append(step)
        return failures

    assert checkpoint.check("git", "Git pins", probe, "git", []) == []
    assert checkpoint.check("pip", "pip availability", probe, "pip", ["missing package"]) == ["missing package"]

    # A new process can reuse successes and must retry the failed pip check.
    resumed = checker.PushCheckpoint(directory)
    assert resumed.check("git", "Git pins", probe, "git", []) == []
    assert resumed.check("pip", "pip availability", probe, "pip", []) == []
    assert calls == ["git", "pip", "pip"]


def test_git_pin_registry_tracks_remote_revision_and_recipe(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import check_dependencies as checker

    # A completed legacy remote check seeds the registry from the same push snapshot.
    first = checker.PushCheckpoint(tmp_path / "first")
    remote = "ssh://git@example.test/run_horton.git"
    (first.directory / ("git-" + checker.sha256(remote.encode()).hexdigest())).touch()
    pin = {"8554ee071": {("8554ee071" + "0" * 31, "install/env.yaml")}}
    calls = []
    monkeypatch.setattr(checker, "check_git", lambda url, refs, tmp: calls.append((url, refs)))
    checker.check_git_pins(first, remote, pin, tmp_path)
    later = checker.PushCheckpoint(tmp_path / "later")
    checker.check_git_pins(later, remote, pin, tmp_path)
    assert calls == []

    # Only new pins need probing. A new repository or recipe must be verified independently.
    extra = {"c0ffee123": set()}
    checker.check_git_pins(later, remote, {**pin, **extra}, tmp_path)
    changed = {"8554ee071": {("8554ee071" + "0" * 31, "other.yaml")}}
    checker.check_git_pins(later, remote, changed, tmp_path)
    checker.check_git_pins(later, "other", pin, tmp_path)
    assert calls == [(remote, extra), (remote, changed), ("other", pin)]
