from pathlib import Path
import sysconfig

from pydantic import ConfigDict, Field

from . import *

from .auxiliary import my_exception
from .environment import get_qcpAPI_home

from qcp_global_utils.environment.file_handling import load_json_or_yaml
from qcp_global_utils.parser.parser import controller_model

from .import_helper import *
from . import server_communication
from .http_util import check_address



@val_call
def query_config(data:dict|BaseModel, query_tags:List[str]):
    try:
        cur_config=copy.deepcopy(data)
        for i,key in enumerate(query_tags): # Maybe key occurs double
            if issubclass(type(cur_config), BaseModel): cur_config=cur_config.dump_model()
            if not isinstance(cur_config, dict): 
                if i<1:
                    raise Exception(f"Cannot process {i}th key ({key}) since no dictionary was provided but {cur_config}")
                else:
                    raise Exception(f"Result of {i-1}th key ({query_tags[i-1]}) is {cur_config}, but expected a dictionary at this level")
            assert key in cur_config.keys(), f"Could not find {i+1}th key ({key}) of query: {query_tags}\n available_keys={list(cur_config.keys())}"
            cur_config=cur_config[key]
    except Exception as ex: my_exception(f"Problem in querying {data} with {query_tags}",ex)
    return cur_config

class qcAPI_storage_info(BaseModel):
    storage_root_directory: str # directory were database content will be attached
#class qcAPI_environment_info(BaseModel):
#    """ Information about conda environment and scripts to use"""
#    _data: dict ={}
#    def query(self, query_tags:List[str]):
#        return query_config(self._data, query_tags)
#    def __init__(self,*args, **kwargs):
#        super().__init__(*args)        
#        self._data=kwargs

from qcp_global_utils.environment.conda_env import get_current_conda_env, get_conda_base
class env_entry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    python_env: str
    script: List[str]
    expected_version: str | None = None
    expected_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")

    def __init__(self,*args, **kwargs):
        if 'script' in kwargs.keys():
            script=kwargs['script']
            if isinstance(script, str):
                kwargs.update(script=[ script ])
        super().__init__(*args, **kwargs)        
        if self.python_env=='default':
            self.python_env=get_current_conda_env()
    
    @property
    @val_call
    def script_fullpath(self) -> pdtc_file:
        script_path=os.path.join(*self.script)

        try:
            conda_env=self.python_env
            base=get_conda_base()
            home=os.path.join(base, 'envs', conda_env) 
            assert os.path.isdir(home), f"Could not find home directory {home} for conda environment {conda_env} with base {base}"
        except Exception as ex: raise Exception(f"Could not find conda environment {self.python_env} with base {get_conda_base()}", ex)

        found=False
        for path in [ os.path.join(home, 'bin', script_path), os.path.join(home,'bin', script_path) ]:
            if os.path.isfile(path):
                found=True
                break
        if not found:
            raise Exception(f"Could not find script {script_path} in conda environment {self.python_env} with home {home}")
        return path


class SurfaceOutput(BaseModel):
    # The reference ESP and mesh are always retained as portable files.
    store_map: bool = True
    store_surface_density: bool = True


class ClientOptions(BaseModel):
    """Client defaults in a shared server and worker YAML file."""
    model_config = ConfigDict(extra="forbid")

    # Scratch is local to the client and may not exist on the server.
    scratch_dir: str = Field(default_factory=os.getcwd)
    num_threads: int = Field(default=1, ge=1)
    memory_GB: float | None = Field(default=None, gt=0)
    batch_size: int = Field(default=1, ge=1, le=100)
    num_subworkers: int = Field(default=1, ge=1, le=100)
    keep_workdir: bool = False
    test: bool = False
    max_iter: int = Field(default=150, ge=1)
    delay: float = Field(default=60, ge=0)
    output: SurfaceOutput = Field(default_factory=SurfaceOutput)


class config_base(BaseModel):
    client: ClientOptions = Field(default_factory=ClientOptions)
    TAG: str|None=None
    source: pdtc_file
    host: str|None = None
    port: int|None = None
    imports:       List[pdtc_file]|pdtc_file|None = None
    environment: Dict[str, env_entry] = Field(default_factory=dict)

    @property
    def normalized_address(self) -> str:
        # Connect to the loopback interface for local wildcard binds.
        if not self.host or not self.port:
            raise ValueError("The configuration must specify host and port")
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(self.host, self.host)
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return server_communication.normalize_address(f"http://{host}:{self.port}")

    # Keep the existing attribute for callers that only need the URL.
    address = normalized_address

    def check_server(self, *, expect_running=True) -> str:
        """Check reachability explicitly, leaving config loading free of network calls."""
        address = self.normalized_address
        if expect_running:
            server_communication.check_server(address)
        else:
            check_address(address, negate=True)
        return address

    def query(self, query_tags:List[str]):
        try:
            return query_config(self.model_dump(), query_tags)
        except Exception as ex: my_exception(f"Could not query information form file {self.source}", ex)

    def __init__(self,*args,**kwargs):
        if len(args)==1:
            source=kwargs.get('source', None)
            if source is None:
                source=args[0]
            else:
                assert os.path.realpath(source)==os.path.realpath(args[0])
            kwargs.update(source=os.path.realpath(source))
        super().__init__(*args,**kwargs)


DEFAULT_SERVER_THREADS = 4
DEFAULT_WORKER_TIMEOUT = 600


class qcAPI_server_config(config_base,controller_model):
    max_threads: int = Field(default=DEFAULT_SERVER_THREADS, ge=1)
    worker_timeout: int = Field(default=DEFAULT_WORKER_TIMEOUT, ge=1)
    database_file: file|str # does not need to be a file 
    storage_info: qcAPI_storage_info
    
    @field_validator('database_file', mode='before')
    @classmethod
    def database_extension(cls, value: str) -> str:
        return value.replace('.db','')+'.db'

class qcAPI_worker_config(config_base):
    @property
    def output(self) -> SurfaceOutput:
        # Keep the original attribute for callers using top-level output settings.
        return self.client.output


def import_config(config, *, parents=()):
    """Read each import before applying command-line overrides."""
    if isinstance(config, str):
        path = Path(config).resolve()
        if path in parents:
            raise ValueError(f"Circular configuration import at {path}")
        parents = (*parents, path)
        config = load_json_or_yaml(str(path))
    if not isinstance(config, dict):
        raise ValueError("Expected a mapping in the configuration file")

    # An imported file may itself import settings. Keep only the local import list.
    imports = config.get("imports") or []
    if isinstance(imports, str):
        imports = [imports]
    if not isinstance(imports, list) or not all(isinstance(item, str) for item in imports):
        raise ValueError("Expected imports to contain file paths")
    for filename in imports:
        inherited = import_config(filename, parents=parents).copy()
        inherited.pop("imports", None)
        config = merge_settings(config, inherited, imported_from=filename)
    return config


def reference_config():
    # Use the checkout during development and the installed data file in a wheel.
    source = Path(__file__).resolve().parents[2] / "install" / "env_setup.yml"
    if source.is_file():
        return source
    return Path(sysconfig.get_path("data")) / "share" / "qcpAPI" / "env_setup.yml"


def merge_settings(base, changes, *, imported_from=None):
    """Override only supplied keys, preserving siblings in nested configuration."""
    result = base.copy()
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            value = merge_settings(result[key], value, imported_from=imported_from)
        elif imported_from and result.get(key) is not None and result[key] != value:
            raise ValueError(f"Conflicting values for {key} in configuration and {imported_from}")
        result[key] = value
    return result


@val_call
def load_config_generic(config_file:file, config_model, *, overrides=None, defaults=None):
    # Resolve each import once. Both commands use the shipped registry as a fallback.
    config = import_config(config_file)
    if "environment" not in config:
        config["environment"] = load_json_or_yaml(str(reference_config()))["environment"]

    # Apply overrides after resolving YAML imports, before validating the final values.
    if "output" in config:
        legacy = config.pop("output")
        config = merge_settings({"client": {"output": legacy}}, config)
    config = merge_settings(merge_settings(defaults or {}, config), overrides or {})

    config.setdefault("source", os.path.realpath(config_file))
    return config_model(**config)


@validate_call
def load_server_config(config_file: file, *, max_threads: int | None = None) -> qcAPI_server_config:
    overrides = {} if max_threads is None else {"max_threads": max_threads}
    return load_config_generic(config_file, qcAPI_server_config, overrides=overrides)


@validate_call
def load_worker_config(config_file: file, *, overrides=None, defaults=None) -> qcAPI_worker_config:
    return load_config_generic(config_file, qcAPI_worker_config, overrides=overrides, defaults=defaults)


def resolve_worker_entries(config_file, names):
    # Prefer manual entries and fill requested gaps from the shipped registry.
    config = config_file if isinstance(config_file, qcAPI_worker_config) else load_worker_config(str(config_file))
    entries = config.environment
    if any(name not in entries for name in names):
        defaults = load_worker_config(str(reference_config())).environment
        entries = {**defaults, **entries}

    return {name: entries[name] for name in names}


@validate_call
def make_dummy_config_file() -> file:
    pass
    dic=dict(
        database_file='dummy_database'
    )

    QCPAPI_HOME=get_qcpAPI_home()
    import_file=os.path.join(QCPAPI_HOME, 'install','environment_for_server_config.yaml')
    assert os.path.isfile(import_file), (
           f"Could not find file {import_file} which is supposed to define paths to scripts."
           +f" This file should be autogenerated when running setup.py in the install directory"
      )
    dic.update({'imports': import_file})

    config=qcAPI_server_config(**dic)

    config_file='dummy_config.yaml'
    with open(config_file, 'w') as wr:
        yaml.safe_dump(config.model_dump(),wr)

    return config_file

# @validate_call
# def query_config(config_file:file, query: tuple=(), target=None):
#     """
#     
#     target: """
#     config=load_worker_config_from_file(config_file)
#     the_config=config.model_dump()
#     try:
#         cur_config=copy.deepcopy(the_config)
#         for i,key in enumerate(query): # Maybe key occurs double
#             if not isinstance(cur_config, dict): 
#                 if i<1:
#                     raise Exception(f"Cannot process {i}th key ({key}) since no dictionary was provided but {cur_config}")
#                 else:
#                     raise Exception(f"Result of {i-1}th key ({query[i-1]}) is {cur_config}, but expected a dictionary at this level")
#             
#             if issubclass(type(cur_config), BaseModel): cur_config=cur_config.dump_model()
#             assert key in cur_config.keys(), f"Could not find {i}th key ({key}) in {config_file} of query: {query}\n available_keys={list(cur_config.keys())}"
#             cur_config=cur_config[key]
#     except Exception as ex: my_exception(f"Problem in querying {config_file} with {query}",ex)
#     return cur_config 
# @validate_call
# def get_env(config_file:file, the_key:str):
#     """ """
#     query=('environment', the_key)
#     python_env=query_config(config_file, (*query,'python_env') )
#     script_exc=query_config(config_file, (*query, 'script' ))
#     python_exc=get_python_from_conda_env(python_env)
#     
#     return python_exc, script_exc

# Outdate use query config instead
def load_global_config(config_file):
    config=load_config_from_file(config_file).model_dump()
    global_key='environment'
    if global_key in config.keys():
        global_conf=config[global_key]
    else:
        print(f"Did not find key {global_key} in {config_file}: {config.keys()}")
        global_conf={}
    return global_conf
