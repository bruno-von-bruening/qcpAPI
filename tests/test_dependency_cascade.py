"""Automatic dependency transitions against the real surface and map foreign keys."""
import pytest
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select

from orm_import.database_declaration import (
    Code, Compound, Conformation, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF, DNS_ESP_SRF,
    Distributed_Multipoles, ElectrostaticPartitioning, FCHK_File, ISA_Weights, ISD_SRF, KLD, Wave_Function, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus
from server_internal.dependencies import refresh_before_commit, refresh_dependencies, track_changes
from server_internal.get.get_ext import queued_jobs
from server_internal.populate.populate import populate_main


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


def test_populate_blocked_maps_and_comparisons(maps):
    db, wfn, fit, surface, trial, *_ = maps
    wfn.status = fit.status = RecordStatus.succeeded
    surface.status = RecordStatus.failed
    grid = grid_setup()
    other = ISD_SRF(wave_function_id=wfn.id, code_tag=wfn.code_tag, iso_density=0.002)
    db.add_all([grid, grid_setup(radial_points=79), other])
    db.commit()

    # Cross all surfaces with one grid, including a failed mesh and an unfinished one.
    inputs = dict(surface_id="inherit_all", wave_function_id="inherit_all", grid_id=grid.grid_hash, code_tag=wfn.code_tag)
    result = populate_main(DNS_ESP_SRF, db, json={"records": [inputs]})
    ids = result["ids"]["succeeded"]
    assert len(ids) == 2
    query = select(DNS_ESP_SRF).where(DNS_ESP_SRF.id.in_(ids))
    rows = {row.surface_id: row for row in db.exec(query)}
    blocked = rows[surface.id]
    assert blocked.status == RecordStatus.failed_parent
    assert rows[other.id].status == RecordStatus.waiting_for_parent
    assert not queued_jobs(db, query, DNS_ESP_SRF, 2)

    # Only the failed mesh has a matching trial map. Repeating population reuses both jobs.
    pairs = dict(dmp_map_id="inherit_all", rho_map_id=ids, surface_id="inherit_all", code_tag=wfn.code_tag)
    result = populate_main(DMP_vs_DNS_ESP_SRF, db, json={"records": [pairs]})
    key, = result["ids"]["succeeded"]
    comparison = db.get(DMP_vs_DNS_ESP_SRF, key)
    assert comparison.rho_map_id == blocked.id
    assert comparison.status == RecordStatus.failed_parent
    repeated = populate_main(DNS_ESP_SRF, db, json={"records": [inputs]})
    assert set(repeated["ids"]["omitted"]) == set(ids)

    # Resetting the mesh unblocks each generation only when its own parents finish.
    surface.status = RecordStatus.pending
    db.commit()
    assert blocked.status == comparison.status == RecordStatus.waiting_for_parent
    surface.status = RecordStatus.succeeded
    db.commit()
    assert [row.id for row in queued_jobs(db, query, DNS_ESP_SRF, 2)] == [blocked.id]
    assert comparison.status == RecordStatus.waiting_for_parent
    trial.status = blocked.status = RecordStatus.succeeded
    db.commit()
    assert comparison.status == RecordStatus.pending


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


@pytest.mark.parametrize("initial", [RecordStatus.pending, RecordStatus.worker_lost])
def test_claim_skips_rechecking_waiting_children(maps, initial):
    db, wfn, fit, surface, *_ = maps
    wfn.status = initial
    db.commit()
    assert wfn.status == initial

    # Record real dependency UPDATEs, including those that would match no rows.
    updates = []
    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def observe(conn, cursor, statement, params, context, many):
        if statement.startswith("UPDATE") and "RETURNING" in statement:
            updates.append(statement)

    wfn.status = RecordStatus.running
    db.commit()
    assert not updates
    assert fit.status == surface.status == RecordStatus.waiting_for_parent

    # Failure changes readiness and still reaches both children immediately.
    wfn.status = RecordStatus.failed
    db.commit()
    assert updates
    assert fit.status == surface.status == RecordStatus.failed_parent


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


@pytest.mark.parametrize("parent_status, expected", [
    (RecordStatus.failed, RecordStatus.failed_parent),
    (RecordStatus.running, RecordStatus.waiting_for_parent),
    (RecordStatus.succeeded, RecordStatus.waiting_for_parent),
])
def test_stockholder_population_before_weights(maps, parent_status, expected):
    db, wfn, fit, *_ = maps
    wfn.status = RecordStatus.succeeded
    fit.status = parent_status
    grid = grid_setup()
    db.add_all([grid, FCHK_File(id=wfn.id, file_name="he.fchk", size=1, size_unit="KB"),
                ElectrostaticPartitioning(method="GDMA", wave_function_id=wfn.id, code_tag=wfn.code_tag)])
    db.commit()

    # Neither a missing solution nor a failed calculation should erase an eligible job.
    inputs = dict(partitioning_id="inherit_all", grid_id=grid.grid_hash, code_tag=wfn.code_tag)
    children = []
    for model in (KLD, Distributed_Multipoles):
        key, = populate_main(model, db, json={"records": [inputs]})["ids"]["succeeded"]
        child = db.get(model, key)
        assert child.partitioning_id == fit.id and child.status == expected
        assert not queued_jobs(db, select(model), model, 1)
        children.append(child)
        assert populate_main(model, db, json={"records": [inputs]})["ids"]["omitted"] == [key]

    # Restarting the fit and publishing its weights releases both paths in lockstep.
    fit.status = RecordStatus.pending
    db.commit()
    assert all(row.status == RecordStatus.waiting_for_parent for row in children)
    fit.status = RecordStatus.succeeded
    db.add(ISA_Weights(id=fit.id, coordinates_of_sites="0 0 0", types_of_sites="He",
                       functions_per_site="1", decay_factors="1", decay_orders="2",
                       normalizations="1", coefficients="1"))
    db.commit()
    assert all(row.status == RecordStatus.pending for row in children)


def test_inherit_failed_wave_function(maps):
    db, wfn, *_ = maps
    wfn.status = RecordStatus.failed
    db.commit()

    # Schedule an entire branch before the checkpoint or weights exist.
    inputs = dict(wave_function_id="inherit_all", code_tag=wfn.code_tag, method="lisa")
    reply = populate_main(ElectrostaticPartitioning, db, json={"records": [inputs], "kld_code_tag": wfn.code_tag})
    key, = reply["ids"]["succeeded"]
    parent = db.get(ElectrostaticPartitioning, key)
    child = db.exec(select(KLD).where(KLD.partitioning_id == key)).one()
    assert parent.status == child.status == RecordStatus.failed_parent
    wfn.status = RecordStatus.running
    db.commit()
    assert parent.status == child.status == RecordStatus.waiting_for_parent
