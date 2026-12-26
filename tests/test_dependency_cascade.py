"""Automatic dependency transitions against the real surface and map foreign keys."""
import pytest
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from orm_import.database_declaration import (
    Code, Compound, Conformation, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF, DNS_ESP_SRF,
    ElectrostaticPartitioning, ISD_SRF, Wave_Function,
)
from orm_import.qcAPI_database import RecordStatus
from server_internal.dependencies import refresh_before_commit, refresh_dependencies, track_changes


@pytest.fixture
def maps():
    # Build two branches that converge on a comparison with composite foreign keys.
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        event.listen(db, "after_flush", track_changes)
        event.listen(db, "before_commit", refresh_before_commit)
        code = Code(code="fixture", reported_version="1")
        compound = Compound(inchikey="helium", elements=["He"], bonds=[])
        geom = Conformation(compound_id=compound.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
        wfn = Wave_Function(method="hf", basis="cc-pvdz", conformation_id=geom.id, code_tag=code.tag)
        fit = ElectrostaticPartitioning(id=1, method="MBIS", wave_function_id=wfn.id, code_tag=code.tag)
        surface = ISD_SRF(id=1, wave_function_id=wfn.id, code_tag=code.tag)
        trial = DMP_ESP_SRF(id=1, surface_id=1, partitioning_id=1, rank_mask=1, code_tag=code.tag)
        density = DNS_ESP_SRF(id=2, surface_id=1, wave_function_id=wfn.id, eval_type="dens-mat", code_tag=code.tag)
        comparison = DMP_vs_DNS_ESP_SRF(surface_id=1, dmp_map_id=1, rho_map_id=2, code_tag=code.tag)
        db.add_all([code, compound, geom, wfn, fit, surface, trial, density, comparison])
        db.commit()
        yield db, wfn, fit, surface, trial, density, comparison
    engine.dispose()


def test_missing_parent_and_repair(maps):
    db, wfn, fit, surface, trial, density, comparison = maps
    descendants = (fit, surface, trial, density, comparison)

    # Simulate an incomplete import in the test database with SQLite FK enforcement off.
    db.refresh(wfn)
    values = wfn.model_dump()
    db.expunge(wfn)
    db.connection().execute(Wave_Function.__table__.delete())
    db.commit()

    # Startup reconciliation blocks the entire branch and is safe to repeat.
    assert refresh_dependencies(db.connection()) == len(descendants)
    assert refresh_dependencies(db.connection()) == 0
    db.commit()
    assert all(row.status == RecordStatus.failed_parent for row in descendants)

    # Restoring the parent resumes normal automatic transitions.
    restored = Wave_Function(**values)
    db.add(restored)
    db.commit()
    assert all(row.status == RecordStatus.waiting_for_parent for row in descendants)
    restored.status = RecordStatus.succeeded
    db.commit()
    assert fit.status == surface.status == RecordStatus.pending
    assert comparison.status == RecordStatus.waiting_for_parent


def test_branching_cascade(maps):
    db, wfn, fit, surface, trial, density, comparison = maps
    descendants = (fit, surface, trial, density, comparison)
    assert all(row.status == RecordStatus.waiting_for_parent for row in descendants)

    # A failed ancestor blocks every unfinished generation. A retry removes that block.
    wfn.status = RecordStatus.failed
    db.commit()
    assert all(row.status == RecordStatus.failed_parent for row in descendants)
    wfn.status = RecordStatus.running
    db.commit()
    assert all(row.status == RecordStatus.waiting_for_parent for row in descendants)
    wfn.status = RecordStatus.filled_by_another
    db.commit()
    assert fit.status == surface.status == RecordStatus.pending
    assert trial.status == density.status == comparison.status == RecordStatus.waiting_for_parent

    # Recovering one parent cannot mask failure or incomplete work in a sibling branch.
    surface.status = fit.status = RecordStatus.failed
    db.commit()
    fit.status = RecordStatus.succeeded
    db.commit()
    assert trial.status == comparison.status == RecordStatus.failed_parent
    surface.status = RecordStatus.succeeded
    db.commit()
    assert trial.status == density.status == RecordStatus.pending
    assert comparison.status == RecordStatus.waiting_for_parent
    trial.status = RecordStatus.succeeded
    db.commit()
    assert comparison.status == RecordStatus.waiting_for_parent
    density.status = RecordStatus.succeeded
    db.commit()
    assert comparison.status == RecordStatus.pending


@pytest.mark.parametrize("held", [RecordStatus.failed, RecordStatus.running, RecordStatus.succeeded,
                                  RecordStatus.filled_by_another, RecordStatus.no_run_intended,
                                  RecordStatus.ressources_unsufficient])
def test_parent_changes_preserve_owned_status(maps, held):
    # A parent's retry must never overwrite a child's independent outcome or claim.
    db, wfn, fit, *_ = maps
    fit.status = held
    db.commit()
    for status in (RecordStatus.failed, RecordStatus.pending, RecordStatus.succeeded):
        wfn.status = status
        db.commit()
        assert fit.status == held
