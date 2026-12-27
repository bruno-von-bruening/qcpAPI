import os
import sys
from argparse import ArgumentParser, ArgumentTypeError, Namespace


def existing_directory(path: str) -> str:
    # Reject invalid paths before connecting to the server or spawning workers.
    if not os.path.isdir(path):
        raise ArgumentTypeError(f"Expected an existing directory, got {path!r}")
    return path


def process_argv(func):
    """Decorator: pre‑process argv so that --property is mapped to a unique tag."""
    def wrapper(argv=None, *args, **kwargs):
        
        # Default take arguments from sys.argv
        argv = argv if argv is not None else sys.argv[1:]

        # Work on a copy so caller's list is untouched
        new_argv = list(argv)
            


        return func(new_argv, *args, **kwargs)
    return wrapper

def server_communication(parser):
    # All online commands require one explicit target. Schema updates also allow an offline file.
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--address", "-a", metavar="HOST:PORT", help="Server address with an explicit port")
    target.add_argument("--config", "-c", help="YAML configuration containing host and port")
    return target


def add_client_args(par: ArgumentParser, require_config: bool = False, *, allow_address: bool = True):
    # Worker commands need local configuration in addition to the server address.
    if allow_address and not require_config:
        server_communication(par)
    else:
        par.add_argument("--config", "-c", required=require_config, help="YAML configuration file")
    return par


def server_address(parser, args):
    from util.server_communication import check_server, normalize_address

    # Resolve and validate the endpoint before sending even a read-only request.
    try:
        if args.config:
            from util.config import load_worker_config
            address = load_worker_config(args.config).address
        else:
            address = args.address
        address = normalize_address(address)
    except Exception as error:
        parser.error(str(error))

    # Fast startup check. Normal job requests retain their restart retry policy.
    try:
        check_server(address)
    except ConnectionError as error:
        parser.exit(1, f"{error}\n")
    return address


def add_property_arg(par:ArgumentParser):
    par.add_argument( f"--property", "-p", type=str, help="Which property is of interest", required=True )
    return par
def get_property_args(pre_args:Namespace) -> str:
    return pre_args.property

def process_client_args(args, parser):
    return server_address(parser, args), args.config
