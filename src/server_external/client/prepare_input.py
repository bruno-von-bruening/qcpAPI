from util.http_util import retry_connect
from util.producers import HORTON_METHODS, PartitionMethod, Producer, choose_partition_code
from pathlib import Path
from copy import copy
from tempfile import mkdtemp
from shutil import copyfileobj
import tarfile
from .surface_batch import surface_files
from .body import failed_job_result
from util.code_version import populate_code_tag, register_code_version
from util.run_utils import ClientSettings

from . import *
from .registry import ChainRegistry

from .util import DENSITY_COMMANDS, PROPERTY_WORKERS, cd

from run_routines.surfaces.workflow import MAPS, SURFACE_WORKERS, run_surface_job
from run_routines.surfaces.run_espcmp import COMPARISONS, SurfaceTask
from run_routines.wave_function.run_wfn import compute_wave_function
from run_routines.pol.run_pol import compute_polarizability_psi4
from run_routines.part.run_partitioning import exc_partitioning
from run_routines.part.run_partitioning_camcasp import run_camcasp
from util.sql_util import is_record_type

from qcp_objects.objects.properties import geometry

@val_call
def get_geometry(compound:Compound,conformation:Conformation)-> geometry:

    # request_code=f"{serv_adr}/get/Conformation?ids={id}&links=Compound"
    # response=requests.get(request_code)
    # status_code=response.status_code
    # if status_code!=HTTPStatus.OK:
    #     raise Exception(f"Failed to get geometry (request={request_code} status_code={status_code}, error={response.text})")

    # # Get the results out
    # entries=response.json()['json']['entries']
    # assert len(entries)==1, f"Expected one return for id={id} got {len(entries)}"
    # links=response.json()['json']['entries'][0]['Compound']
    # assert len(links)==1, f"Found not one but {len(links)} Compounds for Conformation: {links}"
    # comp=links[0]
    # conf = entries[0]['Conformation']
    # conf = Conformation(**conf).to_dict()
    

    try:

        geom=conformation.to_geometry(charge=compound.charge, multiplicity=compound.multiplicity)
        #geometry(
        #    coordinates     =conformation.coordinates_from_string,
        #    multiplicity    =compound.multiplicity,
        #    atom_types      =conformation.elements_from_string,
        #    charge          =compound.charge,
        #    length_units='BOHR',
        #)
        return geom
    except Exception as ex: raise Exception(f"Could not get geometry into shape! {ex}")


def prepare_wfn_script(
    command, *, compound: Compound, conformation: Conformation, max_iter=None
):
    geom = get_geometry(compound, conformation)
    python_exc, psi4_script = command
    return partial(compute_wave_function, python_exc, psi4_script, geom=geom, max_iter=max_iter)

@val_call
def prepare_molpol_script(command, record:SQLModel, code:Code, conformation, compound, wave_function):
    geom=get_geometry(compound, conformation) # Pass either id or if conf and comp provided get that

    if code.code==Producer.PSI4:
        python_exc, psi4_script=command
        script=compute_polarizability_psi4
        return partial(script, python_exc, psi4_script, wave_function=wave_function, geom=geom, code=code)
    else:
        raise Exception(f"Requested unkown code: {record.code}")

def prepare_part_script(tracker: Tracker, record, registry: ChainRegistry):
    checkpoint = registry.checkpoint(record.wave_function_id, Path(tracker.working_dir))
    producer = choose_partition_code(record.method)
    command = registry.commands[producer]
    if producer == Producer.CAMCASP:
        wfn = registry.resolve(Wave_Function, record.wave_function_id)
        grid = registry.resolve(grid_setup, record.grid_id) if record.grid_id is not None else None
        if record.method == PartitionMethod.BSISA and grid is None:
            grid = grid_setup.from_camcasp_grid()
        return partial(run_camcasp, *command, checkpoint=checkpoint, wfn=wfn, grid=grid)
    python, horton_script = command
    grid = registry.resolve(grid_setup, record.grid_id) if record.grid_id is not None else None
    sampled = registry.sampled_densities.get(registry.density_key)
    return partial(exc_partitioning, python, horton_script, checkpoint=checkpoint, grid=grid,
                   keep_density=registry.keep_density and sampled is None, density_file=sampled)



def prepare_kld_script(tracker: Tracker, record, registry: ChainRegistry):
    from run_routines.kld import run_kld

    # Keep the downloaded checkpoint inspectable, and omit it from the run archive.
    inputs = Path(tracker.working_dir) / "inputs"
    inputs.mkdir(exist_ok=True)
    tracker.archive_exclusions.append(inputs.name)
    partitioning = registry.resolve(ElectrostaticPartitioning, record.partitioning_id)
    if registry.join_maps:
        shared = registry.surface_input(FCHK_File, partitioning.wave_function_id, inputs)
        checkpoint = inputs / shared.name
        checkpoint.hardlink_to(shared)
    else:
        checkpoint = registry.checkpoint(partitioning.wave_function_id, inputs)
    weights = registry.resolve(ISA_Weights, record.partitioning_id)
    grid = registry.resolve(grid_setup, record.grid_id)
    sampled = registry.density_for_kld(partitioning, record.grid_id, inputs)

    # Run with the same registered producer as the queued job.
    command = registry.commands[Producer.DENSITY]
    register_code_version(command, tracker, record)
    return partial(run_kld, tracker, record, checkpoint, weights, grid, command=command, density_file=sampled,
                   method=partitioning.method, save_density=registry.density_key is not None and sampled is None,
                   density_source="density ESP" if registry.join_maps else registry.density_source or (
                       "DMP" if partitioning.method == PartitionMethod.BSISA else "Horton"))


# def must_be_wave_function(v):
#     if not isinstance(v, Wave_Function):
#         raise TypeError(f"Expected Wave_Function instance, got {type(v).__name__}")
#     return v
# def must_be_sqlmodel_instance(v):
#     if not issubclass(type(v), SQLModel):
#         raise TypeError(f"Expected instance of subclass of {SQLModel}, got instance of {type(v)}")
#     return v
# 
# WF = Annotated[Wave_Function, BeforeValidator(must_be_wave_function)]
# sqlmodel_inst = Annotated[, BeforeValidator(must_be_wave_function)]

def density_options(tracker):
    # Replayed trials use the same hardware limits as directly requested maps.
    options = []
    if tracker.num_threads:
        options.extend(["--threads", str(tracker.num_threads)])
    if tracker.memory_GB:
        options.extend(["--memory-limit", str(int(tracker.memory_GB * 1024**3))])
    return tuple(options)


@val_call
def prepare_script(tracker:Tracker, results:return_data, max_iter:int|None, registry) -> Callable:

    serv_adr=tracker.server_address

    UNIQUE_NAME=type(results.record).__name__
    # Decide which function to use and define arguments
    # prod_key='production_data' # Key under which production data is dumped
    # assert prod_key in record.keys(), f"Could not find key \'{prod_key}\' in record keys ({list(record.keys())})"
    # prod_data=record[pod_key]
    # del record[prod_key]

    if is_record_type(results.record, Wave_Function):
        conformation = registry.resolve(Conformation, results.record.conformation_id)
        script = prepare_wfn_script(
            registry.commands[Producer.PSI4],
            compound=registry.resolve(Compound, conformation.compound_id),
            conformation=conformation,
            max_iter=max_iter,
        )
    elif is_record_type(results.record, ElectrostaticPartitioning):
        script = prepare_part_script(tracker, results.record, registry)
    elif isinstance(results.record, Distributed_Multipoles):
        from run_routines.part.run_dmp import prepare_dmp
        return prepare_dmp(tracker, results.record, registry)
    elif UNIQUE_NAME == "KLD":
        return prepare_kld_script(tracker, results.record, registry)
    elif type(results.record) in SURFACE_WORKERS:
        worker, = PROPERTY_WORKERS[type(results.record)]
        command = registry.commands[worker]
        producer = results.sub_entries[Code.__name__]
        # A batch verifies its executable once, then checks each claim against that producer.
        if registry.producer_tags:
            if producer.tag != registry.producer_tags[worker] or results.record.code_tag != producer.tag:
                raise ValueError(f"Unexpected producer for {worker}")
        else:
            register_code_version(command, tracker, results.record, expected=producer)

        # The density dispatcher executes each surface command immediately.
        if worker in DENSITY_COMMANDS:
            command = (*command, DENSITY_COMMANDS[worker], "--execute", *density_options(tracker))
        # Send only this job's rows to the subprocess. Cached NPZ files stay shared on disk.
        registry = copy(registry)
        if registry.join_maps:
            registry.records = {}
            for entry in results.sub_entries.values():
                registry.register(entry)
            registry.downloads = {}

        # A cumulative series shares a single evaluation. Sparse masks use the general worker.
        registry.replay_options = density_options(tracker)
        model = type(results.record)
        if model in COMPARISONS:
            return SurfaceTask(tracker, results.record, command, registry)
        if model in MAPS and results.record.series:
            return SurfaceTask(tracker, results.record, command, registry)
        settings = results.sub_entries.get(grid_setup.__name__)
        return partial(run_surface_job, tracker, results.record, command, registry, settings)
    elif NAME_DISPOL == UNIQUE_NAME:
        script=prepare_dispol_script(registry.commands[Producer.CAMCASP], prod_data, serv_adr)
    elif is_record_type(results.record, Molecular_Polarizability):
        kwargs= {}
        for k in [Compound,Conformation, Wave_Function, Code]:
            try:
                kwargs[k.__name__.lower()]=results.sub_entries[k.__name__]
            except Exception as ex: raise Exception(f"Expected \'{k}\' in provided sub_entries, got: {list(results.sub_entries.keys())}")
        script = prepare_molpol_script(registry.commands[Producer.PSI4], results.record, **kwargs)
    else:
        raise Exception(f"No routine defined for {UNIQUE_NAME}")

    
    if not isinstance(results.record, (Wave_Function, Molecular_Polarizability)):
        register_code_version(script.args[:2], tracker, results.record)
    script=partial(script, tracker, results.record)
    return script

#@val_call
def prepare_dispol_script(
    command, run_data, address
):
    try:
        fchk_file_id=run_data['fchk_file_id']
        partitioning_entry=run_data['part']
        part_weights=run_data['part_weights'] 
        wfn_entry=run_data['wfn_entry']
    except Exception as ex: raise Exception(ex)

    python_exc, script_exc = command

    the_script=run_dispol
    script=partial(the_script, python_exc, script_exc, address, wfn_entry, fchk_file_id, partitioning_entry, part_weights)
    return script


def prepare_trial(job, registry):
    # A comparison may outlive its trial's scratch files. Verify the replay producer once per batch.
    for model, file_model in ((DMP_ESP_SRF, DMP_ESP_SRF_File), (MOL_ESP_SRF, MOL_ESP_SRF_File)):
        trial = job.sub_entries.get(model.__name__)
        if trial is None:
            continue
        registry.join_maps = True
        if file_model.__name__ in job.sub_entries:
            return
        if trial.series and registry.series_directory(trial).is_dir():
            return
        if any((registry.staging / file_model.__name__ / str(trial.id)).glob("input.*")):
            return
        if registry.replay_tag is None:
            registry.replay_tag = populate_code_tag(registry.address, registry.commands[Producer.DENSITY])
        if registry.replay_tag != trial.code_tag:
            raise ValueError(f"Trial {trial.id} requires {trial.code_tag}, found {registry.replay_tag}")
        if model is DMP_ESP_SRF and trial.distributed_multipoles_id is None:
            registry.surface_input(MOM_File, trial.partitioning_id, registry.staging)


def prepare(job, registry, settings: ClientSettings, max_iter):
    # Apply worker defaults to this tracker only. Sibling jobs share settings.
    record = job.record
    horton = isinstance(record, ElectrostaticPartitioning) and record.method in HORTON_METHODS
    density_worker = any(worker in DENSITY_COMMANDS for worker in PROPERTY_WORKERS.get(type(record), ()))
    tracker = Tracker(record_type=type(record), worker_id=job.worker_id, main_record_id=record.id,
                      **settings.model_dump())
    if tracker.memory_GB is None and not (horton or density_worker or isinstance(record, (KLD, Distributed_Multipoles))):
        tracker.memory_GB = 4

    # Associate the tracker with the claimed producer before preparing inputs.
    producer = job.sub_entries.get("Code")
    if producer and record.code_tag:
        tracker.claimed_producer = producer.tag, producer.code, producer.reported_version
    Path(tracker.working_dir).mkdir()
    with cd(tracker.working_dir):
        try:
            registry.store_map = settings.output.store_map
            registry.store_surface_density = settings.output.store_surface_density
            for entry in job.sub_entries.values():
                registry.register(entry)
            if isinstance(record, (MOL_vs_DNS_ESP_SRF, DMP_vs_DNS_ESP_SRF)):
                prepare_trial(job, registry)
            if registry.join_maps and type(record) in SURFACE_WORKERS:
                for model, key in surface_files(record, job.sub_entries):
                    registry.surface_input(model, key, registry.staging)
            elif registry.density_key and isinstance(record, DNS_ESP_SRF):
                # Track the checkpoint move in the parent before dispatch to a spawned worker.
                registry.surface_input(FCHK_File, record.wave_function_id, Path(tracker.working_dir))
            script = prepare_script(tracker, job, max_iter, registry)
        except Exception as error:
            return tracker, None, failed_job_result(tracker, record, error)
    return tracker, script, None


def prefetch(jobs, registries):
    """Fetch missing inputs once and share each file across its consumers."""
    needed = {}
    for job in jobs:
        registry = registries[job.worker_id]
        if type(job.record) in SURFACE_WORKERS:
            keys = surface_files(job.record, job.sub_entries)
        elif "FCHK_File" in job.sub_entries:
            keys = [(FCHK_File, job.sub_entries["FCHK_File"].id)]
        else:
            continue
        for model, key in keys:
            cached = registry.staging / model.__name__ / str(key)
            if (model, key) in registry.files or (model, key) in registry.downloads or any(cached.glob("input.*")):
                continue
            needed.setdefault((model, key), []).append(registry)
    if not needed:
        return

    # Stream to the registry without extracting server-supplied paths.
    keys = [(model.__name__, key) for model, key in needed]
    owner = registries[jobs[0].worker_id]
    directory = Path(mkdtemp(dir=owner.staging))
    with retry_connect(requests.post, f"{owner.address}/job_batch/inputs", json=keys, stream=True, timeout=300) as response:
        response.raise_for_status()
        with tarfile.open(fileobj=response.raw, mode="r|") as archive:
            for index, (member, (key, consumers)) in enumerate(zip(archive, needed.items(), strict=True)):
                if not member.isfile() or member.name.split(".")[0] != str(index) or "/" in member.name:
                    raise ValueError("Invalid batch input")
                path = directory / member.name
                with archive.extractfile(member) as source, path.open("xb") as target:
                    copyfileobj(source, target)

                # Each consumer links the same download into its own workspace.
                for consumer in consumers:
                    consumer.downloads[key] = path
