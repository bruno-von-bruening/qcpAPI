"""Molecular tensors belong to the distributed source, independently of ESP jobs."""
import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from orm_import.database_declaration import (
    Code, Compound, Conformation, Distributed_Multipoles, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF, ElectrostaticPartitioning,
    DNS_ESP_SRF, ISD_SRF, MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF, Molecular_Multipoles, Wave_Function, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus, Worker
from orm_import.result_provenance import ResultProvenance, register_server_version
from orm_import.pre_unified import PRE_UNIFIED
from orm_import.schema_cleanup import cleanup_database
from run_routines.surfaces import workflow
from server_external.client.registry import ChainRegistry
from server_internal.fill.fill import wrapper_gen_fill
from server_internal.get.get_ext import return_data
from server_internal.job_batch import reserve_jobs
from server_internal.populate.make_jobs_to_populate import expand_parent_inputs, job_already_present, surface_job_inputs
from server_internal.populate.populate import populate_main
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


def test_custom_sum_reused_across_ranks_and_meshes(db, monkeypatch, tmp_path):
    # A custom center belongs to the sites and is shared by every map on those sites.
    fit = db.exec(select(ElectrostaticPartitioning)).one()
    source = Distributed_Multipoles(id=fit.id, wave_function_id=fit.wave_function_id, **tensors(1.))
    db.add(source)
    db.commit()
    db.info["version_key"] = register_server_version(db, "0.1", "1.0")
    jobs = []
    for spacing in (0.1, 0.2):
        surface = ISD_SRF(wave_function_id=fit.wave_function_id, code_tag=fit.code_tag, spacing=spacing,
                          status=RecordStatus.succeeded)
        db.add(surface)
        db.flush()
        for mask in (1, 3):
            fields = dict(distributed_multipoles_id=source.id, surface_id=surface.id,
                          rank_mask=mask, code_tag=fit.code_tag, expansion_center=(0.5, 0., 1.))
            jobs.append(MOL_ESP_SRF(**surface_job_inputs(db, MOL_ESP_SRF, fields)))
    db.add_all(jobs)
    db.commit()
    claimed = reserve_jobs(db, jobs, "test")
    stored = db.exec(select(Molecular_Multipoles)).one()
    assert stored.ranks == [0, 1]
    assert stored.evaluated_through == Molecular_Multipoles.eval_kind.distributed
    assert {job.molecular_multipoles_id for job in jobs} == {stored.id}
    assert db.get(ResultProvenance, (stored.__tablename__, str(stored.id))).version_key == db.info["version_key"]

    # Wire round trip and worker input use the stored tensor without translating again.
    registry = ChainRegistry("test", tmp_path)
    for payload in claimed:
        job = return_data(**json.loads(json.dumps(payload)))
        assert "Distributed_Multipoles" not in job.sub_entries
        total = job.sub_entries["Molecular_Multipoles"]
        assert total.id == stored.id
        registry.register(total)
    moments, center = workflow.molecular_input(job.record, registry, tmp_path)
    assert center is None
    assert json.loads(moments.read_text()) == stored.as_site().model_dump(mode="json")

    # A statistics-only comparison can replay the same tensor in a fresh registry.
    trial = jobs[0]
    trial.status = RecordStatus.succeeded
    reference = DNS_ESP_SRF(surface_id=trial.surface_id, wave_function_id=fit.wave_function_id,
                            grid_id=db.exec(select(grid_setup)).one().grid_hash,
                            code_tag=fit.code_tag, status=RecordStatus.succeeded)
    db.add(reference)
    db.flush()
    comparison = MOL_vs_DNS_ESP_SRF(mol_map_id=trial.id, rho_map_id=reference.id,
                                    surface_id=trial.surface_id, code_tag=fit.code_tag)
    db.add(comparison)
    db.commit()
    replay, = reserve_jobs(db, [comparison], "test")
    assert replay["sub_entries"]["Molecular_Multipoles"]["id"] == stored.id
    assert db.exec(select(Molecular_Multipoles)).one().id == stored.id


def test_advance_scheduling_tracks_distributed_parent(db):
    from sqlalchemy import event
    from server_internal.dependencies import refresh_before_commit, track_changes

    fit = db.exec(select(ElectrostaticPartitioning)).one()
    grid = db.exec(select(grid_setup)).one()
    parent = ElectrostaticPartitioning(wave_function_id=fit.wave_function_id, method="lisa",
                                       code_tag=fit.code_tag, grid_id=grid.grid_hash)
    surface = ISD_SRF(wave_function_id=fit.wave_function_id, code_tag=fit.code_tag, status=RecordStatus.succeeded)
    db.add_all([parent, surface])
    db.flush()
    source = Distributed_Multipoles(partitioning_id=parent.id, wave_function_id=fit.wave_function_id,
                                    grid_id=grid.grid_hash, code_tag=fit.code_tag, max_rank=1)
    db.add(source)
    db.commit()
    event.listen(db, "after_flush", track_changes)
    event.listen(db, "before_commit", refresh_before_commit)

    # Schedule before the tensor exists. Failure and recovery must reach the map through the result.
    inputs = dict(surface_id=surface.id, distributed_multipoles_id=source.id, code_tag=fit.code_tag)
    trial = MOL_ESP_SRF(**surface_job_inputs(db, MOL_ESP_SRF, inputs))
    db.add(trial)
    db.commit()
    key = trial.molecular_multipoles_id
    assert trial.status == RecordStatus.waiting_for_parent
    assert trial.molecular_multipoles.multipoles == []
    source.status = RecordStatus.failed
    db.commit()
    assert trial.status == RecordStatus.failed_parent
    fill(db, source, **tensors(1.))
    assert trial.status == RecordStatus.pending
    assert trial.molecular_multipoles_id == key
    assert trial.molecular_multipoles.multipoles[0] == 1.


def test_automatic_esp_prefers_cartesian_and_keeps_explicit_sources(db):
    # A spherical fit can supply maps while its Cartesian integration is pending.
    fit = db.exec(select(ElectrostaticPartitioning)).one()
    grid = db.exec(select(grid_setup)).one()
    fields = dict(wave_function_id=fit.wave_function_id, code_tag=fit.code_tag)
    fit = ElectrostaticPartitioning(**fields, method="mbis", grid_id=grid.grid_hash)
    db.add(fit)
    db.flush()
    mesh = ISD_SRF(**fields)
    native = Distributed_Multipoles(id=10, partitioning_id=fit.id, **tensors(1.))
    integrated = Distributed_Multipoles(id=11, partitioning_id=fit.id, grid_id=grid.grid_hash, max_rank=1, **fields)
    db.add_all([mesh, native, integrated])
    db.flush()

    def selected(model, key, **selectors):
        opts = dict(surface_id="inherit_all", code_tag=fit.code_tag, **selectors)
        return [row[key] for row, _ in expand_parent_inputs(db, model, [opts], {})]

    source = "distributed_multipoles_id"
    assert selected(DMP_ESP_SRF, source) == [native.id]

    # Retain historical maps, but only compare the preferred representation by default.
    integrated.sqlmodel_update(dict(tensors(1.), representation="CARTESIAN", convention="lower_triangular",
                                    traceless=False, status=RecordStatus.succeeded))
    db.add(DNS_ESP_SRF(surface_id=mesh.id, grid_id=grid.grid_hash, **fields))
    for key in (None, integrated.id):
        db.add(DMP_ESP_SRF(surface_id=mesh.id, partitioning_id=fit.id, distributed_multipoles_id=key,
                           rank_mask=3, series=True, code_tag=fit.code_tag))
    db.flush()
    maps = {row.distributed_multipoles_id: row.id for row in db.exec(select(DMP_ESP_SRF))}
    assert selected(DMP_ESP_SRF, source) == [integrated.id]
    assert selected(DMP_vs_DNS_ESP_SRF, "dmp_map_id") == [maps[integrated.id]]
    assert selected(DMP_ESP_SRF, source, distributed_multipoles_id=[native.id]) == [native.id]
    assert selected(DMP_vs_DNS_ESP_SRF, "dmp_map_id", dmp_map_id=[maps[None]]) == [maps[None]]


def test_unified_source_selection(db):
    fit = db.exec(select(ElectrostaticPartitioning)).one()
    surface = ISD_SRF(wave_function_id=fit.wave_function_id, code_tag=fit.code_tag, status=RecordStatus.succeeded)
    db.add_all([surface, Distributed_Multipoles(id=10, partitioning_id=fit.id, **tensors(1.))])
    for kind in (Molecular_Multipoles.eval_kind.density, Molecular_Multipoles.eval_kind.energy):
        db.add(Molecular_Multipoles(wfn_id=fit.wave_function_id, side_result_from="test", evaluated_through=kind,
                                    expansion_center_type="origin", expansion_center=(0, 0, 0), ranks=[1],
                                    multipoles=[1., 2., 3.], convention="Cartesian", traceless=False))
    db.commit()
    fields = dict(surface_id=surface.id, code_tag=fit.code_tag, molecular_multipoles_id="inherit_all")

    def select_sources(**overrides):
        records = expand_parent_inputs(db, MOL_ESP_SRF, [{**fields, **overrides}], {})
        return [surface_job_inputs(db, MOL_ESP_SRF, row)["molecular_multipoles_id"] for row, _ in records]

    # One row per method even after selecting another origin for the distributed sum.
    ids = select_sources()
    assert len(set(ids)) == 2
    requested = dict(surface_id=surface.id, code_tag=fit.code_tag, distributed_multipoles_id=[10],
                     expansion_center=[1., 2., 3.])
    custom = [surface_job_inputs(db, MOL_ESP_SRF, row)["molecular_multipoles_id"]
              for row, _ in expand_parent_inputs(db, MOL_ESP_SRF, [requested], {})]
    assert custom[0] not in ids
    assert select_sources(molecular_multipoles_id=custom) == custom
    assert select_sources() == ids


@pytest.mark.parametrize("trial,comparison", [(DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF), (MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF)])
def test_automatic_series_population(db, trial, comparison):
    from sqlalchemy import event
    from server_internal.dependencies import refresh_before_commit, track_changes

    # Cross a single source with many meshes, including a failed one.
    fit = db.exec(select(ElectrostaticPartitioning)).one()
    grid = db.exec(select(grid_setup)).one()
    fill(db, fit, **tensors(1.))
    tag = fit.code_tag
    producer = Code(code="test", reported_version="2")
    db.add(producer)
    db.add(Molecular_Multipoles(wfn_id=fit.wave_function_id, side_result_from="test", evaluated_through="density",
                               expansion_center_type="origin", expansion_center=(0, 0, 0), ranks=[1],
                               multipoles=[1., 2., 3.], convention="Cartesian", traceless=False))
    for key in range(1, 41):
        inputs = dict(wave_function_id=fit.wave_function_id, code_tag=tag)
        status = RecordStatus.failed if key == 1 else RecordStatus.succeeded
        db.add(ISD_SRF(id=key, spacing=key / 100, status=status, **inputs))
        db.add(DNS_ESP_SRF(surface_id=key, grid_id=grid.grid_hash, status=status, **inputs))
    db.commit()
    other = producer.tag
    event.listen(db, "after_flush", track_changes)
    event.listen(db, "before_commit", refresh_before_commit)

    statements = []
    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def observe(conn, cursor, statement, params, context, many):
        statements.append(statement.split()[0])

    for model in (trial, comparison):
        # A first population and a repeat should both avoid per-mesh SQL.
        statements.clear()
        created = populate_main(model, db, json={"code_tag": tag})["ids"]["succeeded"]
        assert len(created) == 40
        assert statements.count("INSERT") == 1 and statements.count("SELECT") < 20
        statements.clear()
        repeated = populate_main(model, db, json={"code_tag": tag})
        assert repeated["ids"]["omitted"] == created
        assert set(statements) == {"BEGIN", "SELECT"} and statements.count("SELECT") < 20

        # A failed mesh blocks both generations. A successful mesh still needs its trial.
        rows = {row.surface_id: row for row in db.exec(select(model))}
        assert rows[1].status == RecordStatus.failed_parent
        expected = RecordStatus.pending if model is trial else RecordStatus.waiting_for_parent
        assert rows[2].status == expected

    # Reuse a different producer without repairing its results. Force creates just the
    # selected variant. An exact match wins even when an older producer exists.
    rows[2].status = RecordStatus.succeeded
    db.commit()
    options = dict(ids=[2], json={"code_tag": other})
    reused = populate_main(comparison, db, **options)
    assert reused["ids"]["omitted"] == [rows[2].id] and "--force" in reused["message"]
    assert rows[2].status == RecordStatus.succeeded
    variant, = populate_main(comparison, db, force=True, **options)["ids"]["succeeded"]
    assert populate_main(comparison, db, **options)["ids"]["omitted"] == [variant]
    populate_main(comparison, db, ids=[2], json={"code_tag": tag})
    assert rows[2].status == RecordStatus.waiting_for_parent


def test_single_cutoff_migration(db, tmp_path):
    from orm_import.pre_series import PRE_SERIES

    # Use distinct IDs for the four jobs so a comparison cannot accidentally use its own ID as a trial.
    fit = db.exec(select(ElectrostaticPartitioning)).one()
    tag, wfn, part = fit.code_tag, fit.wave_function_id, fit.id
    mesh = ISD_SRF(wave_function_id=wfn, code_tag=tag, status=RecordStatus.succeeded)
    source = Molecular_Multipoles(wfn_id=wfn, side_result_from="test", evaluated_through="density",
                                 expansion_center_type="origin", expansion_center=(0, 0, 0), ranks=[1],
                                 multipoles=[1., 2., 3.], convention="Cartesian", traceless=False)
    db.add_all([mesh, source])
    db.flush()
    reference = DNS_ESP_SRF(wave_function_id=wfn, surface_id=mesh.id, code_tag=tag,
                            grid_id=db.exec(select(grid_setup)).one().grid_hash)
    db.add(reference)
    db.commit()
    ref, surface, mol = reference.id, mesh.id, source.id
    db.close()
    path = tmp_path / "sums.db"

    with closing(sqlite3.connect(path)) as conn, conn:
        for name, sql in PRE_SERIES.items():
            conn.execute(f"DROP TABLE {name}")
            conn.execute(sql)
        conn.execute("INSERT INTO dmp_esp_srf VALUES (1,1,'none',11,?,?,31,NULL,?)", (tag, surface, part))
        conn.execute("INSERT INTO mol_esp_srf VALUES (1,1,'none',12,?,?,7,?,'[0,0,0]')", (tag, surface, mol))
        for kind, trial, key in [("dmp", 11, 21), ("mol", 12, 22)]:
            conn.execute(f"INSERT INTO {kind}_vs_dns_esp_srf VALUES (1,1,'none',?,?,?,?,?)",
                         (key, tag, trial, ref, surface))
            for name, parent in [(kind, trial), (kind + "_vs_dns", key)]:
                conn.execute(f"INSERT INTO {name}_esp_srf_stats (id,mean,min,max,mind,maxd,abs,rms,absd,rmsd) "
                             "VALUES (?,1,1,1,0,0,1,1,0,0)", (parent,))

    # Preview is read-only. Preserve the existing stats and map relationships on migration.
    before = path.read_bytes()
    assert cleanup_database(path)
    assert path.read_bytes() == before
    cleanup_database(path, apply=True, force=True)
    assert cleanup_database(path) == []
    with closing(sqlite3.connect(path)) as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        for name, key, mask in [("dmp", 11, 31), ("mol", 12, 7), ("dmp_vs_dns", 21, 31), ("mol_vs_dns", 22, 7)]:
            assert conn.execute(f"SELECT id,evaluation_id,rank_mask,rms FROM {name}_esp_srf_stats").fetchall() == [
                (key, key, mask, 1.)]
        assert conn.execute("SELECT series FROM dmp_esp_srf").fetchone() == (0,)
        assert conn.execute("SELECT series FROM mol_esp_srf").fetchone() == (0,)


def test_unify_populated_molecular_tables(db, tmp_path):
    fit = db.exec(select(ElectrostaticPartitioning)).one()
    surface = ISD_SRF(wave_function_id=fit.wave_function_id, code_tag=fit.code_tag, status=RecordStatus.succeeded)
    db.add_all([surface, Distributed_Multipoles(id=10, partitioning_id=fit.id, **tensors(1.))])
    db.commit()
    inputs = surface.id, fit.wave_function_id, fit.code_tag
    db.close()
    path = tmp_path / "sums.db"

    # Preserve a Psi4 source and two rank selections of a translated source at a custom center.
    with closing(sqlite3.connect(path)) as conn, conn:
        for table in ("mol_esp_srf", "molecular_multipoles"):
            conn.execute(f"DROP TABLE {table}")
            conn.execute(PRE_UNIFIED[table])
        mesh, wfn, code = inputs
        conn.execute("""INSERT INTO molecular_multipoles VALUES
            ('Cartesian',0,'BOHR','Cartesian','[1]','[1,2,3]',8,NULL,NULL,'origin','[0,0,0]',
             'density','Wave_Function%test',20,?)""", (wfn,))
        for key, psi4, sites, mask in [(30, 20, None, 1), (31, None, 10, 1), (32, None, 10, 3)]:
            conn.execute("INSERT INTO mol_esp_srf VALUES (1,1,'none',?,?,?,?,?,?,'[1,2,3]')",
                         (key, code, mesh, mask, psi4, sites))

    before = path.read_bytes()
    with pytest.raises(ValueError, match="force"):
        cleanup_database(path, apply=True)
    assert before == path.read_bytes()
    cleanup_database(path, apply=True, force=True)
    assert cleanup_database(path) == []
    assert db.get(Molecular_Multipoles, 20).multipoles == [1, 2, 3]
    assert db.get(MOL_ESP_SRF, 30).molecular_multipoles_id == 20
    trial = db.get(MOL_ESP_SRF, 31)
    assert trial.molecular_multipoles_id == db.get(MOL_ESP_SRF, 32).molecular_multipoles_id
    assert trial.molecular_multipoles.distributed_multipoles_id == 10
    assert tuple(trial.molecular_multipoles.expansion_center) == (1., 2., 3.)
    assert len(db.get(Distributed_Multipoles, 10).molecular_multipoles) == 2
    assert job_already_present(db, MOL_ESP_SRF, trial, trial.job_key(), False)[0] is trial
