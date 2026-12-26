"""Preview or apply a SQLite schema update through a file or running server."""

from argparse import ArgumentParser
from pathlib import Path

import requests

from .schema_cleanup import print_update, update_file
from .wrapper import server_config_address


def main(argv=None):
    # Match the direct-file and server paths while keeping previews read-only.
    parser = ArgumentParser(prog="qcp_api schema_update", description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--file", "-f", type=Path, nargs="+", help="SQLite database file(s) for offline update")
    target.add_argument("--config", "-c", help="Configuration of a running qcpAPI server")
    parser.add_argument("--apply", action="store_true", help="Apply the schema update")
    parser.add_argument("--force", action="store_true", help="Allow supported data migrations with --apply")
    args = parser.parse_args(argv)
    if args.force and not args.apply:
        parser.error("--force requires --apply")

    if args.file:
        for database in args.file:
            print(database)
            update_file(parser, database, args.apply, force=args.force)
        return

    # The server chooses the database and can shut down around the update.
    try:
        address = server_config_address(args.config)
        method = "POST" if args.apply else "GET"
        params = {"force": True} if args.force else None
        response = requests.request(method, f"{address}/schema_update", params=params, timeout=10)
        if not response.ok:
            detail = response.text
            if response.headers.get("content-type", "").startswith("application/json"):
                detail = response.json().get("detail", detail)
            parser.exit(1, f"Schema update request failed ({response.status_code}). {detail}\n")
        result = response.json()
    except (ValueError, requests.RequestException) as error:
        parser.exit(1, f"Could not request schema update. {error}\n")

    print_update(result["changes"], result.get("message"))
