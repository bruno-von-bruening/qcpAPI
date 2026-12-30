"""Verify the preview uses the population path without leaving any rows behind."""
from pathlib import Path

import pytest
import yaml
from fastapi import HTTPException
from sqlmodel import select

from orm_import.database_declaration import Code, ElectrostaticPartitioning, KLD
from server_internal.populate.populate import PreviewStep, populate_main, preview_population
from test_isa_population import database
from workflow_utils import run_grand_cli, version_only_worker, workflow_server


@pytest.mark.parametrize("flags", [{}, {"force_code": True}, {"force_settings": True}, {"force": True}])
def test_preview_matches_population(database, flags):
    db, common, newer = database
    populate_main(ElectrostaticPartitioning, db, json={"records": [common]})
    row = dict(common, code_tag=newer, extra_settings={"lmax": None})
    data = dict(records=[row, row], kld_code_tag=newer)
    step = PreviewStep(table="ElectrostaticPartitioning", payload=data, **flags)

    # Include duplicate inputs and KLD backfill for the reused variant.
    result = preview_population(db, [step])
    assert len(db.exec(select(ElectrostaticPartitioning)).all()) == 1
    assert not db.exec(select(KLD)).all()
    actual = populate_main(ElectrostaticPartitioning, db, json=data, **flags)
    assert result["tables"][0]["message"] == actual["message"]
    assert result["tables"][0]["counts"] == actual["counts"]
    assert "QUEUED KLD" in result["message"]
    assert len(db.exec(select(KLD)).all()) == 1


def test_preview_rolls_back_invalid_batch(database):
    db, common, _ = database
    code = PreviewStep(table="Code", payload=dict(code="trial", reported_version="1"))
    invalid = PreviewStep(table="ElectrostaticPartitioning",
                          payload={"records": [dict(common, settings={"lmax": -1})]})
    with pytest.raises(HTTPException, match="422"):
        preview_population(db, [code, invalid])
    assert db.get(Code, "trial@1") is None


def test_preview_reports_legacy_partitioning_schema(database):
    db, common, _ = database
    db.connection().exec_driver_sql("ALTER TABLE electrostatic_partitioning "
                                    "RENAME COLUMN method_settings_hash TO old_hash")
    db.commit()
    step = PreviewStep(table="ElectrostaticPartitioning", payload={"records": [common]})
    with pytest.raises(HTTPException, match="schema_update --file") as error:
        preview_population(db, [step])
    assert error.value.status_code == 409


def test_cli_preview(tmp_path):
    import sqlite3
    from contextlib import closing

    # Submit the grid before the fit and include producer registration in the preview.
    root = Path(__file__).resolve().parents[1] / "examples"
    data = {"grid_setup": yaml.safe_load((root / "stockholder_grid.yaml").read_text()),
            "stockholder": yaml.safe_load((root / "isa.yaml").read_text())}
    path = tmp_path / "jobs.yaml"
    path.write_text(yaml.safe_dump(data))
    environment = {**version_only_worker(tmp_path, "horton"), **version_only_worker(tmp_path, "qcp_dens")}
    with workflow_server(tmp_path, environment) as (_, config):
        with closing(sqlite3.connect(tmp_path / "hirshfeld.db")) as db:
            def counts():
                return [db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                        for table in ("code", "grid_setup", "electrostatic_partitioning", "kld")]

            before = counts()
            args = ("populate", "grid_setup", "stockholder", "-f", str(path), "--force-settings")
            output = run_grand_cli(config, *args, "--preview")
            assert "no changes saved" in output and "QUEUED KLD" in output
            assert counts() == before
            run_grand_cli(config, *args)
            assert counts()[0] > before[0] and counts()[1] == before[1] + 1
