"""Report SQLite table and file sizes from a running server or a local copy."""

import argparse
import json
from pathlib import Path
import sqlite3

import requests

from .wrapper import existing_directory, server_address, server_communication
from util.storage_info import storage_report


def human_size(value):
    # Keep small records legible beside multi-gigabyte archives.
    if value is None:
        return "-"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            return f"{value:.2f} {unit}" if unit != "B" or value % 1 else f"{value:.0f} B"
        value /= 1024


def print_sizes(rows, *, source=None):
    # The last column explains allocation overhead or unavailable measurements.
    width = max([len(row["name"]) for row in rows] + [5])
    labels = {None: ("Rows", "Indexes"), "recorded": ("Refs", "Unknown"), "disk": ("Files", "Unavailable")}
    count_label, extra_label = labels[source]
    allocation = f" {'Allocated':>12}" if source == "disk" else ""
    print(f"{'Table':<{width}} {count_label:>9} {'Total':>12} {'Average':>12} {'Maximum':>12} {extra_label:>12}{allocation}")
    for row in rows:
        sizes = row[source] if source else row
        count = sizes["instances"]
        if source == "recorded":
            extra = row["references"] - count
            count = row["references"]
        elif source == "disk":
            extra = row["unavailable"]
            allocation = f" {human_size(sizes['allocated_bytes']):>12}"
        else:
            extra = human_size(row["index_bytes"])
        values = (human_size(sizes[key]) for key in ("total_bytes", "average_bytes", "max_bytes"))
        print(f"{row['name']:<{width}} {count:>9,} " + " ".join(f"{size:>12}" for size in values) + f" {extra:>12}{allocation}")


def print_report(report):
    # Table totals include indexes. Row statistics describe only the SQLite record payload.
    db, files = report["database"], report["files"]
    print(f"SQLite database {human_size(db['total_bytes'])}    Indexes {human_size(db['index_bytes'])}"
          f"    Free pages {human_size(db['free_bytes'])}")
    if db["file_bytes"] != db["total_bytes"]:
        print(f"Warning: main file size ({human_size(db['file_bytes'])}) differs from the SQLite snapshot."
              " Check for a WAL or an inconsistent copy.")
    print("Totals include indexes and page overhead. Average and maximum are per row.")
    print_sizes(db["tables"])

    # Recorded file sizes remain useful when only a copy of the database is available.
    tables = files["tables"]
    total = sum(row["recorded"]["total_bytes"] for row in tables)
    print(f"\nRecorded files {human_size(total)} across references, including shared files")
    print_sizes(tables, source="recorded")
    disk = files["disk"]
    if disk is None:
        print("\nDisk sizes not checked. Supply --storage-root or query the server with -c.")
        return
    print(f"\nOn disk {human_size(disk['total_bytes'])} across {disk['instances']:,} distinct files"
          f"    Allocated {human_size(disk['allocated_bytes'])}")
    print("Shared files count once per table and once in the overall total.")
    print_sizes(tables, source="disk")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="qcp_api storage_info", description=__doc__)
    target = server_communication(parser)
    target.add_argument("--file", "-f", type=Path, help="Local SQLite database to read without a server")
    parser.add_argument("--storage-root", type=existing_directory, help="Storage directory for an offline copy")
    parser.add_argument("--json", action="store_true", help="Return machine-readable sizes in bytes")
    args = parser.parse_args(argv)
    if args.storage_root and not args.file:
        parser.error("--storage-root requires --file")

    # A running server uses only its own configured paths.
    try:
        if args.file:
            report = storage_report(args.file, args.storage_root, relocate=True)
        else:
            address = server_address(parser, args)
            response = requests.get(f"{address}/storage_info", timeout=300)
            if response.status_code != 200:
                parser.exit(1, f"Storage request failed ({response.status_code}). {response.text}\n")
            report = response.json()
    except (sqlite3.Error, OSError, ValueError, requests.RequestException) as error:
        parser.exit(1, f"Could not inspect storage. {error}\n")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_report(report)
