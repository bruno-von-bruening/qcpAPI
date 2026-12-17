"""Update empty qcpAPI tables in an offline SQLite database."""

from contextlib import closing
from pathlib import Path
import re
import sqlite3
from time import time

import qcp_orm
from qcpAPI import __version__


OBSOLETE_TABLES = {"partitioning", "partitioning_run_files", "partitioning_run_summary"}
SQL_TOKEN = re.compile(
    r"""--[^\n]*|/\*[\s\S]*?\*/|'(?:[^']|'')*'|"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\]|\w+|[^\s]"""
)


def sql_tokens(statement):
    # Compare SQLite definitions independent of whitespace, comments and identifier quoting.
    return tuple(
        token if token.startswith("'") else token.strip('"`[]').lower()
        for token in SQL_TOKEN.findall(statement)
        if not token.startswith(("--", "/*"))
    )


def quote_identifier(name):
    return '"' + name.replace('"', '""') + '"'


def definitions(connection):
    # Read table definitions first so their indexes and triggers can be recreated afterward.
    tables = {}
    for kind, name, table, statement in connection.execute(
        """
        SELECT type, name, tbl_name, sql FROM sqlite_schema
        WHERE type IN ('table', 'index', 'trigger') AND sql IS NOT NULL
          AND substr(tbl_name, 1, 7) <> 'sqlite_'
        ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name
        """
    ):
        tables.setdefault(table.lower(), {})[kind, name.lower()] = statement
    return tables


def current_definitions():
    # Load the same models as server startup, including worker and provenance tables.
    from server_external.launch_server import SQLModel, create_engine

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            SQLModel.metadata.create_all(connection)
            return definitions(connection.connection.driver_connection)
    finally:
        engine.dispose()


def plan_cleanup(connection, existing, current):
    # Keep data and unrelated tables intact, including extra indexes on current tables.
    missing = current.keys() - existing.keys()
    obsolete = (existing.keys() - current.keys()) & OBSOLETE_TABLES
    outdated = {
        table for table in current.keys() & existing.keys()
        if any(
            sql_tokens(existing[table].get(key, "")) != sql_tokens(statement)
            for key, statement in current[table].items()
        )
    }
    blockers = []
    for table in sorted(outdated | obsolete):
        # Check emptiness inside the same transaction that may drop the table.
        if connection.execute(f"SELECT 1 FROM {quote_identifier(table)} LIMIT 1").fetchone():
            blockers.append(f"{table} contains rows and requires a data migration")

    # Foreign-key checks can miss an obsolete target when its child has no rows.
    for table in sorted(existing.keys() - outdated - obsolete):
        for foreign_key in connection.execute(f"PRAGMA foreign_key_list({quote_identifier(table)})"):
            if foreign_key[2].lower() in obsolete:
                blockers.append(f"{table} still references obsolete table {foreign_key[2]}")

    # A view or a trigger on a retained table may also use a retired table name.
    for kind, name, table, statement in connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE type IN ('view', 'trigger')"
    ):
        table = table.lower()
        replaced = table in outdated and (kind, name.lower()) in current[table]
        if table not in obsolete and not replaced and obsolete.intersection(sql_tokens(statement)):
            blockers.append(f"{name} references an obsolete partitioning table")

    return missing, outdated, obsolete, blockers


def read_meta(connection):
    rows = connection.execute("SELECT id, qcpAPI_version, qcp_orm_version FROM meta LIMIT 2").fetchall()
    if len(rows) > 1:
        raise ValueError("Expected one Meta row")
    return rows[0] if rows else None


def apply_cleanup(connection, existing, current, missing, outdated, obsolete, meta, versions):
    # Recreate empty tables with their current constraints, indexes and triggers.
    for table in sorted(outdated | obsolete):
        connection.execute(f"DROP TABLE {quote_identifier(table)}")
    for table in sorted(missing | outdated):
        for statement in current[table].values():
            connection.execute(statement)
        for key, statement in existing.get(table, {}).items():
            if key[0] != "table" and key not in current[table]:
                connection.execute(statement)

    # Validate the resulting relationships before recording the current versions.
    violation = connection.execute("PRAGMA foreign_key_check").fetchone()
    if violation:
        raise ValueError(f"Foreign-key violation in {violation[0]} referencing {violation[2]}")
    for (view,) in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'view'"):
        connection.execute(f"SELECT * FROM {quote_identifier(view)} LIMIT 0")

    # Preserve the original creation time and other metadata on an existing row.
    if meta is None:
        now = time()
        connection.execute(
            "INSERT INTO meta (id, qcpAPI_version, qcp_orm_version, created_on, last_updated, other_info) "
            "VALUES (1, ?, ?, ?, ?, '{}')", (*versions, now, now),
        )
    elif meta[1:] != versions:
        connection.execute(
            "UPDATE meta SET qcpAPI_version = ?, qcp_orm_version = ?, last_updated = ? WHERE id = ?",
            (*versions, time(), meta[0]),
        )


def cleanup_database(database: str | Path, *, apply: bool = False) -> list[str]:
    # Hold a write lock from inspection through commit so row counts cannot change.
    mode = "rw" if apply else "ro"
    current = current_definitions()
    with closing(sqlite3.connect(f"{Path(database).resolve().as_uri()}?mode={mode}", uri=True)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        existing = definitions(connection)

        # SQLite can rename the ESP mean column in place, including in populated databases.
        renamed = []
        for table in sorted(existing.keys() & current.keys()):
            if not table.endswith("_esp_srf_stats"):
                continue
            key = ("table", table)
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({quote_identifier(table)})")}
            if "avr" in columns and "mean" not in columns:
                renamed.append(f"Rename {table}.avr to mean")
                if apply:
                    connection.execute(f"ALTER TABLE {quote_identifier(table)} RENAME COLUMN avr TO mean")
                existing[table][key] = re.sub(r"\bavr\b", "mean", existing[table][key])

        # Compare the remaining schema changes after accounting for the column rename.
        if renamed and apply:
            existing = definitions(connection)
        missing, outdated, obsolete, blockers = plan_cleanup(connection, existing, current)
        if blockers:
            raise ValueError("\n".join(blockers))

        # Include metadata changes in the preview so the server can skip a no-op restart.
        meta = None if "meta" in missing | outdated else read_meta(connection)
        versions = (__version__, qcp_orm.__version__)
        changes = renamed + [
            f"{label} {', '.join(sorted(tables))}"
            for label, tables in (("Create", missing), ("Recreate", outdated), ("Remove", obsolete))
            if tables
        ]
        if meta is None or meta[1:] != versions:
            changes.append(f"Record qcpAPI {versions[0]} and qcp_orm {versions[1]} in Meta")
        if apply:
            apply_cleanup(connection, existing, current, missing, outdated, obsolete, meta, versions)
    return changes
