"""Validate a target locally before checking a running qcpAPI server."""

from urllib.parse import urlsplit

import requests


def normalize_address(address):
    # Never infer a port from the scheme.
    url = address if "://" in address else f"http://{address}"
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or not parsed.port
            or parsed.username is not None or parsed.query or parsed.fragment
            or any(char.isspace() for char in url)):
        raise ValueError("Expected a server address with an explicit host and port, e.g. HOST:PORT")
    return url.rstrip("/")


def check_server(address):
    # Probe the root once without following redirects or retrying failed connections.
    try:
        response = requests.get(address, timeout=2, allow_redirects=False)
    except requests.RequestException as error:
        raise ConnectionError(f"Could not reach {address} ({type(error).__name__}).") from error
    if response.status_code != 200:
        raise ConnectionError(f"Server check at {address} returned HTTP {response.status_code}.")
