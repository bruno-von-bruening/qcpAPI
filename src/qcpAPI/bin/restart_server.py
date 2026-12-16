"""Send a restart request to a running qcpAPI server."""

from argparse import ArgumentParser
from http import HTTPStatus

import requests

from util.config import load_server_config


def main_restart(server_address: str):
    # Send the POST directly so a successful response acknowledges the request.
    if "://" not in server_address:
        server_address = f"http://{server_address}"
    url = f"{server_address.rstrip('/')}/restart_server"
    try:
        response = requests.post(url, timeout=6)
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
    args = parser.parse_args(argv)

    # A wildcard bind address in a local config must be reached through loopback.
    address = args.address
    if args.config:
        config = load_server_config(args.config)
        if config.host is None or config.port is None:
            parser.error("The server config must specify host and port")
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(config.host, config.host)
        address = f"http://[{host}]:{config.port}" if ":" in host else f"http://{host}:{config.port}"

    try:
        main_restart(address)
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")
