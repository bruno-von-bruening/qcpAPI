from . import *

from .database_declaration import *
from .qcAPI_database import File_Model
from util.sql_util import SQLModelMetaclass


def record_from_server(model, row):
    # New conformations normalize and hash coordinates. Stored rows already contain both results.
    if model is Conformation:
        return model.from_persisted_row(row)

    return model(**row)

# The unique names:
NAME_WFN = Wave_Function.__tablename__
NAME_WFN_FILE = FCHK_File.__name__
NAME_MOM_FILE = MOM_File.__name__
NAME_PART = ElectrostaticPartitioning.__tablename__
NAME_IDSURF     ='isodensity_surface'
NAME_ESPRHO     ='density_esp'
NAME_ESPDMP     ='multipolar_esp'
NAME_ESPCMP     ='compare_esp'
NAME_ESPCMP_FILE='espcmp_file'
NAME_GROUP = Group.__tablename__
NAME_DISPOL = Distributed_Polarisabilities.__tablename__
NAME_PAIRPOL_FILE = Pairwise_Polarisabilities_File.__tablename__
NAME_WFN_DAT    ='wave_function_run_data'
NAME_PART_DAT   ='partitioning_run_data'
NAME_DISPOL_DAT   ='distributed_polarisabilities_run_data'
NAME_MOLPOL     = Molecular_Polarizability.__name__


# Keep the canonical spellings used in API responses and routes.
_API_TAGS = {
    Compound: Compound.__tablename__,
    Conformation: Conformation.__tablename__,
    Group: Group.__tablename__,
    Wave_Function: Wave_Function.__tablename__,
    ElectrostaticPartitioning: ElectrostaticPartitioning.__tablename__,
    Distributed_Polarisabilities: Distributed_Polarisabilities.__tablename__,
    Pairwise_Polarisabilities_File: Pairwise_Polarisabilities_File.__tablename__,
    Wave_Function_Run_Files: NAME_WFN_DAT,
    ElectrostaticPartitioning_Run_Files: NAME_PART_DAT,
    IsoDens_Surface: NAME_IDSURF,
    RHO_ESP_Map: NAME_ESPRHO,
    DMP_ESP_Map: NAME_ESPDMP,
    DMP_vs_RHO_ESP_Map: NAME_ESPCMP,
}

# Class names, SQL names and canonical API tags are registered automatically.
_MODEL_ALIASES = {
    Wave_Function: ("wfn",),
    KLD_calculation: ("kld",),
    ElectrostaticPartitioning: ("part",),
    IsoDens_Surface: ("isosurf",),
    RHO_ESP_Map: ("esprho",),
    DMP_ESP_Map: ("espdmp",),
    DMP_vs_RHO_ESP_Map: ("espcmp",),
    Distributed_Polarisabilities: ("dispol",),
    Distributed_Polarisabilities_Run_Files: (NAME_DISPOL_DAT,),
}


def make_object_mapper():
    # Register only public ORM tables exposed by qcpAPI.
    from . import database_declaration
    return {name: model for name, model in vars(database_declaration).items()
            if isinstance(model, SQLModelMetaclass) and hasattr(model, "__table__") and not name.startswith("_")}


def _table_registry():
    # Register exported, mapped, and SQL table names for each model, alongside its CLI aliases.
    objects = make_object_mapper()
    names = {}
    tags = {}
    for exported, model in list(objects.items()):
        tag = _API_TAGS.get(model, model.__name__)
        objects[tag] = model
        aliases = names.setdefault(tag, [])
        for name in (model.__name__, model.__tablename__, tag, exported, *_MODEL_ALIASES.get(model, ())):
            if name not in aliases:
                aliases.append(name)

            prior = tags.setdefault(name.lower(), tag)
            if prior != tag:
                raise ValueError(f"Table name {name!r} refers to both {prior} and {tag}")
    return objects, names, tags


object_mapper, names, _tags = _table_registry()
AVAILABLE_PROPERTIES = list(_tags)


@val_call
def get_unique_tag(object: str | SQLModelMetaclass, print_options: bool = False) -> str:
    # Use one case-insensitive lookup for command-line names, URLs and model classes.
    name = object.__name__ if isinstance(object, SQLModelMetaclass) else object
    try:
        return _tags[name.lower()]
    except KeyError:
        options = ", ".join(sorted(names))
        message = f"Unknown table {name!r}. Available tables: {options}"
        if print_options:
            raise SystemExit(message)
        raise ValueError(message) from None


def get_object_for_tag(tag):
    return object_mapper[get_unique_tag(tag)]


def table_mapper(tag: str) -> SQLModelMetaclass:
    # File endpoints accept any registered ORM file model, including per-job archives.
    model = get_object_for_tag(tag)
    if not issubclass(model, File_Model):
        raise ValueError(f"{tag!r} is not a file table")
    return model
