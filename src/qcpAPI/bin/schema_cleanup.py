"""Compatibility command for updating an offline SQLite database."""

from argparse import ArgumentParser
from pathlib import Path
import sqlite3

from orm_import.schema_cleanup import cleanup_database


def update_file(parser, database, apply, *, force=False):
    # A preview uses a read-only connection. Applying rechecks the plan under a write lock.
    try:
        for change in cleanup_database(database, apply=apply, force=force):
            print(change)
    except (sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Schema cleanup blocked. {error}\n")
    print("Schema verified and Meta is current." if apply else "Preview only. Use --apply to update the database.")


def main(argv=None):
    parser = ArgumentParser(
        prog="qcp_api schema_cleanup",
        description="Preview or apply schema updates to empty tables in an offline qcpAPI SQLite database.",
    )
    parser.add_argument("database", type=Path, help="Existing SQLite database file")
    parser.add_argument("--apply", action="store_true", help="Apply the changes and update database metadata")
    args = parser.parse_args(argv)
    update_file(parser, args.database, args.apply)
