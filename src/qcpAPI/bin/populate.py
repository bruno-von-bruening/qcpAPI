#!/usr/bin/env python

from argparse import ArgumentParser, Namespace
from textwrap import indent
from typing import List

from util.import_helper import val_call

from orm_import.utils import get_job_for_tag
from server_external.populate.examples import population_example

from .wrapper import add_client_args, process_argv, process_client_args



@val_call
@process_argv
def main(argv:List[str]|Namespace):
    description='Populate one or more qcpAPI tables in the given order'
    par=ArgumentParser(description=description)

    par=add_client_args(par, allow_address=False)
    add=par.add_argument

    add('--property', '-p', nargs='+', action='extend', required=True, help='Table names or aliases, parents first')
    add('--files','-f', type=str, nargs='+', help='YAML or JSON file containing the population inputs', default=[])
    add('--example', action='store_true', help='Print editable YAML for the selected tables and exit')
    add('--preview', action='store_true', help='Show population and reuse counts without saving changes')
    add('--method','-m', type=str, default=None ,help='Method to use')
    add('--basis','-b', type=str, default=None,help='Basis to use')
    add('--force', action='store_true', help='Distinguish both producer tags and Horton extra settings')
    add('--force-code', action='store_true', help='Distinguish producer tags when reusing jobs')
    add('--force-settings', action='store_true', help='Distinguish Horton solver and lmax when reusing fits')
    add('--test', action='store_true',help='test (less than 50 entries)')

    args=par.parse_args(argv)
    # Resolve all aliases before connecting. Keep the existing single-table YAML format.
    try:
        models = [get_job_for_tag(name).model for name in args.property]
        if args.example:
            examples = [population_example(model) for model in models]
            if len(examples) == 1:
                print(examples[0], end="")
            else:
                for name, example in zip(args.property, examples):
                    print(f"{name.lower()}:\n{indent(example, '  ')}")
            return
    except ValueError as error:
        par.error(str(error))

    # Submission needs a configured server and workers.
    if not args.config:
        par.error('--config is required to submit records')

    address, config_file = process_client_args(args, par)

    # Job records select their producers after parsing the input files.
    from util.dependency_envo import check_dependencies
    for model in models:
        if not hasattr(model, "job_key"):
            check_dependencies(args.config, model=model)

    from server_external.populate.main import main as main_internal
    main_internal(args.files, address, config_file, args.property, args.method, args.basis,
                  do_test=args.test, force=args.force, force_code=args.force_code, force_settings=args.force_settings,
                  preview=args.preview)

if __name__ == "__main__":
    main()


