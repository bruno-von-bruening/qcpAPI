#!/usr/bin/env python3

import argparse
from server_external.client.main import main as main_internal
from server_external.client.density import DENSITY_EVAL

from util.config import ClientOptions, SurfaceOutput, load_worker_config
from .wrapper import add_client_args, existing_directory, server_address
from .server_operations import filter_param
from orm_import.database_declaration import ElectrostaticPartitioning
from orm_import.utils import get_job_for_tag


SURFACE_WORKFLOWS = {
    "esp_cmp": ["isosurf", "espdmp", "espcmp"],
    "eval_mupo_esp": ["isosurf", "espdmp", "MOL_ESP_SRF", "espcmp", "MOL_vs_DNS_ESP_SRF"],
}


def expand_surface_workflow(parser, args):
    # These shortcuts select meshes. Individual table aliases still select job IDs.
    name = args.property_chain[0].lower()
    if name not in SURFACE_WORKFLOWS:
        return
    if len(args.property_chain) != 1:
        parser.error(f"Use {name} on its own")
    if not args.record_ids:
        parser.error(f"Select --surface-id ID [ID ...] or --surface-id all for {name}")
    args.property_chain = SURFACE_WORKFLOWS[name].copy()
    if name == "eval_mupo_esp":
        # This workflow exchanges trial maps through scratch only, regardless of YAML defaults.
        if args.store_map:
            parser.error("eval_mupo_esp stores statistics only. Use individual table commands to store maps.")
        args.store_map = False


def lead_selection(parser, prop_chain, raw_filters, method):
    # A density group spans three tables. Select it by wave function ID.
    if prop_chain == [DENSITY_EVAL]:
        if raw_filters or method:
            parser.error("Use --record-id with density_eval to select wave functions")
        return prop_chain, False, {}

    # Keep family restrictions on the lead job, independent of any requested follow-ups.
    fit_only = prop_chain == ["part_nokld"]
    if "part_nokld" in prop_chain and not fit_only:
        parser.error("part_nokld must be requested on its own")
    if fit_only:
        prop_chain = ["part"]
    selection = get_job_for_tag(prop_chain[0])
    lead = selection.model

    # Match the operations syntax for repeated field values.
    filters = {}
    for item in raw_filters:
        field, value = item.split("--", 1)
        if lead is ElectrostaticPartitioning and field == "part_type":
            field = "family"
        if field not in lead.__table__.columns or not value:
            parser.error(f"Invalid {lead.__name__} filter {item}")
        filters.setdefault(field, []).append(value)

    # Normalize partitioning aliases before requesting automatic follow-ups.
    selection.validate_method(method)
    automatic = lead is ElectrostaticPartitioning and len(prop_chain) == 1 and not fit_only
    if lead is ElectrostaticPartitioning:
        prop_chain = ["part", "kld"] if automatic else ["part", *prop_chain[1:]]
    return prop_chain, automatic, selection.apply_filters(filters)


def client_config(parser, args, defaults):
    # Only explicit CLI values override the file, including negative boolean switches.
    values = {key: value for key, value in vars(args).items() if value is not None}
    options = {key: values[key] for key in ClientOptions.model_fields if key in values}
    options["output"] = {key: values[key] for key in SurfaceOutput.model_fields if key in values}
    config = load_worker_config(args.config, defaults=defaults, overrides={"client": options})

    # Check the combined values, since one of the limits can come from the file.
    if config.client.num_subworkers > config.client.batch_size:
        parser.error("Expected 1 <= --num-subworkers <= --batch-size <= 100")
    return config


def client_parser():
    parser = argparse.ArgumentParser(description="Process jobs until the selected queue is empty.")
    parser = add_client_args(parser, require_config=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--resume-batch", help="Submit the completed results in an interrupted upload queue")
    action.add_argument("--property", "-p", dest="property_chain", nargs="+",
        help="Use eval_mupo_esp to compare distributed and molecular ESPs with density ESPs and keep statistics only. "
             "Use density_eval to share samples across queued fits, DMP, KLD and grid ESP maps. Use part for automatic follow-ups, stockholder to exclude GDMA, part_nokld for the native fit alone. For surface maps, e.g. "
             "-p isosurf esprho espdmp MOL_ESP_SRF espcmp MOL_vs_DNS_ESP_SRF. Append kld to use the ESP integration grid.",
    )
    parser.add_argument("--evaluation-grid", help="Use lisa_default or a registered qcp_dens grid hash for follow-ups")
    parser.add_argument("--filters", nargs="+", type=filter_param, default=[], metavar="FIELD__VALUE",
                        help="Restrict the first table, e.g. --filters part_type__stockholder")
    parser.add_argument("--record-id", "--surface-id", nargs="+", dest="record_ids",
                        help="Select IDs in the first table. For esp_cmp and eval_mupo_esp use mesh IDs or all completed meshes")
    parser.add_argument("--batch-size", type=int, help="Maximum jobs per claim and upload (default 1)")
    parser.add_argument("--store-map", action=argparse.BooleanOptionalAction,
                        help="Keep portable multipole and difference maps alongside their statistics.")
    parser.add_argument("--store-surface-density", action=argparse.BooleanOptionalAction,
                        help="Include the density at each vertex in the permanent mesh.")
    parser.add_argument("--num-subworkers", "--subworkers", type=int,
                        help="Local processes per batch. Threads and memory are per process")
    parser.add_argument("--keep-workdir", action=argparse.BooleanOptionalAction,
                        help="Keep each worker's directory under --scratch-dir after upload")
    parser.add_argument("--num_threads", "--num-threads", "-n", type=int, help="Threads per worker")
    parser.add_argument("--memory", "-mem", dest="memory_GB", type=float, help="Memory per worker in GiB")
    parser.add_argument("--scratch-dir", "--scratch_dir", type=existing_directory,
                        help="Existing local directory for job files, cached inputs and pending uploads")
    parser.add_argument("--test", action=argparse.BooleanOptionalAction, help="Stop on production errors")
    parser.add_argument("--maxiter", "-m", dest="max_iter", type=int, help="Maximum number of SCF iterations")
    parser.add_argument("--delay", "-d", type=float, help="Ping frequency in seconds")
    parser.add_argument("--method")
    parser.add_argument("--basis")
    parser.add_argument("--do_lisa", action="store_true")
    parser.add_argument("--fchk_link")
    return parser


def main(argv=None):
    parser = client_parser()
    args = parser.parse_args(argv)

    # A retry submits saved files without rerunning scientific workers.
    if args.resume_batch:
        from server_external.client.push_results.batch import UploadQueue
        return UploadQueue(args.resume_batch).flush(server_address(parser, args))

    # Resolve the selected workflow separately from configurable resource limits.
    defaults = expand_surface_workflow(parser, args)
    if args.record_ids and "all" in args.record_ids and args.record_ids != ["all"]:
        parser.error("Use explicit IDs or all")
    try:
        chain, automatic, filters = lead_selection(parser, args.property_chain, args.filters, args.method)
        config = client_config(parser, args, defaults)
    except ValueError as error:
        parser.error(str(error))

    main_internal(config, property_chain=chain, method=args.method, record_ids=args.record_ids,
                  automatic=automatic, evaluation_grid=args.evaluation_grid, filters=filters)


if __name__ == "__main__":
    main()
