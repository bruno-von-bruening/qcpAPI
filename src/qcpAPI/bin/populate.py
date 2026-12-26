#!/usr/bin/env python

from argparse import ArgumentParser, Namespace
from typing import List

from util.import_helper import val_call

from orm_import.utils import get_job_for_tag
from server_external.populate.examples import population_example

from .wrapper import add_client_args, add_property_arg, process_argv, process_client_args, get_property_args



@val_call
@process_argv
def main(argv:List[str]|Namespace):
    description='Populate a given qcpAPI table with entries'
    par=ArgumentParser(description=description)

    par=add_client_args(par, allow_address=False)
    par=add_property_arg(par)
    add=par.add_argument

    add('--files','-f', type=str, nargs='+', help='YAML or JSON file containing the population inputs', default=[])
    add('--example', action='store_true', help='Print editable YAML for the selected table and exit')
    add('--method','-m', type=str, default=None ,help='Method to use')
    add('--basis','-b', type=str, default=None,help='Basis to use')
    add('--force', action='store_true', help='Allow a new producer version for an existing scientific job')
    add('--test', action='store_true',help='test (less than 50 entries)')

    args=par.parse_args(argv)
    # Use the same property for the example, producer checks and submission.
    try:
        name = get_property_args(args)
        model = get_job_for_tag(name).model
        if args.example:
            example = population_example(model)
            print(example, end="")
            return
    except ValueError as error:
        par.error(str(error))

    # Submission needs a configured server and workers.
    if not args.config:
        par.error('--config is required to submit records')

    # Job records select their producers after parsing the input files.
    if not hasattr(model, "job_key"):
        from util.dependency_envo import check_dependencies
        check_dependencies(args.config, model=model)

    from server_external.populate.main import main as main_internal
    address, config_file=process_client_args(args, require_config=True)
    filenames=args.files
    method=args.method
    basis=args.basis
    do_test=args.test

    main_internal(filenames, address, config_file, name, method, basis, do_test=do_test, force=args.force)

if __name__ == "__main__":
    main()


