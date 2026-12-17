import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import qcpAPI
import qcp_orm
from qcpAPI.cli import main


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
