"""Plan SQLite schema updates and apply supported migrations atomically."""

from orm_import.qcAPI_database import RecordStatus
import json
from math import comb
from pathlib import Path
import re
import sqlite3
from time import time

import qcp_orm
from qcpAPI import __version__
from util.sqlite_connections import existing_database
from .pre_dmp import PRE_DMP, PRE_ORDERING, SEPARATE_ORDERING, SPLIT_DMP
from .pre_unified import PRE_UNIFIED
from .pre_series import PRE_SERIES
from .pre_isa import PRE_ISA


# Recognize the uppercase layouts before and after GISA support.
LEGACY_PARTITIONING = """CREATE TABLE electrostatic_partitioning (
    status INTEGER NOT NULL,
    timestamp FLOAT NOT NULL,
    side_result_from VARCHAR NOT NULL,
    id INTEGER NOT NULL,
    code_tag VARCHAR NOT NULL,
    grid_id VARCHAR,
    wave_function_id VARCHAR NOT NULL,
    method VARCHAR NOT NULL,
    family VARCHAR NOT NULL,
    settings VARCHAR NOT NULL,
    settings_hash VARCHAR(32) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_partitioning_job UNIQUE (wave_function_id, method, settings, grid_id, code_tag),
    CONSTRAINT ck_partitioning_settings_hash CHECK (length(settings_hash) = 32 AND settings_hash NOT GLOB '*[^0-9a-f]*'),
    CONSTRAINT uq_partitioning_id_family UNIQUE (id, family),
    CONSTRAINT ck_partitioning_method_family CHECK ((method IN ('MBIS','LISA','BSISA') AND family = 'stockholder') OR (method = 'GDMA' AND family = 'DMA')),
    CONSTRAINT ck_partitioning_settings CHECK (json_type(settings) = 'object' AND json(settings) = settings AND json_type(settings, '$.basis') IS NOT 'null'),
    FOREIGN KEY(code_tag) REFERENCES code (tag),
    FOREIGN KEY(grid_id) REFERENCES grid_setup (grid_hash),
    FOREIGN KEY(wave_function_id) REFERENCES wave_function (id)
)"""


GISA_PARTITIONING = LEGACY_PARTITIONING.replace("'BSISA')", "'BSISA','GISA')")


ANALYTICAL_WEIGHTS = """CREATE TABLE isa_weights (
    coordinates_of_sites VARCHAR NOT NULL,
    types_of_sites VARCHAR NOT NULL,
    functions_per_site VARCHAR NOT NULL,
    decay_factors VARCHAR NOT NULL,
    decay_orders VARCHAR NOT NULL,
    normalizations VARCHAR NOT NULL,
    coefficients VARCHAR NOT NULL,
    initial_coefficients VARCHAR,
    id INTEGER NOT NULL,
    family VARCHAR NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_isa_parent CHECK (family = 'stockholder'),
    FOREIGN KEY(id, family) REFERENCES electrostatic_partitioning (id, family)
)"""


COLUMN_BACKFILL = {
    "isa_weights": {"radial_grid": "NULL", "radial_densities": "NULL"},
    "electrostatic_partitioning": {},
    "grid_setup": {},
    "distributed_multipoles": {},
    "dmp_esp_srf": {"distributed_multipoles_id": "NULL", "series": "0"},
    "mol_esp_srf": {"series": "0"},
}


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
    from server_external.launch_server import SQLModel
    from sqlmodel import create_engine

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
    migrations = set()
    for table in sorted(outdated | obsolete):
        # Check emptiness inside the same transaction that may drop the table.
        if connection.execute(f"SELECT 1 FROM {quote_identifier(table)} LIMIT 1").fetchone():
            known = [PRE_DMP[table]] if table in PRE_DMP else []
            if table in PRE_UNIFIED:
                known.append(PRE_UNIFIED[table])
            if table in PRE_SERIES:
                known.append(PRE_SERIES[table])
            if table == "electrostatic_partitioning":
                known.extend((LEGACY_PARTITIONING, GISA_PARTITIONING, PRE_ISA))
            if table == "isa_weights":
                known.append(ANALYTICAL_WEIGHTS)
            if table == "distributed_multipoles":
                known.extend([SEPARATE_ORDERING, SEPARATE_ORDERING.replace("normalization", "convention"),
                              PRE_ORDERING, SPLIT_DMP[table], SPLIT_DMP[table].replace("normalization", "convention")])
            if any(sql_tokens(existing[table]["table", table]) == sql_tokens(sql) for sql in known):
                if table == "distributed_multipoles" and "legacy_cartesian" in sql_tokens(existing[table]["table", table]) and connection.execute(
                    "SELECT 1 FROM distributed_multipoles WHERE legacy_cartesian AND upper(representation)='CARTESIAN' LIMIT 1"
                ).fetchone():
                    blockers.append("Convert legacy Cartesian scaling before migrating distributed_multipoles")
                migrations.add(table)
            else:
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

    return missing, outdated, obsolete, migrations, blockers


def read_meta(connection):
    rows = connection.execute("SELECT id, qcpAPI_version, qcp_orm_version FROM meta LIMIT 2").fetchall()
    if len(rows) > 1:
        raise ValueError("Expected one Meta row")
    return rows[0] if rows else None


def prepare_moments(connection):
    # Older rows used lower triangular order except for diagonal-first quadrupoles.
    table = "temp.saved_distributed_multipoles"
    rows = connection.execute(f"SELECT id, representation, ranks, site_types, multipoles FROM {table}")
    for key, representation, ranks, labels, packed in rows:
        labels = json.loads(labels)
        if any(str(label).split() != [str(label)] for label in labels):
            raise ValueError(f"Invalid site label in distributed_multipoles {key}")
        if representation.upper() == "CARTESIAN":
            ranks = json.loads(ranks)
            values = json.loads(packed)
            width = sum(comb(k + 2, 2) for k in ranks)
            if any(len(site) != width for site in values):
                raise ValueError(f"Incomplete Cartesian moments in distributed_multipoles {key}")
            if 2 in ranks:
                pos = sum(comb(k + 2, 2) for k in ranks[:ranks.index(2)])
                for site in values:
                    site[pos:pos + 6] = [site[pos+i] for i in (0, 3, 1, 4, 5, 2)]
                packed = json.dumps(values, allow_nan=False)
        connection.execute(f"UPDATE {table} SET site_types=?, multipoles=? WHERE id=?",
                           (" ".join(map(str, labels)), packed, key))

    # Keep existing positive keys and move each signed result with all its references.
    largest = connection.execute(f"SELECT max(id) FROM {table}").fetchone()[0]
    negative = connection.execute(f"SELECT id FROM {table} WHERE id < 0 ORDER BY id DESC").fetchall()
    for new_id, (old_id,) in enumerate(negative, start=max(0, largest or 0) + 1):
        connection.execute(f"UPDATE {table} SET id=? WHERE id=?", (new_id, old_id))
        for child in ("mol_esp_srf", "dmp_esp_srf"):
            # The old molecular map links may already be staged for the same migration.
            if child == "mol_esp_srf" and connection.execute(
                    "SELECT 1 FROM sqlite_temp_schema WHERE name='saved_mol_esp_srf'").fetchone():
                child = "temp.saved_mol_esp_srf"
            columns = connection.execute(f"SELECT * FROM {child} LIMIT 0").description
            if "distributed_multipoles_id" in {col[0] for col in columns}:
                connection.execute(f"UPDATE {child} SET distributed_multipoles_id=? WHERE distributed_multipoles_id=?",
                                   (new_id, old_id))
        connection.execute("UPDATE qcpapi_result_provenance SET row_id=? "
                           "WHERE table_name='distributed_multipoles' AND row_id=?", (str(new_id), str(old_id)))


def migrate_convention(row):
    from qcp_orm.data_models.multipolar_properties import stone_prefactor

    # Earlier Cartesian rows used Stone scaling even in triangular packing.
    normalization = row.pop("normalization", row.get("convention"))
    if normalization.lower() != "stone":
        raise ValueError(f"Unknown normalization for distributed_multipoles {row['id']}")
    order = row.pop("ordering", None)
    row["convention"] = "Stone" if order in (None, "stone") else order
    if row["convention"] == "Stone" or row["multipoles"] is None:
        return

    # Remove only the rank prefactor. Preserve ordering, traces and site identities.
    scales = [stone_prefactor(k) for k in json.loads(row["ranks"]) for _ in range(comb(k + 2, 2))]
    sites = json.loads(row["multipoles"])
    values = [[x / scale for x, scale in zip(site, scales, strict=True)] for site in sites]
    row["multipoles"] = json.dumps(values, allow_nan=False)


def restore_moments(connection, columns):
    # Convert the release format before assigning provenance to each moment set.
    if "legacy_cartesian" in columns:
        prepare_moments(connection)
    split = "dmp_calculation_id" in columns
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    table = "temp.saved_distributed_multipoles"
    if split:
        connection.execute("CREATE TEMP TABLE job_ids (job INTEGER PRIMARY KEY, result INTEGER UNIQUE)")
    for saved in cursor.execute(f"SELECT * FROM {table}"):
        row = dict(saved)
        if "legacy_cartesian" in row:
            row.pop("legacy_cartesian")
            row["ordering"] = "lower_triangular" if row["representation"].upper() == "CARTESIAN" else None
        migrate_convention(row)

        # Preserve positive result IDs. Both ESP families reference them directly.
        job = row.pop("dmp_calculation_id", None)
        if job is None and "side_result_from" not in columns:
            parent = row.setdefault("partitioning_id", row["id"])
            wfn, grid, tag, stamp = connection.execute(
                "SELECT wave_function_id,grid_id,code_tag,timestamp FROM electrostatic_partitioning WHERE id=?",
                (parent,)).fetchone()
            row.update(status=RecordStatus.succeeded, side_result_from=f"ElectrostaticPartitioning%{parent}", grid_id=grid,
                       wave_function_id=wfn, code_tag=tag, timestamp=stamp, max_rank=max(json.loads(row["ranks"])))
        elif job is not None:
            fields = connection.execute(
                "SELECT wave_function_id,grid_id,code_tag,timestamp,max_rank,partitioning_id,status "
                "FROM dmp_calculation WHERE id=?", (job,)).fetchone()
            wfn, grid, tag, stamp, rank, parent, status = fields
            if (grid, parent, status) != (row["grid_id"], row["partitioning_id"], RecordStatus.succeeded):
                raise ValueError(f"Inconsistent source for multipole result {row['id']}")
            row.update(status=status, side_result_from="none", wave_function_id=wfn,
                       code_tag=tag, timestamp=stamp, max_rank=rank)
            connection.execute("INSERT INTO job_ids VALUES (?,?)", (job, row["id"]))
        keys = ", ".join(map(quote_identifier, row))
        marks = ", ".join("?" for _ in row)
        connection.execute(f"INSERT INTO distributed_multipoles ({keys}) VALUES ({marks})", tuple(row.values()))
    if split:
        merge_job_history(connection)


def merge_job_history(connection):
    # Keep queued and failed jobs which have no tensor yet.
    rows = connection.execute("SELECT id,status,timestamp,code_tag,wave_function_id,partitioning_id,grid_id,max_rank "
                              "FROM dmp_calculation WHERE id NOT IN (SELECT job FROM job_ids)")
    for key, *fields in rows.fetchall():
        if fields[0] == 1:
            raise ValueError(f"Succeeded DMP job {key} has no result")
        new = connection.execute("""
            INSERT INTO distributed_multipoles
            (status,timestamp,code_tag,wave_function_id,partitioning_id,grid_id,max_rank,side_result_from,
             convention,traceless,length_units,representation,ranks,multipole_decimals,site_length_units)
            VALUES (?,?,?,?,?,?,?,'none','lower_triangular',1,'BOHR','Cartesian','[]',8,'BOHR')
        """, fields)
        connection.execute("INSERT INTO job_ids VALUES (?,?)", (key, new.lastrowid))

    # File paths stay unchanged. Only the owning row and provenance key change.
    for suffix in ("_run_files", "_run_summary", ""):
        source, target = "dmp_calculation" + suffix, "distributed_multipoles" + suffix
        if suffix:
            names = [name for _, name, *_ in connection.execute(f"PRAGMA table_info({source})") if name != "id"]
            columns = ", ".join(map(quote_identifier, names))
            connection.execute(f"INSERT INTO {target} (id,{columns}) SELECT result,{columns} "
                               f"FROM {source} JOIN job_ids ON job=id")
        connection.execute("""
            INSERT OR IGNORE INTO qcpapi_result_provenance (table_name,row_id,version_key)
            SELECT ?,CAST(result AS TEXT),version_key FROM qcpapi_result_provenance
            JOIN job_ids ON job=CAST(row_id AS INTEGER) WHERE table_name=?
        """, (target, source))
        connection.execute("DELETE FROM qcpapi_result_provenance WHERE table_name=?", (source,))
        connection.execute(f"DROP TABLE {source}")
    connection.execute("DROP TABLE temp.job_ids")


def prepare_partitioning(connection):
    from qcp_orm.util.partitioning_settings import canonical_settings, partitioning_settings_hash, split_settings

    # Normalize a temporary copy before rebuilding the immutable scientific identity.
    connection.create_function("canonical_settings", 1, canonical_settings)
    connection.create_function("settings_digest", 1, partitioning_settings_hash)
    connection.create_function("split_digest", 2, lambda value, i: partitioning_settings_hash(split_settings(value)[i]))
    connection.execute("CREATE TEMP TABLE saved_electrostatic_partitioning AS SELECT * FROM electrostatic_partitioning")
    for column in ("method_settings_hash", "extra_settings_hash"):
        connection.execute(f"ALTER TABLE saved_electrostatic_partitioning ADD COLUMN {column} VARCHAR(32)")

    # These HORTON releases defaulted to rank four before the API recorded lmax.
    backfilled = connection.execute("""
        UPDATE saved_electrostatic_partitioning SET settings = json_insert(settings, '$.lmax', 4)
        WHERE lower(method) IN ('lisa', 'mbis')
          AND code_tag IN ('qcp_run_horton@0.2.0', 'qcp_run_horton@0.2.1')
          AND json_type(settings, '$.lmax') IS NULL
    """).rowcount

    # Compute all digests after making legacy defaults explicit.
    connection.execute("""
        UPDATE saved_electrostatic_partitioning
        SET method = lower(method), settings = canonical_settings(settings), settings_hash = settings_digest(settings),
            method_settings_hash = split_digest(settings, 0), extra_settings_hash = split_digest(settings, 1)
    """)

    # Report conflicts during preview as well as application, including jobs without grids.
    collision = connection.execute("""
        SELECT group_concat(id) FROM saved_electrostatic_partitioning
        GROUP BY wave_function_id, method, settings, grid_id, code_tag HAVING count(*) > 1 LIMIT 1
    """).fetchone()
    if collision:
        raise ValueError(f"Normalizing settings would merge electrostatic_partitioning IDs {collision[0]}")
    return backfilled


def restore_rows(connection, table):
    # Copy all original columns and supply only the new provenance fields.
    additions = COLUMN_BACKFILL[table].copy()
    saved = f"saved_{table}"
    columns = [row[1] for row in connection.execute(f"PRAGMA temp.table_info({saved})")]
    if table == "dmp_esp_srf" and "distributed_multipoles_id" in columns:
        del additions["distributed_multipoles_id"]
    if table == "distributed_multipoles":
        restore_moments(connection, columns)
        connection.execute(f"DROP TABLE temp.{saved}")
        return
    target = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if set(columns) | additions.keys() != target or set(columns) & additions.keys():
        raise ValueError(f"Unexpected target schema for {table}")
    names = ", ".join(map(quote_identifier, [*columns, *additions]))
    values = ", ".join([*(f"saved.{quote_identifier(c)}" for c in columns), *additions.values()])
    connection.execute(f"INSERT INTO {table} ({names}) SELECT {values} FROM temp.{saved} AS saved")
    connection.execute(f"DROP TABLE temp.{saved}")


def apply_cleanup(connection, existing, current, missing, outdated, obsolete, migrations, meta, versions):
    # Preserve registered data before rebuilding tables inside the same transaction.
    for table in migrations - {"electrostatic_partitioning"}:
        connection.execute(f"CREATE TEMP TABLE saved_{table} AS SELECT * FROM {table}")
    for table in sorted(outdated | obsolete):
        connection.execute(f"DROP TABLE {quote_identifier(table)}")
    for table in sorted(missing | outdated):
        connection.execute(current[table]["table", table])
    # Distinguish the old split molecular source layout from a single-cutoff map.
    unify = {name for name in PRE_UNIFIED.keys() & outdated
             if sql_tokens(existing[name]["table", name]) == sql_tokens(PRE_UNIFIED[name])}
    for table in COLUMN_BACKFILL:
        if table in migrations - unify:
            restore_rows(connection, table)
    if unify:
        from .unify_moments import restore_molecular_sources
        restore_molecular_sources(connection, migrations & unify)

    # Keep historical execution IDs, archives and provenance. Their statistics describe one cutoff.
    for table in sorted(PRE_SERIES.keys() & migrations):
        if not table.endswith("_stats"):
            continue
        parent = table.removesuffix("_stats")
        kind = parent.split("_")[0]
        columns = ", ".join(quote_identifier(row[1]) for row in connection.execute(
            f"PRAGMA temp.table_info(saved_{table})"))
        extra, value = (", molecular", ", 0") if kind == "dmp" else ("", "")
        trial = f"{kind}_esp_srf"
        key = f"p.{kind}_map_id" if "_vs_" in parent else "p.id"
        connection.execute(f"""
            INSERT INTO {table} ({columns}, evaluation_id, rank_mask{extra})
            SELECT s.*, s.id, t.rank_mask{value} FROM temp.saved_{table} s
            LEFT JOIN {parent} p ON p.id=s.id LEFT JOIN {trial} t ON t.id={key}
        """)
        connection.execute(f"DROP TABLE temp.saved_{table}")

    # Install triggers after the copy to avoid replaying user-defined side effects.
    for table in sorted(missing | outdated):
        for key, statement in current[table].items():
            if key[0] != "table":
                connection.execute(statement)
        for key, statement in existing.get(table, {}).items():
            if key[0] != "table" and key not in current[table]:
                if table == "mol_esp_srf" and key[1] in (
                    "uq_mol_esp_distributed_multipoles_id", "ix_dep_mol_esp_srf_distributed_multipoles_id"
                ):
                    continue
                connection.execute(statement)

    # Validate the resulting relationships before recording the current versions.
    violation = connection.execute("PRAGMA foreign_key_check").fetchone()
    if violation:
        raise ValueError(f"Foreign-key violation in {violation[0]} referencing {violation[2]}")
    for (view,) in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'view'"):
        connection.execute(f"SELECT * FROM {quote_identifier(view)} LIMIT 0")

    write_meta(connection, meta, versions)


def write_meta(connection, meta, versions):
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


class OfflineUpdateRequired(ValueError):
    """The live update found structural changes that require exclusive access."""


def add_surface_topology(connection, existing, current, *, apply):
    # Only the previous surface layout can be upgraded by appending two columns.
    key = ("table", "isd_srf")
    target = current["isd_srf"][key]
    previous = re.sub(r"\bnum_bodies INTEGER,\s*genus INTEGER,\s*", "", target)
    if previous == target or sql_tokens(existing.get("isd_srf", {}).get(key, "")) != sql_tokens(previous):
        return []

    # Existing rows have unknown topology. Neither count follows from V and F alone.
    if apply:
        connection.execute("ALTER TABLE isd_srf ADD COLUMN num_bodies INTEGER")
        connection.execute("ALTER TABLE isd_srf ADD COLUMN genus INTEGER")
    existing["isd_srf"][key] = target
    return ["Add nullable isd_srf.num_bodies and isd_srf.genus"]


def cleanup_database(database: str | Path, *, apply: bool = False, force: bool = False,
                     check_apply: bool = False, metadata_only: bool = False) -> list[str]:
    # Hold a write lock from inspection through commit so row counts cannot change.
    current = current_definitions()
    with existing_database(database, write=apply) as connection, connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        existing = definitions(connection)

        changes = add_surface_topology(connection, existing, current, apply=apply and not metadata_only)

        # SQLite can rename the ESP mean column in place, including in populated databases.
        for table in sorted(existing.keys() & current.keys()):
            if not table.endswith("_esp_srf_stats"):
                continue
            key = ("table", table)
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({quote_identifier(table)})")}
            if "avr" in columns and "mean" not in columns:
                changes.append(f"Rename {table}.avr to mean")
                if apply and not metadata_only:
                    connection.execute(f"ALTER TABLE {quote_identifier(table)} RENAME COLUMN avr TO mean")
                existing[table][key] = re.sub(r"\bavr\b", "mean", existing[table][key])

        # Compare the remaining schema changes after the in-place column updates.
        if changes and apply and not metadata_only:
            existing = definitions(connection)
        # Add the CamCASP index in place when the partitioning table already exists.
        index = ("index", "uq_camcasp_settings")
        parent = "electrostatic_partitioning"
        index_sql = current.get(parent, {}).get(index)
        add_index = index_sql and parent in existing and index not in existing[parent]
        if add_index:
            existing[parent][index] = index_sql
        missing, outdated, obsolete, migrations, blockers = plan_cleanup(connection, existing, current)
        # Only the known split schema may be folded into the runnable table.
        if "dmp_calculation" in existing:
            for name, sql in SPLIT_DMP.items():
                if name != "distributed_multipoles" and sql_tokens(existing.get(name, {}).get(("table", name), "")) != sql_tokens(sql):
                    blockers.append(f"Unrecognized legacy table {name}")
            if "distributed_multipoles" not in outdated:
                blockers.append("Missing the previous distributed multipoles layout")
            else:
                migrations.add("distributed_multipoles")
                changes.append("Merge dmp_calculation jobs, summaries and archive links into distributed_multipoles")
        if parent in migrations:
            backfilled = prepare_partitioning(connection)
            if backfilled:
                changes.append(f"Record the legacy lmax of 4 for {backfilled} LISA and MBIS fits")
            changes.append("Lowercase partitioning methods and named bases, preserving IDs and refreshing settings hashes")
        if blockers:
            raise ValueError("\n".join(blockers))
        if migrations and (apply or check_apply) and not force:
            raise ValueError(
                "No changes were made to this database because --force was omitted. "
                f"Migrating {', '.join(sorted(migrations))} requires --apply --force."
            )

        # Include metadata changes in the preview so the server can skip a no-op restart.
        meta = None if "meta" in missing | outdated else read_meta(connection)
        versions = (__version__, qcp_orm.__version__)
        changes.extend(
            f"{label} {', '.join(sorted(tables))}"
            for label, tables in (("Create", missing), ("Recreate", outdated - migrations),
                                  ("Migrate with --apply --force", migrations), ("Remove", obsolete))
            if tables
        )
        if add_index and parent not in outdated:
            changes.append("Create index uq_camcasp_settings")
            if apply and not metadata_only:
                connection.execute(index_sql)

        # Check reservations again under the write lock after the listener drains.
        if changes and check_apply and "worker" in existing:
            if connection.execute("SELECT 1 FROM worker LIMIT 1").fetchone():
                raise ValueError("Finish or reset worker claims before applying structural changes")
        if metadata_only and changes:
            raise OfflineUpdateRequired(*changes)
        if meta is None or meta[1:] != versions:
            changes.append(f"Record qcpAPI {versions[0]} and qcp_orm {versions[1]} in Meta")
        if apply and metadata_only:
            write_meta(connection, meta, versions)
        elif apply:
            apply_cleanup(connection, existing, current, missing, outdated, obsolete, migrations, meta, versions)
    return changes
