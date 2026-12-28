"""Command-line entry point for qcpAPI."""

import argparse
from importlib import import_module
import sys

from . import __version__


COMMANDS = {
    "EXPORT": ("export", "Export or check the qcpAPI Conda environment"),
    "RUN": ("run_server", "Start the QCP API server"),
    "POPULATE": ("populate", "Populate the database with tables"),
    "SPAWN_WORKERS": ("spawn_workers", "Spawn multiple workers for outstanding jobs"),
    "OPERATIONS": ("server_operations", "Manage database records"),
    "SCHEMA_CLEANUP": ("schema_cleanup", "Update empty SQLite tables to the current schema"),
    "SCHEMA_UPDATE": ("schema_update", "Update a SQLite database directly or through a running server"),
    "CLIENT": ("client", "Run a single worker"),
    "PROGRESS_INFO": ("probe_server", "Check the progress of running jobs"),
    "STORAGE_INFO": ("storage_info", "Report SQLite and stored file sizes by table"),
    "RESTART": ("restart_server", "Request a server restart"),
}
COMMAND_ALIASES = {
    "SCHEMA_UPDATE": ["SCHEME_UPDATE", "UPDATE_SCHEME"],
    "PROGRESS_INFO": ["PROBE_SERVER"],
}


def main(argv=None):
    # Parse the command before loading its server or worker dependencies.
    parser = argparse.ArgumentParser(prog="qcp_api", description="Run and manage qcpAPI.",
                                     allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"qcpAPI {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="KEYWORD")
    for keyword, (module, description) in COMMANDS.items():
        command = subparsers.add_parser(keyword, aliases=COMMAND_ALIASES.get(keyword, []),
                                        help=description, add_help=False)
        command.set_defaults(command_module=module)

    # Commands own their argument parsing, including their help output.
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and not argv[0].startswith("-"):
        argv[0] = argv[0].upper()
    options, remaining = parser.parse_known_args(argv)
    if options.command is None:
        if remaining:
            parser.error(f"unrecognized arguments: {' '.join(remaining)}")
        parser.print_help()
        return

    import_module(f"qcpAPI.bin.{options.command_module}").main(remaining)
