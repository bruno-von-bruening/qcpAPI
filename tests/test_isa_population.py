"""Plain ISA, deferred integration and the independent producer and settings switches."""
import json

import pytest
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine, select

from orm_import.database_declaration import (
    Code, Compound, Conformation, Distributed_Multipoles, ElectrostaticPartitioning,
    FCHK_File, ISA_Weights, Wave_Function, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus
from server_internal.populate.populate import populate_main


@pytest.fixture
def database():
    # Keep one eligible checkpoint and two versions of the partitioning producer.
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        codes = [Code(code="fit", reported_version=str(i)) for i in (1, 2)]
        atom = Compound(inchikey="helium", elements=["He"], bonds=[])
        geom = Conformation(compound_id=atom.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
        wave = Wave_Function(method="hf", basis="cc-pvdz", conformation_id=geom.id,
                             code_tag=codes[0].tag, status=RecordStatus.succeeded)
        grid = grid_setup(radial_points=3, angular_scheme="fixed", angular_points=50)
        db.add_all([*codes, atom, geom, wave, grid, FCHK_File(id=wave.id, file_name="he.fchk", size=1, size_unit="KB")])
        db.commit()
        yield db, dict(method="ISA", wave_function_id="inherit_all", grid_id=grid.grid_hash,
                       code_tag=codes[0].tag), codes[1].tag
    engine.dispose()


def test_extra_settings_and_code(database):
    db, common, newer = database

    def queue(row, **flags):
        return populate_main(ElectrostaticPartitioning, db, json={"records": [row]}, **flags)

    # A default request can reuse a weights-only fit unless rank is explicitly distinguished.
    no_moments = dict(common, extra_settings={"lmax": None})
    first, = queue(no_moments)["ids"]["succeeded"]
    reused = queue(common)
    assert reused["ids"]["omitted"] == [first]
    assert "extra_settings" in str(reused["message"]) and "--force" in str(reused["message"])
    assert queue(common, force_code=True)["ids"]["omitted"] == [first]
    second, = queue(common, force_settings=True)["ids"]["succeeded"]
    explicit = dict(common, settings={"lmax": 5})
    assert queue(explicit, force=True)["ids"]["omitted"] == [second]
    assert queue(no_moments, force=True)["ids"]["omitted"] == [first]

    # Code and settings can be varied independently or together.
    updated = dict(common, code_tag=newer)
    assert queue(updated, force_settings=True)["ids"]["omitted"] == [second]
    third, = queue(updated, force_code=True)["ids"]["succeeded"]
    changed = dict(updated, settings={"lmax": 4})
    assert queue(changed, force_code=True)["ids"]["omitted"] == [third]
    fourth, = queue(changed, force=True)["ids"]["succeeded"]
    assert queue(changed, force=True)["ids"]["omitted"] == [fourth]
    rows = db.exec(select(ElectrostaticPartitioning)).all()
    assert len(rows) == 4 and len({row.method_settings_hash for row in rows}) == 1
    assert len({row.extra_settings_hash for row in rows}) == 3

    # Plain ISA has no basis or solver and only supports ranks four and five or null.
    for bad in ({"basis": "gbasis0"}, {"solver": "sc"}, {"lmax": 0}):
        with pytest.raises(HTTPException, match="422"):
            queue(dict(common, settings=bad))


def test_basis_is_essential(database):
    db, common, _ = database
    fits = [dict(common, method="lisa", method_settings={"basis": basis}, extra_settings={"solver": solver})
            for basis in ("gbasis0", "set2-11-ravqz") for solver in ("sc", "cvxopt")]
    for flags, count in [({}, 2), ({"force_settings": True}, 2), ({"force": True}, 0)]:
        result = populate_main(ElectrostaticPartitioning, db, json={"records": fits}, **flags)
        assert len(result["ids"]["succeeded"]) == count


def test_radial_weights_then_manual_dmp(database, tmp_path):
    from run_routines.part.run_partitioning import recover_horton_results

    # A weights-only result need not have either moment file.
    db, common, _ = database
    row = dict(common, settings={"lmax": None})
    key, = populate_main(ElectrostaticPartitioning, db, json={"records": [row]})["ids"]["succeeded"]
    solution = tmp_path / "solution.yml"
    mesh = dict(radial_points=[0.1, 0.4, 1.0], radial_weights=[0.1, 0.2, 0.3], density=[1.0, 0.5, 1e-80])
    solution.write_text(json.dumps(dict(representation="radial_grid", atom_types=["He"],
                                        centers=[[0., 0., 0.]], basis_expansions=[mesh])))
    history = tmp_path / "history.yml"
    history.write_text("[0.1]")
    radial = dict(scheme="exponential", points=3, rmin=0.1, rmax=1.)
    manifest = dict(settings={"grid": {"radial": radial}}, files=dict(solution=str(solution), kld_history=str(history)))
    moments, weights, filename, _ = recover_horton_results(key, manifest, weights_only=True)
    assert moments is filename is None
    with pytest.raises(KeyError, match="moments"):
        recover_horton_results(key, manifest)
    db.get(ElectrostaticPartitioning, key).status = RecordStatus.succeeded
    db.add(weights)
    db.commit()

    # Reload exactly, including the tail, and request a new rank-five integration.
    stored = db.connection().exec_driver_sql("SELECT typeof(radial_densities), length(radial_densities) FROM isa_weights")
    assert stored.one() == ("blob", 3 * 8)
    db.expire_all()
    samples = db.get(ISA_Weights, key).to_object()
    assert samples.radial == radial
    assert samples.densities == [mesh["density"]]
    assert not db.exec(select(Distributed_Multipoles)).all()
    inputs = dict(partitioning_id=key, code_tag=common["code_tag"])
    job, = populate_main(Distributed_Multipoles, db, json={"records": [inputs]})["ids"]["succeeded"]
    result = db.get(Distributed_Multipoles, job)
    assert result.max_rank == 5 and result.grid_id == common["grid_id"]
