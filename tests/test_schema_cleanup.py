from orm_import.qcAPI_database import RecordStatus
import sqlite3
import json
from contextlib import closing
from pathlib import Path

import pytest
import yaml

import qcpAPI
import qcp_orm
from qcpAPI.cli import main


def test_migrate_scaled_triangular():
    from orm_import.schema_cleanup import migrate_convention

    # Retain trace and component order while removing rank-specific scaling.
    row = dict(normalization="Stone", ordering="lower_triangular", ranks="[1,2]",
               multipoles="[[2,3,5,6,9,13.5,15,22.5,37.5]]")
    migrate_convention(row)
    assert row["convention"] == "lower_triangular"
    assert json.loads(row["multipoles"]) == [[2,3,5,4,6,9,10,15,25]]
    assert "ordering" not in row and "normalization" not in row


def test_migrate_moment_order_and_links():
    from orm_import.schema_cleanup import prepare_moments

    # A previous DMP result had a signed key, JSON site labels and diagonal-first quadrupoles.
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TEMP TABLE saved_distributed_multipoles(id, representation, ranks, site_types, multipoles);
            INSERT INTO saved_distributed_multipoles VALUES
                (7,'SPHERICAL','[0]','["H"]','[[0]]'),
                (-2,'CARTESIAN','[1,2]','["O","H"]','[[1,2,3,4,5,6,7,8,9],[9,8,7,6,5,4,3,2,1]]');
            CREATE TABLE mol_esp_srf(distributed_multipoles_id);
            CREATE TABLE dmp_esp_srf(distributed_multipoles_id);
            CREATE TABLE qcpapi_result_provenance(table_name, row_id);
            INSERT INTO mol_esp_srf VALUES(-2);
            INSERT INTO dmp_esp_srf VALUES(-2);
            INSERT INTO qcpapi_result_provenance VALUES('distributed_multipoles','-2');
        """)
        prepare_moments(db)
        row = db.execute("SELECT site_types,multipoles FROM saved_distributed_multipoles WHERE id=8").fetchone()
        assert row[0] == "O H"
        assert json.loads(row[1]) == [[1,2,3,4,7,5,8,9,6], [9,8,7,6,3,5,2,1,4]]
        for table in ("mol_esp_srf", "dmp_esp_srf"):
            assert db.execute(f"SELECT distributed_multipoles_id FROM {table}").fetchone() == (8,)
        assert db.execute("SELECT row_id FROM qcpapi_result_provenance").fetchone() == ("8",)


@pytest.fixture
def old_database(tmp_path):
    # Model an older database with no partitioning results and an unrelated stored row.
    database = tmp_path / "old run.db"
    database.touch()
    main(["schema_cleanup", str(database), "--apply"])
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP TABLE isa_weights")
        connection.execute("DROP TABLE electrostatic_partitioning")
        fixture = Path(__file__).with_name("supplementary_files") / "legacy_partitioning.sql"
        connection.executescript(fixture.read_text())
        connection.execute("INSERT INTO worker VALUES ('test-id', 'test-host', 0)")
        connection.execute("UPDATE meta SET qcpAPI_version='old-api', qcp_orm_version='old-orm', other_info='{\"old\":1}'")
    return database


def test_schema_cleanup_previews_and_updates_empty_tables(old_database, capsys):
    # Preview must leave the SQLite file byte-for-byte intact.
    before = old_database.read_bytes()
    capsys.readouterr()
    main(["update_scheme", "--file", str(old_database)])
    preview = capsys.readouterr().out
    assert "Create electrostatic_partitioning" in preview
    assert "Recreate isa_weights" in preview
    assert "Remove partitioning" in preview
    assert preview.rstrip().endswith("with --apply.")
    assert "--force" not in preview
    assert old_database.read_bytes() == before

    # Apply once, then verify relationships, results and metadata.
    main(["scheme_update", "--file", str(old_database), "--apply"])
    with closing(sqlite3.connect(old_database)) as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_schema")}
        assert "partitioning" not in names
        assert "electrostatic_partitioning" in names
        assert "partitioning_sorted_settings" in names
        assert {row[2] for row in connection.execute("PRAGMA foreign_key_list(isa_weights)")} == {
            "electrostatic_partitioning"
        }
        assert connection.execute("SELECT hostname FROM worker").fetchall() == [("test-host",)]
        assert connection.execute("SELECT qcpAPI_version, qcp_orm_version, other_info FROM meta").fetchone() == (
            qcpAPI.__version__, qcp_orm.__version__, '{"old":1}',
        )

    # A second apply has no work and preserves the current metadata.
    after = old_database.read_bytes()
    main(["schema_cleanup", str(old_database), "--apply"])
    assert old_database.read_bytes() == after


def test_legacy_esp_mean_is_renamed_in_place(tmp_path):
    from orm_import.schema_cleanup import cleanup_database

    # Preview the rename without touching the database and apply it exactly once.
    database = tmp_path / "statistics.db"
    database.touch()
    cleanup_database(database, apply=True)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("ALTER TABLE dns_esp_srf_stats RENAME COLUMN mean TO avr")
    before = database.read_bytes()
    assert cleanup_database(database) == ["Rename dns_esp_srf_stats.avr to mean"]
    assert database.read_bytes() == before
    assert cleanup_database(database, apply=True) == ["Rename dns_esp_srf_stats.avr to mean"]
    assert cleanup_database(database) == []


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("INSERT INTO partitioning VALUES (0, 0, '', 1, 'test', NULL, 'test', 'MBIS', 'stockholder', '{}')",
         "partitioning contains rows"),
        ("INSERT INTO isa_weights VALUES ('[]', '[]', '[]', '[]', '[]', '[]', '[]', NULL, 1, 'stockholder')",
         "isa_weights contains rows"),
        ("CREATE TABLE external (id INTEGER REFERENCES partitioning(id))", "external still references"),
        ("CREATE VIEW broken AS SELECT missing_column FROM worker", "no such column"),
    ],
)
def test_schema_cleanup_leaves_database_unchanged_on_failure(old_database, capsys, statement, message):
    # Both inspection and verification failures keep the pre-cleanup database intact.
    with closing(sqlite3.connect(old_database)) as connection, connection:
        connection.execute(statement)
    before = old_database.read_bytes()
    with pytest.raises(SystemExit) as failure:
        main(["schema_cleanup", str(old_database), "--apply"])
    assert failure.value.code == 1
    assert message in capsys.readouterr().err
    assert old_database.read_bytes() == before


def test_force_migrates_known_grid_only(tmp_path, capsys):
    from orm_import.pre_dmp import PRE_DMP
    from orm_import.schema_cleanup import cleanup_database

    # Start with a populated legacy grid and verify both flags are necessary.
    path = tmp_path / "grid.db"
    path.touch()
    cleanup_database(path, apply=True)
    args = ["schema_update", "--file", str(path)]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE grid_setup")
        db.execute(PRE_DMP["grid_setup"])
        db.execute("""INSERT INTO grid_setup VALUES
            ('gauss_legendre','becke',20,0,1,NULL,'fixed',NULL,50,'becke',3,'{}',0,'grid','legacy')""")
    before = path.read_bytes()
    main(args)
    assert "--apply --force" in capsys.readouterr().out.splitlines()[-1]
    for option in ("--force", "--apply"):
        with pytest.raises(SystemExit):
            main([*args, option])
        error = capsys.readouterr().err
        if option == "--apply":
            assert "No changes were made to this database because --force was omitted" in error
            assert "grid_setup requires --apply --force" in error
    with pytest.raises(ValueError, match="No changes were made.*--force was omitted"):
        cleanup_database(path, check_apply=True)
    assert path.read_bytes() == before

    # A failed validation after the copy must roll back the entire migration.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE VIEW broken AS SELECT missing_column FROM grid_setup")
    before = path.read_bytes()
    with pytest.raises(SystemExit):
        main([*args, "--apply", "--force"])
    assert path.read_bytes() == before
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP VIEW broken")

    # Verify a successful migration and block any unrecognized subsequent change.
    main([*args, "--apply", "--force"])
    assert cleanup_database(path) == []
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT grid_hash, comment FROM grid_setup").fetchall() == [("grid", "legacy")]
        db.execute("ALTER TABLE grid_setup ADD COLUMN custom TEXT")
    before = path.read_bytes()
    with pytest.raises(SystemExit):
        main([*args, "--apply", "--force"])
    assert path.read_bytes() == before


def legacy_moment_database(tmp_path, split):
    from sqlmodel import Session, create_engine
    from orm_import import database_declaration as m
    from orm_import.pre_dmp import PRE_DMP, SPLIT_DMP
    from orm_import.schema_cleanup import cleanup_database

    # Start with real parent jobs, then install the previous result layout.
    path = tmp_path / "populated.db"
    path.touch()
    cleanup_database(path, apply=True)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        code = m.Code(code="fixture", reported_version="1")
        atom = m.Compound(inchikey="helium", elements=["He"], bonds=[])
        conf = m.Conformation(compound_id=atom.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
        wfn = m.Wave_Function(method="hf", basis="sto-3g", conformation_id=conf.id, code_tag=code.tag, status=RecordStatus.succeeded)
        grid = m.grid_setup()
        session.add_all([code, atom, conf, wfn, grid])
        session.flush()
        parents = dict(code_tag=code.tag, wave_function_id=wfn.id, status=RecordStatus.succeeded)
        session.add(m.ElectrostaticPartitioning(id=7, method="LISA", grid_id=grid.grid_hash, **parents))
        session.flush()
        session.add(m.FCHK_File(id=wfn.id, file_name="he.fchk", size=1, size_unit="KB"))
        session.add(m.ISA_Weights(id=7, coordinates_of_sites="0 0 0", types_of_sites="He",
                                  functions_per_site="1", decay_factors="1", decay_orders="2",
                                  normalizations="1", coefficients="1"))
        session.add(m.Surface_Method(name="marching_cubes"))
        session.add(m.ISD_SRF(id=4, **parents))
        tag, wave, grid_id = code.tag, wfn.id, grid.grid_hash
        session.commit()
    engine.dispose()

    with closing(sqlite3.connect(path)) as db, db:
        for name in ("distributed_multipoles_run_files", "distributed_multipoles_run_summary", "distributed_multipoles"):
            db.execute(f"DROP TABLE {name}")
        if split:
            for sql in SPLIT_DMP.values():
                db.execute(sql)
            for key, status in [(1, RecordStatus.succeeded), (2, RecordStatus.pending)]:
                db.execute("INSERT INTO dmp_calculation VALUES (?,123,'none',?,?,?,7,'stockholder',?,?)",
                           (status, key, tag, wave, grid_id, key - 1))
            db.execute("""INSERT INTO distributed_multipoles VALUES
                ('Stone',1,'BOHR','SPHERICAL','[0]','[[0]]',8,NULL,9,7,?,1,'He','[[0,0,0]]','BOHR')""", (grid_id,))
            db.execute("INSERT INTO dmp_calculation_run_files VALUES ('host','root','sub','job.tar.xz',1,'KB',1)")
            from orm_import.pre_series import PRE_SERIES
            db.execute("DROP TABLE dmp_esp_srf")
            db.execute(PRE_SERIES["dmp_esp_srf"])
            db.execute("INSERT INTO dmp_esp_srf VALUES (1,123,'none',5,?,4,1,9,7)", (tag,))
        else:
            db.execute(PRE_DMP["distributed_multipoles"])
            db.execute("""INSERT INTO distributed_multipoles VALUES
                ('Stone',1,'BOHR','SPHERICAL','[0]','[[0]]',8,0,7,'["He"]','[[0,0,0]]','BOHR')""")
            db.execute("DROP TABLE dmp_esp_srf")
            db.execute(PRE_DMP["dmp_esp_srf"])
            db.execute("INSERT INTO dmp_esp_srf VALUES (1,123,'none',5,?,4,1,7)", (tag,))
    return path, grid_id, wave


def test_add_topology_to_populated_surfaces(tmp_path):
    from orm_import.schema_cleanup import cleanup_database

    # Keep a real surface with a dependent multipole map and an existing mesh size.
    path, _, _ = legacy_moment_database(tmp_path, split=False)
    cleanup_database(path, apply=True, force=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE isd_srf DROP COLUMN genus")
        db.execute("ALTER TABLE isd_srf DROP COLUMN num_bodies")
        db.execute("UPDATE isd_srf SET num_vertices=100, num_faces=196")
        db.execute("CREATE INDEX surface_spacing ON isd_srf(spacing)")

    # Preview is read-only. Adding nullable result fields needs no table rebuild.
    before = path.read_bytes()
    changes = ["Add nullable isd_srf.num_bodies and isd_srf.genus"]
    assert cleanup_database(path) == changes
    assert path.read_bytes() == before
    assert cleanup_database(path, apply=True) == changes
    assert cleanup_database(path, apply=True) == []
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT id, num_vertices, num_faces, num_bodies, genus FROM isd_srf").fetchall() == [
            (4, 100, 196, None, None)
        ]
        assert db.execute("SELECT surface_id FROM dmp_esp_srf").fetchall() == [(4,)]
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='surface_spacing'").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("split", [False, True])
def test_migrate_populated_multipole_sources(tmp_path, split):
    from orm_import.schema_cleanup import cleanup_database

    path, grid_id, wave = legacy_moment_database(tmp_path, split)

    # Only a forced migration may replace a populated table.
    with pytest.raises(ValueError, match="--force"):
        cleanup_database(path, apply=True)
    cleanup_database(path, apply=True, force=True)
    assert not cleanup_database(path)
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert not db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'dmp_calculation%'").fetchall()
        row = db.execute("SELECT side_result_from,grid_id,site_types,wave_function_id FROM distributed_multipoles "
                         "WHERE status=?", (RecordStatus.succeeded,)).fetchone()
        assert row == ("none" if split else "ElectrostaticPartitioning%7", grid_id, "He", wave)
        assert db.execute("SELECT distributed_multipoles_id FROM dmp_esp_srf WHERE id=5").fetchone() == (9 if split else None,)
        if split:
            assert db.execute("SELECT id,file_name FROM distributed_multipoles_run_files").fetchone() == (9, "job.tar.xz")
            assert db.execute("SELECT count(*) FROM distributed_multipoles WHERE status=?", (RecordStatus.pending,)).fetchone() == (1,)


def register_stockholder_grid(session):
    from orm_import.database_declaration import grid_setup
    from server_internal.populate.populate import populate_main

    # Check that the common grid recipe reproduces the reference database hash.
    source = Path(__file__).resolve().parents[1] / "examples" / "stockholder_grid.yaml"
    result = populate_main(grid_setup, session, json=yaml.safe_load(source.read_text()))
    assert result["ids"]["succeeded"] == ["6ab4789d491c1bc9"]


def test_legacy_horton_rank_defaults():
    from orm_import.schema_cleanup import PRE_ISA, prepare_partitioning
    from qcp_orm.util.partitioning_settings import settings_hashes

    # Preserve explicit settings and only fill missing ranks for known releases.
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(PRE_ISA)
        for key, (method, version, settings) in enumerate([
            ("lisa", "0.2.0", '{}'), ("mbis", "0.2.1", '{}'),
            ("lisa", "0.2.1", '{"lmax":5}'), ("mbis", "0.2.3", '{}'),
        ]):
            db.execute("INSERT INTO electrostatic_partitioning VALUES (0,0,'none',?,?,?,?,?,'stockholder',?,?)",
                       (key, f"qcp_run_horton@{version}", "grid", "wave", method, settings, "0" * 32))
        assert prepare_partitioning(db) == 2
        rows = db.execute("SELECT settings, settings_hash, method_settings_hash, extra_settings_hash "
                          "FROM saved_electrostatic_partitioning ORDER BY id").fetchall()
        for row, expected in zip(rows, [{"lmax": 4}, {"lmax": 4}, {"lmax": 5}, {}], strict=True):
            assert json.loads(row[0]) == expected
            assert row[1:] == tuple(settings_hashes(expected).values())


def test_migrate_analytical_weights_and_split_settings(tmp_path):
    from orm_import.schema_cleanup import ANALYTICAL_WEIGHTS, PRE_ISA, cleanup_database
    from qcp_orm.util.partitioning_settings import partitioning_settings_hash

    # Recreate the previous lowercase layout with a completed fit and its weights.
    path, _, _ = legacy_moment_database(tmp_path, split=False)
    with closing(sqlite3.connect(path)) as db, db:
        for table, sql in (("electrostatic_partitioning", PRE_ISA), ("isa_weights", ANALYTICAL_WEIGHTS)):
            db.execute(f"CREATE TEMP TABLE saved AS SELECT * FROM {table}")
            db.execute(f"DROP TABLE {table}")
            db.execute(sql)
            columns = ", ".join(row[1] for row in db.execute(f"PRAGMA table_info({table})"))
            db.execute(f"INSERT INTO {table} SELECT {columns} FROM saved")
            db.execute("DROP TABLE temp.saved")
        db.execute("UPDATE electrostatic_partitioning SET settings=?", ('{"basis":"gbasis0","lmax":4}',))

    # Backfill both digests without inventing radial samples or changing the links.
    cleanup_database(path, apply=True, force=True)
    assert not cleanup_database(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT id, coefficients, radial_grid, radial_densities FROM isa_weights").fetchone() == (7, "1", None, None)
        assert db.execute("SELECT method_settings_hash, extra_settings_hash FROM electrostatic_partitioning").fetchone() == (
            partitioning_settings_hash({"basis": "gbasis0"}), partitioning_settings_hash({"lmax": 4}))
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_migrate_partitioning_and_queue_both_gisa_bases(tmp_path):
    from sqlmodel import Session, create_engine, select
    from orm_import import database_declaration as m
    from orm_import.schema_cleanup import LEGACY_PARTITIONING, cleanup_database
    from server_internal.populate.populate import populate_main

    # Restore the previous method constraint around an existing LISA fit with children.
    path, _, _ = legacy_moment_database(tmp_path, split=False)
    with closing(sqlite3.connect(path)) as db, db:
        table = "electrostatic_partitioning"
        original = db.execute(f"SELECT * FROM {table}").fetchall()
        db.execute(f"DROP TABLE {table}")
        db.execute(LEGACY_PARTITIONING)
        legacy = [(*row[:7], row[7].upper(), *row[8:11]) for row in original]
        db.executemany(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?,?)", legacy)

    # The migration needs explicit consent and preserves fit IDs and child references.
    with pytest.raises(ValueError, match="electrostatic_partitioning"):
        cleanup_database(path, apply=True)
    cleanup_database(path, apply=True, force=True)
    assert cleanup_database(path) == []
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(f"SELECT * FROM {table}").fetchall() == original
        assert not db.execute("PRAGMA foreign_key_check").fetchall()

    # Each basis owns one fit and one KLD, even on repeated population.
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        tag = session.get(m.ElectrostaticPartitioning, 7).code_tag
        register_stockholder_grid(session)
        example = Path(__file__).resolve().parents[1] / "examples" / "gisa.yaml"
        records = yaml.safe_load(example.read_text())["records"]
        assert [row["settings"]["basis"] for row in records] == ["gbasis0", "set2-11-ravqz"]
        for row in records:
            assert row["method"] == "GISA" and row["wave_function_id"] == "inherit_all"
            assert row["grid_id"] == "6ab4789d491c1bc9"
            row["code_tag"] = tag
        payload = dict(records=records, kld_code_tag=tag)
        ids = populate_main(m.ElectrostaticPartitioning, session, json=payload)["ids"]["succeeded"]
        assert len(ids) == 2
        for row, key in zip(records, ids):
            assert json.loads(session.get(m.ElectrostaticPartitioning, key).settings) == row["settings"]

        # Omitting the default solver and rank must resolve to the same jobs.
        for row in records:
            assert row["settings"].pop("solver") == "quadprog"
            assert row["settings"].pop("lmax") == 5
        assert populate_main(m.ElectrostaticPartitioning, session, json=payload)["ids"]["omitted"] == ids
        assert sorted(session.exec(select(m.KLD.partitioning_id)).all()) == sorted(ids)
    engine.dispose()


@pytest.mark.parametrize("forced", [False, True])
def test_inherit_migrated_moments(tmp_path, forced):
    from sqlmodel import Session, create_engine
    from orm_import import database_declaration as m
    from orm_import.schema_cleanup import cleanup_database
    from server_internal.populate.populate import populate_main

    path, grid_id, _ = legacy_moment_database(tmp_path, split=False)
    cleanup_database(path, apply=True, force=True)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        # Native and independent results have different producers.
        worker = m.Code(code="qcp_dens", reported_version="1")
        session.add(worker)
        tag = worker.tag
        session.commit()

        def populate(records=None, force=False):
            payload = {"code_tag": tag} if records is None else {"records": records}
            return populate_main(m.Distributed_Multipoles, session, json=payload, force=force)["ids"]

        # An omitted rank accepts the migrated native moments on their original grid.
        auto = dict(partitioning_id="inherit_all", grid_id=grid_id, code_tag=tag)
        assert populate() == populate([auto]) == {"succeeded": [], "omitted": [7]}
        assert populate([dict(auto, max_rank=0)])["omitted"] == [7]

        # Requesting a missing rank queues one job even on repeated population.
        higher = dict(auto, max_rank=5)
        job, = populate([higher])["succeeded"]
        assert populate([higher]) == {"succeeded": [], "omitted": [job]}
        assert session.get(m.Distributed_Multipoles, job).max_rank == 5

        # Explicit selectors and --force can both request an independent result.
        request = dict(auto, max_rank=0, partitioning_id="inherit_all" if forced else 7)
        key, = populate([request], force=forced)["succeeded"]
        assert populate([request], force=forced)["omitted"] == [key]
        assert session.get(m.Distributed_Multipoles, key).side_result_from == "none"
        assert session.get(m.DMP_ESP_SRF, 5).partitioning_id == 7
    engine.dispose()


@pytest.mark.parametrize("table", ["DNS_ESP_SRF", "Distributed_Multipoles"])
def test_population_reports_reused_code_tags(tmp_path, table):
    from sqlmodel import Session, create_engine
    from orm_import import database_declaration as m
    from orm_import.schema_cleanup import cleanup_database
    from server_internal.populate.populate import populate_main

    # Use a migrated surface and partitioning to exercise both population paths.
    path, grid, wave = legacy_moment_database(tmp_path, split=False)
    cleanup_database(path, apply=True, force=True)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        model = getattr(m, table)
        inputs = (dict(surface_id=4, wave_function_id=wave) if model is m.DNS_ESP_SRF
                  else dict(partitioning_id=7, max_rank=5))
        workers = [m.Code(code="qcp_density_operations", reported_version=v) for v in ("0.4.3", "0.5.1")]
        session.add_all(workers)
        old, new = [dict(inputs, code_tag=worker.tag, grid_id=grid) for worker in workers]
        session.commit()

        # A previous request in the same batch can also supply the reused row.
        result = populate_main(model, session, json={"records": [old, new]})
        assert result["ids"]["succeeded"] == result["ids"]["omitted"]
        details = "- REUSED    : 1  (different code_tag: qcp_density_operations@0.4.3 -> qcp_density_operations@0.5.1)"
        assert details in result["message"]
        assert details in populate_main(model, session, json={"records": [new]})["message"]

        # Once the requested version exists, prefer it and omit the upgrade hint.
        forced = populate_main(model, session, json={"records": [new]}, force=True)
        assert len(forced["ids"]["succeeded"]) == 1
        exact = populate_main(model, session, json={"records": [new]})
        assert exact["ids"]["omitted"] == forced["ids"]["succeeded"]
        assert "--force" not in exact["message"]
    engine.dispose()


def test_queue_evaluations_after_camcasp(tmp_path):
    from sqlmodel import Session, create_engine
    from orm_import import database_declaration as m
    from orm_import.schema_cleanup import cleanup_database
    from server_internal.populate.populate import populate_main

    # Start with a migrated LISA fit and add one completed BS-ISA fit.
    path, _, wave = legacy_moment_database(tmp_path, split=False)
    cleanup_database(path, apply=True, force=True)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as session:
        tag = session.get(m.ElectrostaticPartitioning, 7).code_tag
        isa = m.ElectrostaticPartitioning(method="BSISA", wave_function_id=wave,
                                          status=RecordStatus.succeeded, code_tag=tag)
        session.add(isa)
        session.flush()
        session.add(m.ISA_Weights(**dict(session.get(m.ISA_Weights, 7).model_dump(), id=isa.id)))
        key = isa.id
        session.commit()

        register_stockholder_grid(session)

        # Use the same input files as the CLI. Replaying must reuse the jobs.
        def queue(model, name):
            source = Path(__file__).resolve().parents[1] / "examples" / name
            payload = yaml.safe_load(source.read_text())
            payload["records"][0]["code_tag"] = tag
            return populate_main(model, session, json=payload)["ids"]

        kld, = queue(m.KLD, "bsisa_kld.yaml")["succeeded"]
        jobs = queue(m.Distributed_Multipoles, "rank5_dmp.yaml")["succeeded"]
        assert queue(m.KLD, "bsisa_kld.yaml")["omitted"] == [kld]
        assert queue(m.Distributed_Multipoles, "rank5_dmp.yaml")["omitted"] == jobs
        rows = [session.get(m.Distributed_Multipoles, job) for job in jobs]
        assert sorted(row.partitioning_id for row in rows) == [7, key]
        assert all(row.max_rank == 5 for row in rows)
        target = session.get(m.KLD, kld)
        assert target.partitioning_id == key
        assert target.grid_id == next(row.grid_id for row in rows if row.partitioning_id == key)
    engine.dispose()


@pytest.mark.parametrize("collision", [False, True])
@pytest.mark.parametrize("method", ["LISA", "GISA"])
def test_lowercase_partitioning_preserves_ids(tmp_path, collision, method):
    from hashlib import sha256
    from orm_import.schema_cleanup import GISA_PARTITIONING, LEGACY_PARTITIONING, cleanup_database

    # Include existing weights and a dependent multipole job in the migration.
    path, grid, wave = legacy_moment_database(tmp_path, split=True)
    with closing(sqlite3.connect(path)) as db, db:
        row = db.execute("SELECT * FROM electrostatic_partitioning WHERE id=7").fetchone()
        db.execute("DROP TABLE electrostatic_partitioning")
        db.execute(GISA_PARTITIONING if method == "GISA" else LEGACY_PARTITIONING)
        for key, basis in [(7, "GBasis0"), (8, "gbasis0")][:1 + collision]:
            settings = json.dumps({"basis": basis}, separators=(",", ":"))
            db.execute("INSERT INTO electrostatic_partitioning VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (*row[:3], key, *row[4:7], method, "stockholder", settings, sha256(settings.encode()).hexdigest()[:32]))

    # A conflict must leave even a forced migration untouched.
    before = path.read_bytes()
    if collision:
        for apply in (False, True):
            with pytest.raises(ValueError, match="IDs 7,8"):
                cleanup_database(path, apply=apply, force=True)
        assert path.read_bytes() == before
        return

    assert any("Lowercase" in line for line in cleanup_database(path))
    assert path.read_bytes() == before
    cleanup_database(path, apply=True, force=True)
    assert not cleanup_database(path)
    with closing(sqlite3.connect(path)) as db:
        settings = '{"basis":"gbasis0"}'
        assert db.execute("SELECT id,wave_function_id,grid_id,method,settings,settings_hash "
                          "FROM electrostatic_partitioning").fetchone() == (
            7, wave, grid, method.lower(), settings, sha256(settings.encode()).hexdigest()[:32])
        assert db.execute("SELECT id FROM isa_weights").fetchone() == (7,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
