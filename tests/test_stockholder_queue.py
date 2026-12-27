"""Stockholder filters and dependency checks on pending KLD calculations."""
import pytest
from sqlalchemy import event
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine, select

from orm_import.database_declaration import (
    Code, Compound, Conformation, ElectrostaticPartitioning, FCHK_File, ISA_Weights, KLD,
    Wave_Function, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus
from orm_import.utils import get_job_for_tag, get_object_for_tag
from qcpAPI.bin import client
from server_external.launch_server import app_setup
from server_external.populate.main import main as populate
from server_internal.dependencies import refresh_before_commit, track_changes
from util.config import qcAPI_storage_info


def test_gisa_roundoff_is_local_to_evaluation():
    from unittest.mock import Mock
    from run_routines.worker_config import evaluation_solution
    from util.producers import PartitionMethod

    # A tiny negative tail can dominate far from the molecule. Keep the original solution.
    weights = ISA_Weights(id=1, coordinates_of_sites="0 0 0 ; 0 0 1", types_of_sites="H H",
                          functions_per_site="2 2", decay_factors="1 ; 2 | 1 ; 2", decay_orders="2 ; 2 | 2 ; 2",
                          normalizations="1 ; 1 | 1 ; 1", coefficients="1 -1.73e-18 ; 1 -1e-10")
    tracker = Mock()
    solution = evaluation_solution(weights, PartitionMethod.GISA, tracker)
    assert solution.basis_expansions[0].coefficients == [1, 0.0]
    tracker.add_warning.assert_called_once()
    assert weights.to_object().basis_expansions[0].coefficients == [1, -1.73e-18]

    # Signed expansions and larger negative values are outside this roundoff correction.
    original = evaluation_solution(weights, PartitionMethod.BSISA, tracker)
    assert original.basis_expansions[0].coefficients == [1, -1.73e-18]
    assert solution.basis_expansions[1].coefficients == [1, -1e-10]
    tracker.add_warning.assert_called_once()


def test_stockholder_alias_scope(tmp_path):
    # A restricted job alias must never resolve to the whole table in a reset.
    with pytest.raises(ValueError):
        get_object_for_tag("stockholder")
    selection = get_job_for_tag("stockholder")
    assert selection.model is ElectrostaticPartitioning
    assert selection.apply_filters({}) == {"family": ["stockholder"]}
    assert get_job_for_tag("part").apply_filters({}) == {}
    with pytest.raises(ValueError):
        selection.apply_filters({"family": ["DMA"]})
    with pytest.raises(ValueError):
        selection.apply_filters({"method": ["LISA", "GDMA"]})

    # Reject incompatible population requests before contacting a worker or server.
    config = tmp_path / "client.yml"
    config.write_text("{}")
    with pytest.raises(ValueError, match="GDMA"):
        populate([], "http://localhost", str(config), "stockholder", method="DMA")


@pytest.mark.parametrize("selection", [
    ["stockholder"], ["electrostatic_partitioning_only_stockholder"],
    ["part", "--filters", "part_type__stockholder"],
    ["electrostatic_partitioning", "--filters", "family__stockholder"],
])
def test_stockholder_selection(selection, monkeypatch, tmp_path):
    # Aliases and filters should request the same restricted automatic chain.
    config = tmp_path / "client.yml"
    config.write_text("{}")
    settings = {}
    monkeypatch.setattr(client, "main_internal", lambda *args, **kwargs: settings.update(kwargs))
    client.main(["--config", str(config), "-p", *selection])
    assert settings["filters"] == {"family": ["stockholder"]}
    assert settings["automatic"] and settings["property_chain"] == ["part", "kld"]


@pytest.mark.parametrize("method", ["MBIS", "GISA"])
def test_queued_kld_waits_for_weights(tmp_path, method):
    # Provide a checkpoint and distinct fit and evaluation producers.
    path = tmp_path / "jobs.db"
    app = app_setup(path, qcAPI_storage_info(storage_root_directory=str(tmp_path)))
    with TestClient(app) as api, Session(create_engine(f"sqlite:///{path}")) as db:
        fit = Code(code="fit", reported_version="1")
        dens = Code(code="density", reported_version="1")
        compound = Compound(inchikey="helium", elements=["He"], bonds=[])
        geom = Conformation(compound_id=compound.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
        wfn = Wave_Function(method="hf", basis="cc-pvdz", conformation_id=geom.id, code_tag=fit.tag, status=RecordStatus.succeeded)
        grid = grid_setup(radial_points=20, angular_scheme="fixed", angular_points=50)
        db.add_all([fit, dens, compound, geom, wfn, grid])
        db.flush()
        db.add(FCHK_File(id=wfn.id, file_name="he.fchk", size=1, size_unit="KB"))
        db.commit()

        # The older DMA row must stay pending when filtering for stockholder fits.
        common = dict(wave_function_id=wfn.id, code_tag=fit.tag)
        records = [dict(common, method="GDMA"), dict(common, method=method, grid_id=grid.grid_hash)]
        # A LISA solver would fail after claiming the GISA job.
        if method == "GISA":
            invalid = dict(records[-1], settings={"solver": "global-cvxopt_custom"})
            error = api.post("/populate/ElectrostaticPartitioning", json={"records": [invalid]})
            assert error.status_code == 422 and "quadprog" in error.text

        for _ in range(2):
            reply = api.post("/populate/ElectrostaticPartitioning",
                             json={"records": records, "kld_code_tag": dens.tag})
            assert reply.is_success, reply.text
        job = db.exec(select(KLD)).one()
        assert job.code_tag == dens.tag and job.grid_id == grid.grid_hash
        assert job.status == RecordStatus.waiting_for_parent
        claim = "/job_batch/claim/"
        selection = {"filters": {"family": ["stockholder"], "method": ["LISA", method]}}
        result = api.post(claim + "ElectrostaticPartitioning", json=selection)
        row, = result.json()
        assert row["record"]["id"] == job.partitioning_id
        assert db.exec(select(ElectrostaticPartitioning).filter_by(method="gdma")).one().status == RecordStatus.pending

        # Neither the single nor batch endpoint can claim the KLD until both prerequisites exist.
        event.listen(db, "after_flush", track_changes)
        event.listen(db, "before_commit", refresh_before_commit)
        parent = db.get(ElectrostaticPartitioning, job.partitioning_id)
        for status in (RecordStatus.running, RecordStatus.failed, RecordStatus.succeeded):
            parent.status = status
            db.commit()
            assert job.status == (RecordStatus.failed_parent if status == RecordStatus.failed else RecordStatus.waiting_for_parent)
            assert api.get("/get_next/KLD").status_code == 204
            assert api.post(claim + "KLD", json={}).json() == []
        db.add(ISA_Weights(id=parent.id, coordinates_of_sites="0 0 0", types_of_sites="He",
                           functions_per_site="1", decay_factors="1", decay_orders="2",
                           normalizations="1", coefficients="1"))
        db.commit()
        assert job.status == RecordStatus.pending
        assert api.get("/get_next/KLD").json()["record"]["id"] == job.id
        assert api.post(claim + "KLD", json={}).json() == []
