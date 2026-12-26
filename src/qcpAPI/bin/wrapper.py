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

def add_client_args(par: ArgumentParser, require_config: bool = False, *, allow_address: bool = True):
    # Offer a server address as an alternative only when the config is optional.
    options = par
    if allow_address and not require_config:
        options = par.add_mutually_exclusive_group()
        options.add_argument("--address", "-a", help="Server address in URL:PORT format")

    # Keep the parsed address available to process_client_args in config-only mode.
    par.set_defaults(address=None)
    options.add_argument("--config", "-c", required=require_config, help="Client YAML configuration file")
    return par


def server_config_address(config_file):
    from util.config import load_server_config

    # Local servers bound to every interface are contacted through loopback.
    config = load_server_config(config_file)
    if config.host is None or config.port is None:
        raise ValueError("The server config must specify host and port")
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(config.host, config.host)
    return f"http://[{host}]:{config.port}" if ":" in host else f"http://{host}:{config.port}"

def add_property_arg(par:ArgumentParser):
    par.add_argument( f"--property", "-p", type=str, help="Which property is of interest", required=True )
    return par
def get_property_args(pre_args:Namespace) -> str:
    return pre_args.property

def process_client_args(
    pre_args:Namespace, require_config=False, server_running=True
) -> tuple[str | None, str | None]:
    from util.config import qcAPI_server_config
    from util.http_util import check_address
    if require_config:
        conf=qcAPI_server_config(pre_args.config)
        address=conf.address
        check_address(address, negate=not server_running)
        return address, pre_args.config
    else:
        if pre_args.config is not None:
            #from qcp_global_utils.environment.file_handling import load_json_or_yaml
            conf=qcAPI_server_config(pre_args.config)
            address=conf.address
            conf=pre_args.config
        elif pre_args.address is not None:
            address=pre_args.address
            conf=None
        else:
            return pre_args.address,None
        # else: raise Exception(f"Either --config or --address must be provided!") # But should not be possible due to mutually exclusive group

        check_address(address, negate=not server_running)
        return address,conf
