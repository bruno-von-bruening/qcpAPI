"""Monitor one or more job tables on the same server."""

import argparse

from orm_import.utils import get_object_for_tag
from server_external.probe_server import probe_server
from .wrapper import add_client_args, server_address


def progress_table(name):
    # Resolve aliases locally so each row identifies the table the server counts.
    model = get_object_for_tag(name)
    if "status" not in model.__table__.c:
        raise argparse.ArgumentTypeError(f"{model.__name__} has no calculation status")
    return model.__name__


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_args(parser)
    parser.add_argument("--property", "-p", required=True, action="extend", nargs="+", type=progress_table,
                        metavar="TABLE", help="Job tables or aliases, in display order")
    parser.add_argument("--refresh", "-r", type=float, default=1.0,
                        help="Seconds between updates (default 1). Use 0 for a single snapshot.")
    parser.add_argument("--worker_delay", "-d", type=float, default=10.,
                        help="Worker activity window in minutes (default 10)")

    # Accept legacy arguments without advertising unsupported filtering or smoothing.
    parser.add_argument("--b1", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--method", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    tables = list(dict.fromkeys(args.property))
    probe_server(server_address(parser, args), args.worker_delay * 60, args.refresh, tables, args.method)


if __name__ == "__main__":
    main()
