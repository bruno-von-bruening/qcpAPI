#!/usr/bin/env python

import argparse
from argparse import Namespace
import os
import shutil
import sys
from typing import List
from warnings import warn

from util.import_helper import val_call
from server_external.launch_server import main as main_internal, make_auto_config_file, DEFAULT_CONFIG_FILE
from util.config import DEFAULT_SERVER_THREADS

from .wrapper import add_client_args, process_argv

@val_call
@process_argv
def main(argv:List[str]|Namespace):
    par = argparse.ArgumentParser(
        description="Start the QCP API server.",
        epilog=(
            "Run without options to generate an example config.yaml in the current directory.\n\n"
            "Examples\n"
            "  qcp_api RUN                 Generate an example configuration\n"
            "  qcp_api RUN --edit          Generate and open it in your editor\n"
            "  qcp_api RUN -c config.yaml   Start the server with the edited configuration"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    par=add_client_args(par, allow_address=False)

    adar=par.add_argument
    adar("--max-threads", "--num_threads", "-n", type=int,
         help=f"Override max_threads for the server request pool (default {DEFAULT_SERVER_THREADS})")
    adar(
        '--edit','-e', action='store_true', help=f"Edit the config file with the default editor (if --config is not provided, will edit the auto-generated config file)", default=False
    )
    adar(
        '--run','-r', action='store_true', help=f"If edit is provided then run the server after editing", default=False
    )
    
    # Parse arguments
    args=par.parse_args(argv)
    if args.max_threads is not None and args.max_threads < 1:
        par.error("--max-threads must be positive")
    config_file = args.config
    edit=args.edit
    do_run=args.run

    def my_exit(msg):
        print(msg)
        sys.exit(1)
    if not edit and do_run: my_exit(f"Run flag is only to be provided if edit flag is set to!")

    if config_file is not None:
        if os.path.realpath(config_file)==os.path.realpath(DEFAULT_CONFIG_FILE):
            my_exit(f"Your config file has the automatic name. Please change the name so it is not overwritten: {DEFAULT_CONFIG_FILE}")
        assert os.path.isfile(config_file), f"Not a file {config_file}"
    else:
        config_file=make_auto_config_file(host='0.0.0.0', port=None)
        if edit:
            from subprocess import call
            EDITOR = os.environ.get('EDITOR',None)
            if not EDITOR:
                EDITOR='vim'
                warn(f"No default editor found in environment variable $EDITOR. Defaulting to {EDITOR}.")
            call([EDITOR, config_file])
        config_name='config.yaml'
        if os.path.isfile(config_name):
            my_exit(f"File with name {config_name} exists. Dumping info under {config_file}")
        else:
            shutil.move(config_file, config_name)
            config_file=config_name
        if not do_run:
            my_exit(f"No config file provided. Created a template config file at {config_file}. Please edit it and run again.")

    def reload_server(database):
        # Re-import the installed packages after shutdown, preserving the launcher PID.
        command = [sys.executable, "-m", "qcpAPI", "run", "-c", config_file]
        if args.max_threads is not None:
            command.extend(["--max-threads", str(args.max_threads)])
        environment = dict(os.environ, QCPAPI_RESTART_DATABASE=os.path.realpath(database))
        sys.stdout.flush()
        sys.stderr.flush()
        os.execve(sys.executable, command, environment)

    # A launcher checks for a free port, while clients expect a running server.
    from util.config import load_server_config
    from util.http_util import check_address
    from util.server_communication import normalize_address
    try:
        check_address(normalize_address(load_server_config(config_file).address), negate=True)
    except ValueError as error:
        par.error(str(error))
    main_internal(config_file, max_threads=args.max_threads, on_restart=reload_server)

if __name__=='__main__':
    main()



