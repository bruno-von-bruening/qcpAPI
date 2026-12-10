import sys
import warnings

import pytest
import yaml

from qcpAPI.bin import populate
from server_external.client import util as client_util
from util import dependency_envo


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
    ("ElectrostaticPartitioning", {"horton", "camcasp"}), ("dispol", {"camcasp"}),
    ("kld", {"qcp_dens"}), ("isosurf", {"qcp_dens"}), ("espdmp", {"qcp_dens"}),
    ("esprho", {"density_esp"}), ("espcmp", {"qcp_dens"}),
    ("Conformation", set()), ("grid_setup", set()),
])
def test_populate_checks_only_matching_workers(tmp_path, monkeypatch, name, checked):
    from server_external.populate import main as implementation

    # Every probe will warn, including a dedicated density ESP override if selected.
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
    monkeypatch.setattr(implementation, "main", lambda *a, **kw: calls.append("submit"))

    # An example is offline. Submission probes only eligible producers before it runs.
    populate.main(["-p", "wfn", "--example"])
    assert not calls
    with warnings.catch_warnings(record=True) as emitted:
        warnings.simplefilter("always")
        populate.main(["-p", name, "-c", str(config)])
    assert calls[-1] == "submit" and set(calls[:-1]) == checked
    assert [str(w.message).split()[0] for w in emitted] == calls[:-1]


def test_worker_config_rejects_old_version_key():
    from pydantic import ValidationError
    from util.config import env_entry

    with pytest.raises(ValidationError, match="version"):
        env_entry(python_env="worker", script="worker.py", version="1")
