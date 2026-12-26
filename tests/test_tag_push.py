"""Exercise the actual pre-push hook against disposable local Git repositories."""
from pathlib import Path

import pytest
from qcp_global_utils.shell_processes.execution import run_shell_command


@pytest.fixture
def repository(tmp_path, monkeypatch):
    hooks = Path(__file__).resolve().parents[1] / ".githooks"
    monkeypatch.chdir(tmp_path)

    def git(*args, expect_failure=False):
        result = run_shell_command(["git", *args], stdout_file=None, stderr_file=None, uncritical=expect_failure)
        assert bool(result["returncode"]) == expect_failure
        return result["stdout"] + result["stderr"]

    # Publish two commits before enabling the hook. The older one needs an ancestry check.
    git("init", "--quiet", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("init", "--bare", "--quiet", "destination.git")
    git("remote", "add", "origin", "destination.git")
    git("commit", "--allow-empty", "-m", "first")
    git("commit", "--allow-empty", "-m", "second")
    git("push", "origin", "main")
    git("config", "core.hooksPath", ".git/hooks")
    (tmp_path / ".git/hooks/pre-push").symlink_to(hooks / "pre-push")
    return git


def test_published_tags_skip_builds(repository):
    git = repository
    git("tag", "-a", "v1.0.0", "HEAD~1", "-m", "first release")
    git("tag", "v1.0.1")
    message = git("push", "--atomic", "origin", "v1.0.0", "v1.0.1")
    assert message.count("Skipping environment builds and pytest") == 2
    git("push", "origin", ":refs/tags/v1.0.0")


@pytest.mark.parametrize("case", ["unpublished", "other-remote", "mixed", "renamed"])
def test_tag_push_falls_back_to_full_checks(repository, case):
    git = repository
    refs = ["refs/tags/v1.0.2"]
    if case == "unpublished":
        git("commit", "--allow-empty", "-m", "unpublished")
    elif case == "other-remote":
        git("init", "--bare", "--quiet", "empty.git")
        git("remote", "set-url", "--push", "origin", "empty.git")
    elif case == "mixed":
        refs.append("HEAD:refs/heads/another")
    elif case == "renamed":
        refs = ["refs/tags/v1.0.2:refs/tags/v1.0.3"]
    git("tag", "-a", "v1.0.2", "-m", "release")

    # The fixture has no dependency checker, so reaching the full hook fails before Conda.
    message = git("push", "--atomic", "origin", *refs, expect_failure=True)
    assert "does not contain tools/check_dependencies.py" in message
