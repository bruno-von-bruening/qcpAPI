"""Migrate molecular ESP sources in the schema update transaction."""

from collections import defaultdict
import json
import sqlite3

from .database_declaration import Conformation, Distributed_Multipoles, Molecular_Multipoles
from .qcAPI_database import RecordStatus


def _insert_sum(connection, source, center, default):
    # Use the same translation and Stone normalization as a new calculation.
    total = Molecular_Multipoles.from_distributed(
        source, center, center_type="CONC" if center == default else "custom")
    values = total.model_dump(mode="json", exclude={"id"})
    for field in total.__json_keys__:
        values[field] = json.dumps(values[field], allow_nan=False)
    names = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    return connection.execute(
        f"INSERT INTO molecular_multipoles ({names}) VALUES ({placeholders})", tuple(values.values())
    ).lastrowid


def _distributed_sources(connection):
    # Preserve the stored coordinate frame, including legacy conformations.
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    for row in cursor.execute("""
        SELECT d.*, c.coordinates, c.elements FROM distributed_multipoles d
        JOIN wave_function w ON w.id=d.wave_function_id
        JOIN conformation c ON c.id=w.conformation_id ORDER BY d.id
    """):
        fields = dict(row)
        conf = Conformation.model_construct(coordinates=fields.pop("coordinates"), elements=fields.pop("elements"))
        for field in ("ranks", "site_coordinates"):
            if fields[field] is not None:
                fields[field] = json.loads(fields[field])
        if fields["site_types"]:
            fields["site_types"] = [int(x) if x.isdecimal() else x for x in fields["site_types"].split()]
        yield Distributed_Multipoles(**fields), conf.center_of_nuclear_charge()


def restore_molecular_sources(connection, migrations):
    # Copy Psi4 rows first so new sums cannot take an existing ID.
    if "molecular_multipoles" in migrations:
        columns = ", ".join(row[1] for row in connection.execute("PRAGMA temp.table_info(saved_molecular_multipoles)"))
        connection.execute(f"""
            INSERT INTO molecular_multipoles ({columns}, ordering)
            SELECT *, 'lower_triangular' FROM temp.saved_molecular_multipoles
        """)
        connection.execute("DROP TABLE temp.saved_molecular_multipoles")

    # Record every distinct map origin, including requested centers away from the nuclei.
    centers = defaultdict(set)
    restore_maps = "mol_esp_srf" in migrations
    if restore_maps:
        for key, packed in connection.execute("""
            SELECT DISTINCT distributed_multipoles_id, expansion_center FROM temp.saved_mol_esp_srf
            WHERE distributed_multipoles_id IS NOT NULL
        """):
            centers[key].add(tuple(json.loads(packed)))

    # Backfill the default tensor once for each completed source. A requested
    # center on a queued job remains reserved until the calculation succeeds.
    keys = {}
    for source, default in _distributed_sources(connection):
        requested = centers.pop(source.id, set())
        if source.status in (RecordStatus.succeeded, RecordStatus.filled_by_another):
            requested.add(default)
        for center in sorted(requested):
            keys[source.id, center] = _insert_sum(connection, source, center, default)
    if centers:
        raise ValueError(f"Missing distributed source for molecular maps: {min(centers)}")

    if restore_maps:
        # Preserve map IDs, statuses, code tags, ranks and all comparison and file links.
        connection.execute("CREATE INDEX temp.saved_mol_ids ON saved_mol_esp_srf(id)")
        rows = connection.execute("""
            SELECT id, distributed_multipoles_id, expansion_center FROM temp.saved_mol_esp_srf
            WHERE distributed_multipoles_id IS NOT NULL
        """).fetchall()
        connection.executemany("UPDATE temp.saved_mol_esp_srf SET molecular_multipoles_id=? WHERE id=?",
                               ((keys[key, tuple(json.loads(center))], row_id) for row_id, key, center in rows))
        connection.execute("""
            INSERT INTO mol_esp_srf (status,timestamp,side_result_from,id,code_tag,surface_id,
                                     rank_mask,molecular_multipoles_id,expansion_center,series)
            SELECT status,timestamp,side_result_from,id,code_tag,surface_id,
                   rank_mask,molecular_multipoles_id,expansion_center,0 FROM temp.saved_mol_esp_srf
        """)
        connection.execute("DROP TABLE temp.saved_mol_esp_srf")
