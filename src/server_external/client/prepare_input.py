from pathlib import Path
from util.code_version import register_code_version

from . import *
from .registry import ChainRegistry

from .util import DENSITY_COMMANDS, PROPERTY_WORKERS

from run_routines.surfaces.workflow import SURFACE_WORKERS, run_surface_job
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

    if code.code=='run_psi4':
        python_exc, psi4_script=command
        script=compute_polarizability_psi4
        return partial(script, python_exc, psi4_script, wave_function=wave_function, geom=geom, code=code)
    else:
        raise Exception(f"Requested unkown code: {record.code}")

def prepare_part_script(tracker: Tracker, record, registry: ChainRegistry):
    checkpoint = registry.checkpoint(record.wave_function_id, Path(tracker.working_dir))
    if record.method in {"GDMA", "BSISA"}:
        command = registry.commands["camcasp"]
        wfn = registry.resolve(Wave_Function, record.wave_function_id)
        grid = registry.resolve(grid_setup, record.grid_id) if record.grid_id is not None else None
        if record.method == "BSISA" and grid is None:
            grid = grid_setup.from_camcasp_grid()
        return partial(run_camcasp, *command, checkpoint=checkpoint, wfn=wfn, grid=grid)
    python, horton_script = registry.commands["horton"]
    grid = registry.resolve(grid_setup, record.grid_id) if record.grid_id is not None else None
    return partial(exc_partitioning, python, horton_script, checkpoint=checkpoint, grid=grid,
                   keep_density=registry.keep_density)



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
    command = registry.commands["qcp_dens"]
    producer = register_code_version(command, tracker, record)
    return partial(run_kld, tracker, record, checkpoint, weights, grid, command=command, density_file=sampled,
                   worker_version=producer.reported_version, density_source="density ESP" if registry.join_maps else (
                       "DMP" if partitioning.method == "BSISA" else "Horton"))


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
            registry.commands["run_psi4"],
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
        register_code_version(command, tracker, results.record, expected=producer)

        # The density dispatcher executes each surface command immediately.
        if worker in DENSITY_COMMANDS:
            command = (*command, DENSITY_COMMANDS[worker], "--execute")
            if tracker.num_threads is not None:
                command += ("--threads", str(tracker.num_threads))
            if tracker.memory_GB is not None:
                command += ("--memory-limit", str(int(tracker.memory_GB * 1024**3)))
        settings = results.sub_entries.get(grid_setup.__name__)
        return partial(run_surface_job, tracker, results.record, command, registry, settings)
    elif NAME_DISPOL == UNIQUE_NAME:
        script=prepare_dispol_script(registry.commands["camcasp"], prod_data, serv_adr)
    elif is_record_type(results.record, Molecular_Polarizability):
        kwargs= {}
        for k in [Compound,Conformation, Wave_Function, Code]:
            try:
                kwargs[k.__name__.lower()]=results.sub_entries[k.__name__]
            except Exception as ex: raise Exception(f"Expected \'{k}\' in provided sub_entries, got: {list(results.sub_entries.keys())}")
        script = prepare_molpol_script(registry.commands["run_psi4"], results.record, **kwargs)
    else:
        raise Exception(f"No routine defined for {UNIQUE_NAME}")

    
    if not isinstance(results.record, (Wave_Function, Molecular_Polarizability)):
        producer = register_code_version(script.args[:2], tracker, results.record)
        if script.func is exc_partitioning:
            script = partial(script, worker_version=producer.reported_version)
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
