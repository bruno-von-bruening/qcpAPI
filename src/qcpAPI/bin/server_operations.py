"""Manage records through the server without loading the local ORM."""

from argparse import ArgumentParser, ArgumentTypeError, BooleanOptionalAction

import requests

from .wrapper import add_client_args, add_property_arg, server_config_address


OPERATIONS = ("delete", "clean_double", "clean_pending", "reset", "drop_table")
LOCAL_SERVER = "http://127.0.0.1:8000"


def filter_param(text):
    # The server splits on '--'. Preserve negative values and repeated keys.
    key, separator, value = text.partition("__")
    if not separator or not key.isidentifier() or "--" in value or "__" in value:
        raise ArgumentTypeError(f"Expected FIELD__VALUE, got {text!r}")
    return f"{key}--{value}"


def main(argv=None):
    parser = ArgumentParser(prog="qcp_api operations", description="Manage database records.",
                            epilog=f"Reset previews default to {LOCAL_SERVER}. Specify a target to apply changes.")
    add_client_args(parser)
    add_property_arg(parser)
    parser.add_argument("mode", choices=OPERATIONS)
    parser.add_argument("--force", action="store_true",
                        help="Confirm the operation. Without --force, reset only counts matching records.")
    parser.add_argument("--filters", nargs="+", type=filter_param, metavar="FIELD__VALUE")
    parser.add_argument("--cascade", action=BooleanOptionalAction, default=True,
                        help="Include dependent rows when deleting (default).")
    args = parser.parse_args(argv)
    if not args.property.isidentifier():
        parser.error("Expected a table name or property alias")

    # Only a read-only reset preview may assume the local server.
    address = server_config_address(args.config) if args.config else args.address
    preview = args.mode == "reset" and not args.force
    if address is None:
        if not preview:
            parser.error("Specify --address or --config")
        address = LOCAL_SERVER
    if "://" not in address:
        address = f"http://{address}"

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
    print(result.get("message", "Operation completed."))
