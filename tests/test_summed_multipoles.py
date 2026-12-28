"""Molecular tensors belong to the distributed source, independently of ESP jobs."""
import json
import numpy as np
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from orm_import.database_declaration import (
    Code, Compound, Conformation, Distributed_Multipoles, ElectrostaticPartitioning,
    Molecular_Multipoles, Wave_Function, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus, Worker
from orm_import.result_provenance import ResultProvenance, register_server_version
from server_internal.fill.fill import wrapper_gen_fill
from util.trackers import track_http_request


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'sums.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        code = Code(code="test", reported_version="1")
        compound = Compound(inchikey="HF", elements=["H", "F"], bonds=[])
        conf = Conformation(compound_id=compound.inchikey, elements=["H", "F"], coordinates=[[0, 0, 1], [0, 0, 3]])
        wave = Wave_Function(conformation_id=conf.id, method="hf", basis="test", code_tag=code.tag)
        grid = grid_setup.from_horton_grid()
        fit = ElectrostaticPartitioning(wave_function_id=wave.id, method="gdma", code_tag=code.tag)
        session.add_all([code, compound, conf, wave, grid, fit])
        session.commit()
        yield session
    engine.dispose()


def fill(db, job, **fields):
    version = register_server_version(db, "0.1", "1.0")
    worker = Worker(hostname="test")
    job.status = RecordStatus.running
    db.add_all([job, worker])
    db.commit()
    db.refresh(job)
    entry = dict(job.model_dump(), status=RecordStatus.succeeded)
    children = {}
    if isinstance(job, ElectrostaticPartitioning):
        summary = dict(id=job.id, total_time=1., messages="", errors="", warnings="", machine="test")
        children = {"Distributed_Multipoles": fields, "ElectrostaticPartitioning_Run_Summary": summary}
    else:
        entry.update(fields)
    wrapper_gen_fill(entry, db, str(worker.id), type(job).__name__, track_http_request(), version, children)


def tensors(q):
    return dict(site_types=["H", "F"], site_coordinates=[[0., 0., 0.], [0., 0., 2.]],
                representation="SPHERICAL", convention="Stone", traceless=True, ranks=[0, 1],
                multipoles=json.dumps([[q, 0., 0., 0.], [0., 0., 0., 0.]]))


@pytest.mark.parametrize("native", [True, False])
def test_sums_follow_successful_fills_and_replacements(db, native):
    fit = db.exec(select(ElectrostaticPartitioning)).one()
    grid = db.exec(select(grid_setup)).one()
    if not native:
        fit = ElectrostaticPartitioning(wave_function_id=fit.wave_function_id, method="lisa",
                                        code_tag=fit.code_tag, grid_id=grid.grid_hash)
        db.add(fit)
        db.flush()
    job = fit if native else Distributed_Multipoles(
        partitioning_id=fit.id, wave_function_id=fit.wave_function_id, grid_id=grid.grid_hash,
        code_tag=fit.code_tag, max_rank=1)
    fill(db, job, **tensors(1.))
    default = db.exec(select(Molecular_Multipoles)).one()
    source = default.distributed_multipoles
    conf = fit.wave_function.conformation
    expected = np.average(conf.coordinates_from_string(conf.coordinates), weights=[1, 9], axis=0)
    np.testing.assert_allclose(default.expansion_center, expected)

    # Replacing a successful result updates every stored center while preserving IDs.
    custom = Molecular_Multipoles.from_distributed(source, (0.25, 0.5, 1.))
    db.add(custom)
    db.commit()
    keys = [default.id, custom.id]
    fill(db, job, **tensors(2.))
    rows = db.exec(select(Molecular_Multipoles).order_by(Molecular_Multipoles.id)).all()
    assert [row.id for row in rows] == keys
    assert [row.multipoles[0] for row in rows] == [2., 2.]
