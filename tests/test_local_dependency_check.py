import json
from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml


@pytest.fixture
def exporter():
    from qcpAPI.bin import export
    return export


def test_local_dependency_checkout(exporter, tmp_path, monkeypatch):
    # Record the source commit used to build a package installed from a local directory.
    checkout = tmp_path / "local package"
    subprocess.run(["git", "init", "-q", checkout], check=True)
    git = ["git", "-C", checkout, "-c", "user.name=test", "-c", "user.email=test@example.org"]
    subprocess.run([*git, "commit", "-qm", "initial", "--allow-empty"], check=True)
    revision = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()[:9]
    source = json.dumps({"dir_info": {"editable": True}, "url": checkout.as_uri()})
    package = SimpleNamespace(version=f"1.0+g{revision}", read_text=lambda key: source)
    monkeypatch.setattr(exporter, "distribution", lambda name: package)
    exporter.check_dependency("qcp_objects", revision)

    # A pin mismatch and local checkout edits are separate failures.
    with pytest.raises(ValueError, match="recipe pins"):
        exporter.check_dependency("qcp_objects", revision[::-1] + "0")
    (checkout / "scratch.txt").touch()
    (checkout / "model.py").touch()
    subprocess.run([*git, "add", "model.py"], check=True)
    with pytest.raises(ValueError, match="dirty checkout") as error:
        exporter.check_dependency("qcp_objects", revision)
    assert "?? scratch.txt" in str(error.value) and "A  model.py" in str(error.value)

    # Even a clean checkout may have moved since the package was installed.
    subprocess.run([*git, "add", "scratch.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "next revision"], check=True)
    with pytest.raises(ValueError, match="installed build"):
        exporter.check_dependency("qcp_objects", revision)


def test_read_only_recipe_check(exporter, tmp_path, monkeypatch, capsys):
    # Model a Git installation without a retained source checkout.
    prefix = tmp_path / "qcpAPI_restore-run"
    (prefix / "conda-meta").mkdir(parents=True)
    (prefix / "conda-meta/ruamel.json").write_text(json.dumps({"name": "ruamel.yaml", "version": "0.18.16"}))
    monkeypatch.setattr(sys, "prefix", str(prefix))
    recipe = tmp_path / "recipe.yaml"
    package = SimpleNamespace(version="1.0+g1234567", read_text=lambda key: None)
    monkeypatch.setattr(exporter, "distribution", lambda name: package)
    if find_spec("qcp_global_utils.git_hooks") is not None:
        from qcp_global_utils import git_hooks

        monkeypatch.setattr(git_hooks.metadata, "distribution", lambda name: package)
    data = {"name": prefix.name, "dependencies": ["ruamel.yaml", {"pip": ["git+https://example.org/qcp_orm.git@1234567"]}]}
    contents = yaml.safe_dump(data)
    recipe.write_text(contents)
    assert exporter.check_environment(recipe, ["qcp_orm"]) == 0
    assert recipe.read_text() == contents

    # Reject a dirty installed build or a Python from a different Conda environment.
    package.version += ".d20261211"
    assert exporter.check_environment(recipe, ["qcp_orm"]) == 1
    assert "is dirty" in capsys.readouterr().err
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    assert exporter.check_environment(recipe, ["qcp_orm"]) == 1
    assert "requires Conda environment" in capsys.readouterr().err
    assert recipe.read_text() == contents


def test_export_cli(exporter, monkeypatch, tmp_path):
    from qcpAPI.cli import main

    # Forward the subcommand arguments and keep check failures visible to hooks.
    calls = []
    monkeypatch.setattr(exporter, "main_parser", lambda *args, **kwargs: calls.append(kwargs))
    recipe = str(tmp_path / "recipe.yml")
    main(["export", "-f", recipe])
    assert calls == [{"argv": ["-f", recipe], "command": "qcp_api export"}]
    monkeypatch.setattr(exporter, "check_environment", lambda path, names: 1)
    with pytest.raises(SystemExit) as exc:
        main(["export", "--check", "-f", recipe])
    assert exc.value.code == 1
    assert len(calls) == 1
