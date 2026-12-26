from util.producers import Producer
from pathlib import Path

from . import *
from util.config import resolve_worker_entries
from util.environment import get_python_from_conda_env

def get_camcasp_path():
    CAMCASP='CAMCASP'
    assert CAMCASP in os.environ.keys(), f"Variable \'{CAMCASP}\' is not defined!"
    camcasp_path=os.environ[CAMCASP]
    return camcasp_path

# All surface operations run in the registered qcp_dens environment.
DENSITY_COMMANDS = {"iso_density_surface": "ISODENS_SURF", "density_esp": "ESP", "multipolar_esp": "MUL_ESP",
                    "molecular_esp": "MUL_ESP"}
DENSITY_OPERATIONS = {*DENSITY_COMMANDS, "esp_comparison"}

# Population uses the first worker by default.
PROPERTY_WORKERS = {
    Wave_Function: (Producer.PSI4,),
    Molecular_Polarizability: (Producer.PSI4,),
    ElectrostaticPartitioning: (Producer.HORTON, Producer.CAMCASP),
    Distributed_Polarisabilities: (Producer.CAMCASP,),
    KLD: (Producer.DENSITY,),
    Distributed_Multipoles: (Producer.DENSITY,),
    ISD_SRF: ("iso_density_surface",),
    DNS_ESP_SRF: ("density_esp",),
    MOL_ESP_SRF: ("molecular_esp",),
    MOL_vs_DNS_ESP_SRF: ("esp_comparison",),
    DMP_ESP_SRF: ("multipolar_esp",),
    DMP_vs_DNS_ESP_SRF: ("esp_comparison",),
}


def configured_command(entry):
    """Resolve an executable in the Conda environment declared for a Code producer."""
    python = Path(get_python_from_conda_env(entry.python_env))
    parts = [os.environ[part[1:]] if part.startswith("$") else part for part in entry.script]
    script = Path(os.path.join(*parts))
    if len(script.parts) == 1 and "/" not in parts[0]:
        script = python.with_name(script.name)
    if not script.is_file():
        raise FileNotFoundError(f"Cannot find {script} for Conda environment {entry.python_env}")
    return str(python), str(script.absolute())


def worker_commands(config, tags):
    # Resolve each registered producer once, including the shared density dispatcher.
    producers = {tag: Producer.DENSITY if tag in DENSITY_OPERATIONS else tag for tag in tags}
    entries = resolve_worker_entries(config, set(producers.values()))
    commands = {name: configured_command(entry) for name, entry in entries.items()}
    resolved = {tag: commands[name] for tag, name in producers.items()}

    # Comparisons use the bundled script with the density environment's Python.
    if "esp_comparison" in resolved:
        from run_routines.surfaces import run_espcmp

        script = Path(run_espcmp.__file__).resolve()
        if not script.is_file():
            raise FileNotFoundError(script)
        resolved["esp_comparison"] = (commands[Producer.DENSITY][0], str(script))
    return resolved


@val_call
def get_python_exc_and_script(config_file:file, tag)->Tuple[file,file]:
    return worker_commands(config_file, [tag])[tag]


from contextlib import contextmanager
@contextmanager
def cd(path):
    origin = os.getcwd()
    try:
        os.chdir(path)
        yield
    finally:
        os.chdir(origin)

@val_call
def pack_run_directory(
    working_directory:directory, 
    to_store: List[pdtc_directory|pdtc_file]|pdtc_directory|pdtc_file, 
    the_model: sqlmodel_cl_meta, 
    id:str|int, 
    worker_id:str
) -> pdtc_file:
    """ 
    Copies one or more directories or files into a tar archives and compresses it.
    As an intermediate step, copy all files to a container directory which is next to working_directory
    """

    # Check the run direcotry 
    if isinstance(to_store, str):
        to_store=[ to_store ]
    # all to store should be located within run directory!
    for x in to_store:
        assert os.path.realpath(x).startswith(os.path.realpath(working_directory)), f"Not within working directory {x}"
    
    # check if the working directory is in to_store if yes then drop files specified at sublevel
    inside_other_directory=lambda x,full_list: any( os.path.realpath(x).startswith(os.path.realpath(os.path.join(working_directory,y))) for y in full_list if y!=x )
    for x in to_store:
        if inside_other_directory(x,to_store):
            warn(f"Directory {x} is within another directory specified in to_store. Dropping {x} from to_store since it will be included in the tar file by the parent directory.") 
            to_store.remove(x)
    to_store=list(set(to_store)) # remove duplicates if any

    store_dir_name=os.path.realpath(f"{the_model.__name__}_{id}_WID-{worker_id}_STORAGE")
    store_dir=os.path.join( os.path.dirname(working_directory), store_dir_name )

    upper_level=os.path.dirname(os.path.realpath(store_dir))
    strip_upper_level=lambda x: os.path.relpath(os.path.realpath(x), upper_level)
    store_dir=strip_upper_level(store_dir)
    to_store=[ strip_upper_level(x) for x in to_store ]

    with cd(upper_level):
        try:
            # Remove the directory if it exists!
            if os.path.exists(store_dir):
                warn(f"Storage directory {store_dir} already exists. Removing it to avoid problems.")
                run_shell_command(f"rm -r {store_dir}")

            if not ( len(to_store)==1 or not os.path.isdir(to_store[0]) ):
                os.mkdir(store_dir)
            
            cmd=f"cp -r {' '.join(to_store)} {store_dir}"
            try: 
                run_shell_command(cmd)
            except Exception as ex:
                raise Exception(f"Could not copy run directory: {ex}") from ex
        except Exception as ex:
            raise Exception(f"Location was {upper_level} paths are relative to it. {ex}") from ex
        
        # now the assert store_dir is there and pack it
        assert os.path.isdir(store_dir), f"Expected to see directory {os.path.realpath(store_dir)} but does not exist"
        the_tar=f"{os.path.basename(store_dir)}.tar"
        compressed_file=f"{the_tar}.xz"
        # Pack
        try:
            run_shell_command(f"tar --create --file={the_tar} {store_dir} && rm -rf {store_dir}")
        except Exception as ex:
            raise Exception(f"Problem in creating tar file {the_tar} from directory {store_dir}: {ex}") from ex
        # compress
        try:
            run_shell_command(f"xz {the_tar}")
            assert os.path.isfile(compressed_file), f"Expected to see file {os.path.realpath(compressed_file)} but does not exist"
        except Exception as ex:
             raise Exception(f"Problem in compressing run directory {the_tar}: {ex}") from ex
        compress_file=os.path.realpath(compressed_file)

    return compress_file


    
