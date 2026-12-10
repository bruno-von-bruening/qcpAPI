import sys
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from sqlmodel import Session, create_engine, select

from orm_import.database_declaration import Code, Wave_Function
from server_internal.populate.prepare_populate import register_code
from util import code_version


def test_version_requires_a_successful_worker_report(tmp_path):
    # A failed probe cannot register a package version or a hash of the script.
    script = tmp_path / "worker.py"
    script.write_text("import sys\nprint('1.2')\nsys.exit(2)\n")
    with pytest.raises(ValueError, match="--version exited with status 2"):
        code_version.executable_version((sys.executable, script))

    script.write_text("print('unexpected multiword help output')\n")
    with pytest.raises(ValueError, match="must print"):
        code_version.executable_version((sys.executable, script))


@pytest.mark.parametrize(("output", "name"), [
    ("1.2", "worker"), ("scientific_code 1.2", "scientific_code"),
    ("scientific_code 1.2 (g1234567)", "scientific_code"),
])
def test_version_uses_reported_identity(tmp_path, output, name):
    script = tmp_path / "worker.py"
    script.write_text(f"print({output!r})\n")
    assert code_version.executable_version((sys.executable, script)) == (name, "1.2")


def test_producer_tag_round_trip(tmp_path, monkeypatch):
    # Use the real executable probe and Code registration with a local database.
    script = tmp_path / "run_psi4_exe.py"
    def install_worker(version):
        script.write_text(
            "import sys\nassert sys.argv[1:] == ['--version']\n"
            f"print('run_psi4 {version}')\n"
        )

    command = (sys.executable, script)
    install_worker("0.2.1.dev6+g174781a37")
    tracker = SimpleNamespace(server_address="http://test")
    engine = create_engine("sqlite://")
    Code.__table__.create(engine)
    with Session(engine) as session:
        def post(url, *, json, timeout):
            assert url == "http://test/populate/Code"
            data = register_code(session, json)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)

        monkeypatch.setattr(code_version.requests, "post", post)
        tag = code_version.populate_code_tag(tracker.server_address, command)
        assert code_version.populate_code_tag(tracker.server_address, command) == tag
        row, = session.exec(select(Code)).all()
        assert row.reported_version == "0.2.1.dev6+g174781a37"

        # A queued producer must match the executable at execution time.
        job = Wave_Function(method="hf", basis="sto-3g", protocol={"type": "pk"}, blank=True)
        if "code_tag" in type(job).model_fields:
            job.code_tag = tag
        else:
            tracker.add_warning = lambda message: None
        assert code_version.register_code_version(command, tracker, job, expected=row).tag == tag
        install_worker("0.2.1.dev7+g1111111")
        with pytest.raises(ValueError, match="version mismatch"):
            code_version.register_code_version(command, tracker, job, expected=row)

        # Wave-function workers can also receive only the tag of the registered producer.
        if "code_tag" in type(job).model_fields:
            with pytest.raises(HTTPException) as conflict:
                code_version.register_code_version(command, tracker, job)
            assert conflict.value.status_code == 409
        assert session.get(Code, tag).reported_version == "0.2.1.dev6+g174781a37"


@pytest.mark.skipif("code_tag" not in Wave_Function.model_fields, reason="Requires a versioned wave function")
def test_wave_function_population_uses_configured_executable(tmp_path, monkeypatch):
    from server_external.client import util as client_util
    from server_external.populate import main as population

    # Exercise population with an executable whose reported version differs from its reference.
    script = tmp_path / "run_psi4_exe.py"
    script.write_text("import sys\nassert sys.argv[1:] == ['--version']\nprint('run_psi4 1.2+g1234567')\n")
    config = tmp_path / "config.yaml"
    config.write_text(f"environment:\n  run_psi4:\n    python_env: worker\n    script: {script}\n    expected_version: '1.0'\n")
    levels = tmp_path / "levels.yaml"
    levels.write_text("- method: hf\n  basis: sto-3g\n  protocol: {type: pk}\n")
    monkeypatch.setattr(client_util, "get_python_from_conda_env", lambda name: sys.executable)

    # Inspect both outgoing requests to establish which registered tag the job references.
    posted = []
    def save_code(url, *, json, timeout):
        assert url.endswith("/populate/Code")
        assert json["reported_version"] == "1.2+g1234567"
        tag = Code(**json).tag
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"tag": tag})

    monkeypatch.setattr(code_version.requests, "post", save_code)
    monkeypatch.setattr(population, "post_populate", lambda url, *, json: posted.append(json))
    population.main([str(levels)], "http://test", str(config), Wave_Function)
    assert posted[0]["records"][0]["code_tag"] == "run_psi4@1.2+g1234567"


@pytest.mark.parametrize("fields", [
    {"version_hash": "1"}, {"reported_version": "1", "version_hash": "1"},
    {"reported_version": "1", "version_tag": "alias"}, {"reported_version": " "},
])
def test_registration_rejects_invalid_version_fields(fields):
    # Rejection happens before attempting a database write.
    with pytest.raises(HTTPException) as exc:
        register_code(None, {"code": "run_psi4", **fields})
    assert exc.value.status_code == 422
