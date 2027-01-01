from pathlib import Path
import sys
import warnings

import pytest
import yaml

from qcpAPI.bin import populate
from server_external.client import util as client_util
from util import dependency_envo


def test_client_rejects_missing_config_import_before_contacting_server(tmp_path, monkeypatch):
    from qcpAPI.bin import client
    import requests

    # A missing local import must abort startup even in normal production mode.
    missing = tmp_path / "env_setup.yaml"
    config = tmp_path / "client.yaml"
    config.write_text(yaml.safe_dump({"imports": str(missing), "host": "localhost", "port": 8000}))
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("Unexpected server request"))

    with pytest.raises(Exception) as error:
        client.main(["-c", str(config), "-p", "wfn"])
    assert str(missing) in str(error.value)


@pytest.mark.parametrize("properties", [["isosurf"], ["part", "kld"]])
def test_client_resolves_every_stage_before_contacting_server(tmp_path, monkeypatch, properties):
    from qcpAPI.bin import client
    import requests

    # The missing density dispatcher is either the lead or a follow-up worker.
    config = tmp_path / "client.yaml"
    dispatcher = tmp_path / "qcp_dens"
    workers = {"qcp_dens": {"python_env": "local", "script": str(dispatcher)},
               "horton": {"python_env": "local", "script": sys.executable}}
    config.write_text(yaml.safe_dump({"environment": workers, "host": "localhost", "port": 8000}))
    monkeypatch.setattr(client_util, "get_python_from_conda_env", lambda env: sys.executable)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("Unexpected server request"))

    with pytest.raises(FileNotFoundError, match=str(dispatcher)):
        client.main(["-c", str(config), "--method", "MBIS", "-p", *properties])


def test_audit_checks_local_executables_against_reference(tmp_path, monkeypatch):
    # Use real version output while resolving the test environment to the current interpreter.
    monkeypatch.setattr(client_util, "get_python_from_conda_env", lambda env: sys.executable)
    script = tmp_path / "producer.py"
    script.write_text("print('1.2+g1234567')\n")
    names = ("matched", "changed", "missing")
    workers = {name: {"python_env": "local", "script": str(script)} for name in names}
    workers["missing"]["script"] = str(tmp_path / "missing.py")
    local = tmp_path / "local.yaml"
    local.write_text(yaml.safe_dump({"environment": workers}))

    # A missing executable must still be reported after a separate version mismatch.
    reference = tmp_path / "reference.yaml"
    pins = {name: {**entry, "expected_version": "1.2+g1234567" if name == "matched" else "1.1"}
            for name, entry in workers.items()}
    reference.write_text(yaml.safe_dump({"environment": pins}))
    with pytest.warns(UserWarning) as emitted:
        issues = dependency_envo.check_dependencies(local, reference)
    assert [str(w.message) for w in emitted] == issues
    assert len(issues) == 2
    assert "changed" in issues[0] and "expects 1.1, found 1.2+g1234567" in issues[0]
    assert "missing" in issues[1] and "could not check" in issues[1]


@pytest.mark.parametrize(("name", "checked"), [
    ("wfn", {"run_psi4"}), ("Molecular_Polarizability", {"run_psi4"}),
    ("dispol", {"camcasp"}),
    ("kld", {"qcp_dens"}), ("isosurf", {"qcp_dens"}), ("espdmp", {"qcp_dens"}),
    ("esprho", {"qcp_dens"}), ("espcmp", {"qcp_dens"}),
    ("Conformation", set()), ("grid_setup", set()),
])
def test_populate_checks_only_matching_workers(tmp_path, monkeypatch, name, checked):
    from orm_import.utils import get_object_for_tag
    from server_external.populate import main as implementation

    # An old density_esp entry must not displace the registered density dispatcher.
    scripts = ("run_psi4", "horton", "camcasp", "gdma", "qcp_dens", "density_esp")
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"environment": {
        key: {"python_env": key, "script": key, "expected_version": "1"} for key in scripts
    }}))
    calls = []
    def probe(command):
        calls.append(command)
        return command, "2"

    monkeypatch.setattr(dependency_envo, "configured_command", lambda entry: entry.python_env)
    monkeypatch.setattr(dependency_envo, "executable_version", probe)
    monkeypatch.setattr(dependency_envo, "reference_config", lambda: config)
    monkeypatch.setattr(populate, "process_client_args", lambda *a, **kw: ("http://local", str(config)))
    if hasattr(get_object_for_tag(name), "job_key"):
        monkeypatch.setattr(client_util, "get_python_exc_and_script", lambda config, worker: worker)
        monkeypatch.setattr("util.code_version.populate_code_tag", lambda address, command: command)
        monkeypatch.setattr(implementation, "post_populate", lambda *a, **kw: calls.append("submit"))
    else:
        monkeypatch.setattr(implementation, "main", lambda *a, **kw: calls.append("submit"))

    # An example is offline. Submission probes only eligible producers before it runs.
    populate.main(["-p", "wfn", "--example"])
    assert not calls
    with warnings.catch_warnings(record=True) as emitted:
        warnings.simplefilter("always")
        populate.main(["-p", name, "-c", str(config)])
    assert calls[-1] == "submit" and set(calls[:-1]) == checked
    assert [str(w.message).split()[0] for w in emitted] == calls[:-1]


@pytest.mark.parametrize(("methods", "tags"), [
    (["BSISA", "GDMA", "GDMA"], ["camcasp"] * 3),
    (["LISA", "MBIS"], ["horton"] * 2),
    (["BS-ISA", "LISA", "DMA"], ["camcasp", "horton", "camcasp"]),
    ("BS_ISA", ["camcasp"]),
    ("MBIS", ["horton"]),
])
def test_partitioning_checks_only_requested_producers(tmp_path, monkeypatch, methods, tags):
    # Make every probe produce a mismatch, including any unrelated worker.
    config = tmp_path / "client.yml"
    config.write_text(yaml.safe_dump({"environment": {
        key: {"python_env": key, "script": key, "expected_version": "1"}
        for key in ("horton", "camcasp")
    }}))
    monkeypatch.setattr(populate, "process_client_args", lambda *a, **kw: ("http://local", str(config)))
    monkeypatch.setattr(dependency_envo, "reference_config", lambda: config)
    monkeypatch.setattr(dependency_envo, "configured_command", lambda entry: entry.python_env)
    monkeypatch.setattr(dependency_envo, "executable_version", lambda command: (command, "2"))
    monkeypatch.setattr(client_util, "get_python_exc_and_script", lambda config, worker: worker)
    monkeypatch.setattr("util.code_version.populate_code_tag", lambda address, command: command)
    submitted = {}
    monkeypatch.setattr("server_external.populate.main.post_populate", lambda url, json: submitted.update(json))

    # Cover explicit records and the CLI default request.
    if isinstance(methods, list):
        source = tmp_path / "part.yml"
        source.write_text(yaml.safe_dump({"records": [{"method": method} for method in methods]}))
        args = ["-f", str(source)]
    else:
        args = ["--method", methods]

    with pytest.warns(UserWarning) as emitted:
        populate.main(["-p", "part", "-c", str(config), *args])
    assert sorted(str(w.message).split()[0] for w in emitted) == sorted(set(tags))
    assert [row["code_tag"] for row in submitted.get("records", [submitted])] == tags


def test_worker_config_rejects_old_version_key():
    from pydantic import ValidationError
    from util.config import env_entry

    with pytest.raises(ValidationError, match="version"):
        env_entry(python_env="worker", script="worker.py", version="1")


def test_generated_worker_recipes_use_registered_git_pins(monkeypatch):
    from runpy import run_path

    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "tools"))
    from check_dependencies import worker_recipe

    generator = run_path(str(root / "install" / "env_setup.py"))
    registry = yaml.safe_load((root / "install" / "env_setup.yml").read_text())["environment"]
    directory = root / "install" / "run_envos"
    assert not list(directory.glob("*.yaml"))
    recipes = [(path, yaml.safe_load(path.read_text())) for path in directory.glob("*.yml")]
    for name, entry in registry.items():
        _, remote, revision, commit, _ = worker_recipe(recipes, name, entry)
        assert commit.startswith(revision)
        assert generator["worker_pin"](name, entry) == f"git+{remote}@{revision}"

    # Regenerating Horton from older upstream pins must reproduce the shipped dependencies.
    horton = yaml.safe_load((directory / "run_horton_env.yml").read_text())
    packages = next(dep["pip"] for dep in horton["dependencies"] if isinstance(dep, dict) and "pip" in dep)
    stale = [item.rsplit("@", 1)[0] + "@old" if any(repo in item for repo in
             ("/qcp_density_operations.git@", "/qcp_objects.git@")) else item for item in packages]
    generator["align_horton_pins"](stale, directory / "qcp_dens_env.yml")
    assert stale == packages


@pytest.mark.parametrize("workers", [{}, {"density_esp": {"python_env": "legacy", "script": "legacy"}}])
def test_density_command_uses_shipped_dispatcher_for_missing_entry(tmp_path, monkeypatch, workers):
    # Older configs may declare an empty environment or individual density commands.
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"environment": workers}))
    monkeypatch.setattr(client_util, "configured_command", lambda entry: (entry.python_env, entry.script[0]))

    assert client_util.get_python_exc_and_script(str(config), "density_esp") == ("qcp_dens", "qcp_dens")
