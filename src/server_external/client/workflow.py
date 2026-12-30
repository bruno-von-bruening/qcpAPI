"""Select batches of starting jobs and schedule their dependent calculations."""

from util.http_util import retry_connect
from util.producers import PartitionMethod, Producer, choose_partition_code, partition_method
import json
from collections.abc import Iterator
from pathlib import Path

import requests

from orm_import.database_declaration import (
    DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF, DNS_ESP_SRF, Distributed_Multipoles,
    ElectrostaticPartitioning, ISA_Weights, ISD_SRF, KLD, MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus
from orm_import.utils import get_object_for_tag
from receiver.get_request import get_row
from run_routines.part.run_partitioning import read_horton_manifest
from run_routines.surfaces.workflow import SURFACE_WORKERS
from server_internal.get.get_ext import return_data
from util.code_version import populate_code_tag
from util.evaluation_grid import default_evaluation_grid
from util.job_warnings import capture_job_warnings
from util.util import print_flush

from .job_batch import claim
from .density import DENSITY_EVAL, density_batches
from .registry import ChainRegistry, esp_grid_directory, registry_directory, trim_esp_grids
from .surface_batch import surface_pages
from .util import PROPERTY_WORKERS, worker_commands


# Requested IDs can include completed parents absent from the claims.
JobSelection = tuple[list[return_data], list[str | int] | None, dict[str, str]]


def stockholder_jobs(address, commands, parents, model, size):
    """Request one DMP or KLD evaluation per eligible fit in the current group."""
    # Each fit selects its own follow-ups and evaluation grid.
    grids = {key: grid for key, (_, grid, stages) in parents.items() if model in stages}
    if not grids:
        return

    unique = {grid.grid_hash: grid.model_dump(mode="json") for grid in grids.values()}
    response = retry_connect(requests.post, f"{address}/populate/grid_setup", json={"records": list(unique.values())}, timeout=30)
    response.raise_for_status()

    # Populate jobs only after their grids exist.
    tag = populate_code_tag(address, commands[Producer.DENSITY])
    records = [dict(partitioning_id=key, grid_id=grid.grid_hash, code_tag=tag) for key, grid in grids.items()]
    response = retry_connect(requests.post, f"{address}/populate/{model.__name__}", json={"records": records}, timeout=30)
    response.raise_for_status()
    population = response.json()
    print_flush(population["message"])

    # Existing rows omitted during population may still be pending.
    ids = population["ids"]
    jobs = claim(address, model, size, ids=ids["succeeded"] + ids["omitted"], tag=tag)
    if jobs:
        yield jobs


def claim_surface_kld(registry, surface_id, reference, size=1):
    # Use an explicit reference or all completed density maps on the mesh.
    if reference is None:
        response = get_row(registry.address, DNS_ESP_SRF.__name__, ids="all",
                           filters={"surface_id": surface_id, "status": RecordStatus.succeeded.value})
        references = [DNS_ESP_SRF(**row) for row in json.loads(response["json"])["record"]]
    else:
        references = [reference]
    if not references:
        return

    # One quadrature can serve several fits of the same wave function.
    tag = populate_code_tag(registry.address, registry.commands[Producer.DENSITY])
    by_grid = {row.grid_id: row for row in references if row.eval_type == "grid"}
    for grid_id, row in by_grid.items():
        registry.retain_esp_density(row)
        response = retry_connect(requests.post, f"{registry.address}/populate/KLD",
                                 json={"code_tag": tag, "density_map_id": row.id}, timeout=30)
        response.raise_for_status()
        population = response.json()
        print_flush(population["message"])
        ids = population["ids"]
        keys = ids["succeeded"] + ids["omitted"]
        for start in range(0, len(keys), size):
            jobs = claim(registry.address, KLD, size, ids=keys[start:start + size], tag=tag)
            if jobs:
                yield jobs


def surface_jobs(registry, stages, leads, size):
    """Yield the pending maps and comparisons for the selected meshes."""
    # Several starting maps can share a mesh.
    surfaces = list(dict.fromkeys(row.id if isinstance(row, ISD_SRF) else row.surface_id for row in leads))
    for model in stages:
        if model is KLD:
            if isinstance(leads[0], DNS_ESP_SRF):
                for row in leads:
                    yield from claim_surface_kld(registry, row.surface_id, row, size)
            else:
                for key in surfaces:
                    yield from claim_surface_kld(registry, key, None, size)
            continue

        worker, = PROPERTY_WORKERS[model]
        tag = registry.producer_tags[worker]
        response = retry_connect(requests.post, f"{registry.address}/populate/{model.__name__}", params={"ids": surfaces},
                                 json={"code_tag": tag}, timeout=120)
        response.raise_for_status()
        print_flush(response.json()["message"])

        # One mesh can produce more rank combinations than fit in a block.
        while jobs := claim(registry.address, model, size, surfaces=surfaces, tag=tag):
            yield jobs
            if len(jobs) < size:
                break


def retain_fit(registry, tracker, result, stages, evaluation_grid, keep_workdir):
    """Keep a fit's solution, checkpoint and optional sampled density for its children."""
    # Preserve the solution before cleaning up the fit directory.
    part = result.record
    registry.register_completed(part)
    registry.register(result.sub_entries[ISA_Weights.__name__])
    tracker.archive_exclusions.extend(registry.stage_files(keep_sources=keep_workdir))

    # Cache samples under the grid Horton actually used.
    grid = default_evaluation_grid() if part.method == PartitionMethod.BSISA else grid_setup()
    if density := result.run_data.files.get("density"):
        manifest = read_horton_manifest(Path(tracker.working_dir))
        grid = grid_setup.from_horton_grid(manifest["settings"]["grid"])
        registry.stage_density(part.wave_function_id, grid.grid_hash, Path(density))

    # Apply overrides after caching to prevent reuse on a different grid.
    if evaluation_grid == "lisa_default":
        grid = default_evaluation_grid()
    elif evaluation_grid:
        grid = registry.resolve(grid_setup, evaluation_grid)
    registry.register(grid)
    registry.join_kld = KLD in stages
    return registry, grid, stages


def configure_chain(property_chain, method, config):
    """Validate the requested stage order and resolve the local worker commands."""
    # Resolve aliases before checking for duplicate stages.
    properties = property_chain if isinstance(property_chain, list) else [property_chain]
    if properties == [DENSITY_EVAL]:
        commands = worker_commands(config, [Producer.HORTON, Producer.DENSITY, *PROPERTY_WORKERS[DNS_ESP_SRF]])
        return properties, method, commands

    chain = [get_object_for_tag(prop) for prop in properties]
    if not chain:
        raise ValueError("Provide at least one property.")

    # Surface KLD inherits its quadrature from the density ESP stage.
    join_maps = len(chain) > 1 and chain[0] in SURFACE_WORKERS and all(
        model in SURFACE_WORKERS or model is KLD for model in chain)
    if join_maps and KLD in chain and DNS_ESP_SRF not in chain:
        raise ValueError("Include density_esp before KLD to select its integration grid")
    if join_maps:
        stage_order = {ISD_SRF: 0, DNS_ESP_SRF: 1, MOL_ESP_SRF: 1, DMP_ESP_SRF: 1,
                       MOL_vs_DNS_ESP_SRF: 2, DMP_vs_DNS_ESP_SRF: 2, KLD: 2}
        if len(set(chain)) != len(chain) or chain != sorted(chain, key=stage_order.get):
            raise ValueError("Request each surface stage once in dependency order")
    elif len(chain) > 1 and (chain[0] is not ElectrostaticPartitioning or
            len(set(chain)) != len(chain) or set(chain[1:]) - {KLD, Distributed_Multipoles}):
        raise ValueError("Choose surface stages or part followed by Distributed_Multipoles and/or kld")

    # DMA supplies no stockholder weights.
    if chain[0] is ElectrostaticPartitioning and method and partition_method(method) == PartitionMethod.GDMA:
        chain = chain[:1]

    # Check local worker availability before contacting the server.
    tags = []
    for model in chain:
        workers = PROPERTY_WORKERS.get(model, ())

        # DMA and BS-ISA use CamCASP. ISA, LISA, GISA and MBIS use Horton.
        # Without a method filter the client can claim fits from either producer.
        if model is ElectrostaticPartitioning and method:
            method = partition_method(method)
            workers = (choose_partition_code(method),)
        tags.extend(workers)
    commands = worker_commands(config, tags)

    return chain, method, commands


def selected_ids(address, chain, record_ids, size) -> Iterator[list[str | int] | None]:
    """Page explicit selections or yield None for successive unrestricted claims."""
    if record_ids == ["all"] and len(chain) > 1 and chain[0] is ISD_SRF:
        yield from surface_pages(address, size)
    elif record_ids and record_ids != ["all"]:
        keys = list(dict.fromkeys(record_ids))
        for index in range(0, len(keys), size):
            yield keys[index:index + size]
    else:
        # An empty server response ends unrestricted processing.
        while True:
            yield None


def iter_job_batches(
    address, chain, commands, method, record_ids, size, filters=None,
) -> Iterator[tuple[JobSelection, dict[str, None]]]:
    """Yield claims and warnings until the queue or requested IDs run out."""
    # Resolve each surface producer once per client.
    tags = {}
    for model in chain:
        if model in SURFACE_WORKERS and (len(chain) > 1 or size > 1):
            worker, = PROPERTY_WORKERS[model]
            if worker not in tags:
                tags[worker] = populate_code_tag(address, commands[worker])

    # Skip empty ID pages. Stop only on an empty unrestricted claim.
    claim_method = method if chain[0] is ElectrostaticPartitioning else None
    resume_surfaces = len(chain) > 1 and chain[0] in SURFACE_WORKERS
    for ids in selected_ids(address, chain, record_ids, size):
        with capture_job_warnings() as messages:
            jobs = claim(address, chain[0], size, ids=ids, method=claim_method, filters=filters)
            if not jobs and ids is None:
                return

            # Completed meshes can still have pending maps.
            if jobs or (resume_surfaces and not filters):
                yield (jobs, None if filters else ids, tags), messages


def workflow_batches(chain, method, commands, settings, options, *, record_ids, filters, automatic, evaluation_grid):
    """Yield one block at a time so uploads finish before the next claim."""
    address, size = settings.server_address, options.batch_size
    if chain == [DENSITY_EVAL]:
        if evaluation_grid or filters or method:
            raise ValueError("density_eval uses the grids and methods of queued jobs")
        yield from density_batches(address, commands, settings, size, record_ids, options.keep_workdir)
        return

    # Only sampled quadrature grids can survive across surface batches.
    batches = iter_job_batches(address, chain, commands, method, record_ids, size, filters)
    with esp_grid_directory(settings.scratch_dir, chain) as grids:
        for selection, messages in batches:
            # Keep each registry alive until its last dependent job has uploaded.
            with registry_directory(settings.scratch_dir) as staging:
                group = JobGroup(address, chain, commands, staging, size, automatic=automatic,
                                 evaluation_grid=evaluation_grid, keep_workdir=options.keep_workdir, esp_grids=grids)
                for block in group.blocks(*selection):
                    yield block, group, messages
            trim_esp_grids(grids)


class JobGroup:
    """Track the parents and cached inputs of one batch across tables."""

    def __init__(self, address, chain, commands, staging, size, automatic, evaluation_grid, keep_workdir, esp_grids=None):
        self.chain = chain
        self.size = size
        self.automatic = automatic
        self.evaluation_grid = evaluation_grid
        self.keep_workdir = keep_workdir

        # Index fits by partitioning ID and collect surface leads in order.
        self.parents = {}
        self.leads = []
        self.shared = ChainRegistry(address, staging, commands=commands, join_kld=KLD in chain[1:], esp_grids=esp_grids,
                                    join_maps=chain[0] in SURFACE_WORKERS and (size > 1 or len(chain) > 1))

        # Only trials consumed later in this chain need a scratch map.
        for trial, comparison in ((DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF), (MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF)):
            if comparison in chain:
                self.shared.trial_sources.add(trial)

    def registry_for(self, job):
        # Surface jobs share inputs. Each fit owns a movable checkpoint.
        if self.shared.join_maps:
            return self.shared
        if type(job.record) is not self.chain[0]:
            return self.parents[job.record.partitioning_id][0]

        # Isolate identical checkpoint filenames across concurrent fits.
        directory = self.shared.staging / job.worker_id
        directory.mkdir()
        registry = ChainRegistry(self.shared.address, directory, commands=self.shared.commands)
        registry.keep_density = len(self.chain) > 1
        return registry

    def retain(self, registry, tracker, result):
        # Only successful jobs can supply follow-up inputs.
        row = result.record
        if row.status != RecordStatus.succeeded or len(self.chain) == 1:
            return

        # Link maps locally so comparisons avoid a second download.
        if type(row) in SURFACE_WORKERS:
            if type(row) is self.chain[0]:
                self.leads.append(row)
            for model, path in {**result.files_for_entries, **result.run_data.registry_files}.items():
                registry.retain_map_output(model, row.id, path)
        elif isinstance(row, ElectrostaticPartitioning) and ISA_Weights.__name__ in result.sub_entries:
            # Only automatic BS-ISA adds DMP to the default KLD chain.
            stages = [Distributed_Multipoles, KLD] if self.automatic and row.method == PartitionMethod.BSISA else self.chain[1:]
            self.parents[row.id] = retain_fit(registry, tracker, result, stages, self.evaluation_grid, self.keep_workdir)
        elif isinstance(row, Distributed_Multipoles) and registry.join_kld:
            # Pass any density sampled by DMP to KLD on the same grid.
            tracker.archive_exclusions.extend(registry.stage_files(keep_sources=self.keep_workdir))
            if density := result.run_data.files.get("density"):
                registry.stage_density(row.wave_function_id, row.grid_id, Path(density))

    def blocks(self, jobs, ids, tags):
        """Yield one table at a time, starting with the jobs already claimed."""
        # The caller uploads each block before requesting the next.
        self.shared.producer_tags = tags
        if jobs:
            yield jobs
        if len(self.chain) == 1:
            return

        # Recover completed leads that needed no new claim.
        if self.shared.join_maps:
            pending = {job.record.id for job in jobs}
            for key in map(int, ids or ()):
                if key not in pending:
                    row = self.shared.resolve(self.chain[0], key)
                    if row.status == RecordStatus.succeeded:
                        self.leads.append(row)
            if self.leads:
                yield from surface_jobs(self.shared, self.chain[1:], self.leads, self.size)
        else:
            # Run DMP first so KLD can reuse its density.
            for model in (Distributed_Multipoles, KLD):
                yield from stockholder_jobs(self.shared.address, self.shared.commands, self.parents, model, self.size)
