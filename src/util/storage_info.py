"""Read SQLite page statistics and measure files referenced by qcpAPI."""

from collections import defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3
import stat


# Rowid tables store records on leaves. WITHOUT ROWID tables also store
# records on internal pages. Overflow pages contribute bytes but no rows.
TABLE_USAGE = """
    WITH pages AS (
        SELECT name, sum(pgsize) allocated, sum(payload) payload,
               max(mx_payload) largest, sum(ncell) cells,
               sum(ncell) FILTER (WHERE pagetype = 'leaf') leaves
        FROM dbstat GROUP BY name
    )
    SELECT s.tbl_name AS name, sum(p.allocated) AS total_bytes,
           sum(CASE WHEN s.type='index' THEN p.allocated ELSE 0 END) AS index_bytes,
           max(p.payload) FILTER (WHERE s.type='table') AS payload_bytes,
           max(p.largest) FILTER (WHERE s.type='table') AS max_bytes,
           max(CASE WHEN t.wr THEN p.cells ELSE p.leaves END)
               FILTER (WHERE s.type='table') AS instances
    FROM pages p JOIN sqlite_schema s ON s.name=p.name
    JOIN pragma_table_list t ON t.schema='main' AND t.name=s.tbl_name
    WHERE s.type IN ('table','index') AND s.tbl_name NOT GLOB 'sqlite_*'
    GROUP BY s.tbl_name ORDER BY total_bytes DESC, s.tbl_name
"""

# Discover file models from the database, including tables from older releases.
FILE_TABLES = """
    SELECT s.name FROM sqlite_schema s JOIN pragma_table_info(s.name) c
    WHERE s.type='table' AND c.name IN
        ('path_to_container','path_in_container','file_name','size','size_unit')
    GROUP BY s.name HAVING count(*)=5
"""
UNITS = {unit: 1024 ** power for power, unit in enumerate(("B", "KB", "MB", "GB", "TB"))}


def database_usage(db):
    # Page totals include metadata and reusable pages outside application tables.
    page_size, pages, free = db.execute(
        "SELECT page_size, page_count, freelist_count FROM pragma_page_size, pragma_page_count, pragma_freelist_count"
    ).fetchone()
    tables = [dict(row) for row in db.execute(TABLE_USAGE)]
    for row in tables:
        count = row["instances"]
        row["average_bytes"] = row["payload_bytes"] / count if count else None
        if not count:
            row["max_bytes"] = None
    return dict(total_bytes=pages * page_size, free_bytes=free * page_size,
                index_bytes=sum(row["index_bytes"] for row in tables), tables=tables)


def size_stats(sizes):
    # A missing measurement is different from a zero-byte file.
    total = sum(sizes)
    return dict(instances=len(sizes), total_bytes=total, max_bytes=max(sizes, default=None),
                average_bytes=total / len(sizes) if sizes else None)


def file_records(db, include_paths):
    # Keep only path components needed after the SQLite snapshot is closed.
    for name, in db.execute(FILE_TABLES):
        table = '"' + name.replace('"', '""') + '"'
        columns = "size, size_unit"
        if include_paths:
            columns += ", path_to_container, path_in_container, file_name"
        sizes, paths = [], defaultdict(list)
        count = 0
        for size, unit, *path in db.execute(f"SELECT {columns} FROM {table} NOT INDEXED"):
            count += 1
            scale = UNITS.get((unit or "").upper())
            if size is not None and scale:
                sizes.append(round(size * scale))
            if include_paths:
                container, directory, filename = path
                paths[container, directory].append(filename)
        yield dict(name=name, references=count, recorded=size_stats(sizes)), paths


def disk_file(root, path):
    # Never include symlink targets outside the configured storage directory.
    try:
        path = path.resolve(strict=True)
        if path.is_relative_to(root):
            info = path.stat()
            if stat.S_ISREG(info.st_mode):
                allocated = info.st_blocks * 512 if hasattr(info, "st_blocks") else None
                return (info.st_dev, info.st_ino), (info.st_size, allocated)
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def disk_stats(files):
    # File lengths describe the stored archives. Allocation also reflects block rounding and sparse files.
    stats = size_stats([size for size, _ in files.values()])
    blocks = [size for _, size in files.values() if size is not None]
    stats["allocated_bytes"] = sum(blocks) if len(blocks) == len(files) else None
    return stats


def measure_files(root, paths, relocate):
    # An offline copy may have a different root. Group names to avoid repeating long paths in memory.
    files = {}
    unavailable = 0
    for (container, directory), names in paths.items():
        base = root if relocate else Path.home() / container
        folder = base / directory
        for name in names:
            measured = disk_file(root, folder / name)
            if measured is None:
                unavailable += 1
                continue
            identity, sizes = measured
            files[identity] = sizes
    return files, unavailable


def file_usage(records, root, relocate):
    # Count shared archives once per table, then once across the entire database.
    tables, unique = [], {}
    for row, paths in records:
        if root is not None:
            files, unavailable = measure_files(root, paths, relocate)
            unique.update(files)
            row.update(disk=disk_stats(files), unavailable=unavailable)
            paths.clear()
        tables.append(row)

    # Preserve recorded sizes even on a machine without the original storage.
    sort_key = "disk" if root is not None else "recorded"
    tables.sort(key=lambda row: -row[sort_key]["total_bytes"])
    return dict(tables=tables, disk=disk_stats(unique) if root is not None else None)


def storage_report(database, storage_root=None, *, relocate=False):
    # Use one read-only snapshot. Release the database before filesystem I/O.
    database = Path(database).resolve(strict=True)
    root = Path(storage_root).resolve(strict=True) if storage_root is not None else None
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        usage = database_usage(db)
        usage["file_bytes"] = database.stat().st_size
        records = list(file_records(db, root is not None))

    return dict(database=usage, files=file_usage(records, root, relocate))
