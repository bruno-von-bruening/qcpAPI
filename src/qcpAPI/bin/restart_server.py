"""Send a restart request to a running qcpAPI server."""

from argparse import ArgumentParser
from http import HTTPStatus

import requests

from .wrapper import server_config_address


def main_restart(server_address: str, *, reset_workers=False):
    # Send the POST directly so a successful response acknowledges the request.
    if "://" not in server_address:
        server_address = f"http://{server_address}"
    url = f"{server_address.rstrip('/')}/restart_server"
    try:
        params = {"reset_workers": True} if reset_workers else None
        response = requests.post(url, params=params, timeout=6)
    except requests.RequestException as error:
        raise RuntimeError(f"Could not request restart at {server_address}. {error}") from error

    if response.status_code != HTTPStatus.OK:
        raise RuntimeError(f"Restart request to {server_address} failed ({response.status_code}). {response.text}")
    print(f"Restart requested at {server_address}.")


def main(argv=None):
    # Require either a remote address or a server configuration file.
    parser = ArgumentParser(prog="qcp_api restart", description="Request a graceful qcpAPI server restart")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--address", "-a", help="Address of the running server")
    target.add_argument("--config", "-c", help="Server YAML configuration file")
    parser.add_argument("--reset-workers", action="store_true",
                        help="Invalidate all claims and requeue running jobs. Stop the workers first.")
    args = parser.parse_args(argv)

    # A wildcard bind address in a local config must be reached through loopback.
    try:
        main_restart(server_config_address(args.config) if args.config else args.address,
                     reset_workers=args.reset_workers)
    except (RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
