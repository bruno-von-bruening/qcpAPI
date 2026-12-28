"""Manage records through the server without loading the local ORM."""

from argparse import ArgumentParser, ArgumentTypeError, BooleanOptionalAction

import requests

from .wrapper import add_property_arg, server_address, server_communication


OPERATIONS = ("delete", "clean_double", "clean_pending", "reset", "drop_table")


def filter_param(text):
    # The server splits on '--'. Preserve negative values and repeated keys.
    key, separator, value = text.partition("__")
    if not separator or not key.isidentifier() or "--" in value or "__" in value:
        raise ArgumentTypeError(f"Expected FIELD__VALUE, got {text!r}")
    return f"{key}--{value}"


def main(argv=None):
    parser = ArgumentParser(prog="qcp_api operations", description="Manage database records.")
    server_communication(parser)
    add_property_arg(parser)
    parser.add_argument("mode", choices=OPERATIONS)
    parser.add_argument("--force", action="store_true",
                        help="Confirm the operation. Without --force, delete and reset only preview matching records.")
    parser.add_argument("--filters", nargs="+", type=filter_param, metavar="FIELD__VALUE")
    parser.add_argument("--cascade", action=BooleanOptionalAction, default=True,
                        help="Include dependent rows when deleting (default).")
    args = parser.parse_args(argv)
    if not args.property.isidentifier():
        parser.error("Expected a table name or property alias")

    address = server_address(parser, args)
    preview = args.mode == "reset" and not args.force

    # The server resolves table aliases. Send the selection in one request.
    url = f"{address.rstrip('/')}/{args.mode}/{args.property}"
    params = {"force": args.force}
    if args.filters:
        params["filters"] = args.filters
    if args.mode == "delete":
        params["cascade"] = args.cascade
    try:
        response = requests.post(url, params=params, timeout=(6, 30 if preview else None))
    except requests.RequestException as error:
        parser.exit(1, f"Could not reach {address}. {error}\n")
    if response.status_code != 200:
        parser.exit(1, f"Request failed ({response.status_code}). {response.text}\n")
    result = response.json() or {}
    message = result.get("message", "Operation completed.")
    print(message)
    # Older servers only report how many rows the cascade matched.
    if args.mode == "delete" and not args.force and "--force" not in message:
        print("Nothing was deleted. Use --force to apply the deletion.")
