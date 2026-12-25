#!/usr/bin/env python3

from . import *
from server_external.client.main import main as main_internal

from util.util import check_dir_exists
from .wrapper import add_client_args

def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]

    description="Start worker that will communicate with central database until there are no jobs to distribute"
    prog=None
    epilog=None
    parser = argparse.ArgumentParser(description=description, prog=prog, epilog=epilog, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser=add_client_args(parser, require_config=True)
    parser.add_argument(
        "--property", "-p", dest="property_chain", nargs="+", required=True,
        help="One property or a chain. Use part for automatic stockholder follow-ups, part_nokld for the native fit alone. For surface maps, e.g. "
             "-p isosurf esprho espdmp MOL_ESP_SRF espcmp MOL_vs_DNS_ESP_SRF. Append kld to use the ESP integration grid.",
    )
    parser.add_argument("--evaluation-grid", help="Use lisa_default or a registered qcp_dens grid hash for follow-ups")
    parser.add_argument("--record-id", help="Claim only this pending job")
    parser.add_argument("--keep-workdir", action="store_true",
                        help="Keep each worker's directory under --target_dir after upload")
    adar=parser.add_argument

    adar(
        "--num_threads", "-n", type=int, default=1, help="Number of threads to use"
    )
    adar(
        "--memory", "-mem", type=float, help="Memory per worker in GiB. Horton and KLD enforce an explicit limit."
    )
    adar(
        '--target_dir', type=str, help='where to save file', default=os.getcwd()
    )
    adar(
        '--test', action='store_true', help='Raise terminating error if error encountered during production'
    )

    # Somewhat legacy
    adar(
        "--maxiter", "-m", type=int, default=150, help="Maximum number of SCF iterations"
    )
    adar(
        "--delay", "-d", type=float, default=60, help="Ping frequency in seconds"
    )
    adar(
        '--do_lisa', action='store_true', help='run lisa job'
    )
    adar(
        '--fchk_link', type=str, help='file where fchk_files are stored',
    )
    adar(
        '--method' , type=str
    )
    adar(
        '--basis',   type=str
    )
    
    args = parser.parse_args(argv)

    target_dir=args.target_dir
    do_test=args.test
    num_threads=args.num_threads
    memory=args.memory
    max_iter=args.maxiter
    delay=args.delay

    # filter by property and specs
    method      = args.method
    basis       = args.basis

    check_dir_exists(target_dir)

    prop_chain = args.property_chain
    automatic = prop_chain == ["part"]
    if 'part_nokld' in prop_chain:
        if len(prop_chain) != 1:
            parser.error('part_nokld must be requested on its own')
        prop_chain = ['part']
    elif automatic:
        prop_chain = ['part', 'kld']

    main_internal(
        args.config,
        num_threads, memory,
        max_iter, delay, target_dir=target_dir, do_test=do_test,
        property_chain=prop_chain, automatic=automatic, evaluation_grid=args.evaluation_grid, method=method, record_id=args.record_id, keep_workdir=args.keep_workdir
    )
if __name__ == "__main__":
    main()
