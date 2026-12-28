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

        resolved[Producer.DENSITY] = commands[Producer.DENSITY]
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
