from dataclasses import dataclass
from itertools import product

from . import *

from .database_declaration import *
from .qcAPI_database import File_Model
from util.producers import PartitionFamily, PartitionMethod, partition_method
from util.sql_util import SQLModelMetaclass

# The unique names:
NAME_WFN = Wave_Function.__tablename__
NAME_WFN_FILE = FCHK_File.__name__
NAME_MOM_FILE = MOM_File.__name__
# Keep the public route tag stable across SQL schema migrations.
NAME_PART = "partitioning"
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
    ElectrostaticPartitioning: NAME_PART,
    Distributed_Polarisabilities: Distributed_Polarisabilities.__tablename__,
    Pairwise_Polarisabilities_File: Pairwise_Polarisabilities_File.__tablename__,
    Wave_Function_Run_Files: NAME_WFN_DAT,
    ElectrostaticPartitioning_Run_Files: NAME_PART_DAT,
    ISD_SRF: NAME_IDSURF,
    DNS_ESP_SRF: NAME_ESPRHO,
    DMP_ESP_SRF: NAME_ESPDMP,
    DMP_vs_DNS_ESP_SRF: NAME_ESPCMP,
}

# Class names, SQL names and canonical API tags are registered automatically.
_MODEL_ALIASES = {
    Wave_Function: ("wfn",),
    KLD: ("KLD_calculation", "KLD_CLC", "kld_calc"),
    ElectrostaticPartitioning: ("part",),
    ElectrostaticPartitioning_Run_Files: ("partitioning_run_files",),
    ElectrostaticPartitioning_Run_Summary: ("partitioning_run_summary",),
    ISD_SRF: ("isosurf",),
    DNS_ESP_SRF: ("esprho", "RHO_ESP_Map"),
    DNS_ESP_SRF_File: ("RHO_MAP_File",),
    DMP_ESP_SRF: ("espdmp", "DMP_ESP_Map"),
    DMP_ESP_SRF_File: ("DMP_MAP_File",),
    DMP_vs_DNS_ESP_SRF: ("espcmp", "DMP_vs_RHO_ESP_Map"),
    DMP_vs_DNS_ESP_SRF_File: ("DMP_vs_RHO_Map_File",),
    DMP_vs_DNS_ESP_SRF_Stats: ("DMP_vs_RHO_Map_Stats",),
    Distributed_Polarisabilities: ("dispol",),
    Distributed_Polarisabilities_Run_Files: (NAME_DISPOL_DAT,),
}


def make_object_mapper():
    # Register only public ORM tables exposed by qcpAPI.
    from . import database_declaration
    return {name: model for name, model in vars(database_declaration).items()
            if isinstance(model, SQLModelMetaclass) and hasattr(model, "__table__") and not name.startswith("_")}


# Expand complete name components so compound aliases resolve consistently.
_SURFACE_WORDS = {
    "SRF": ("SRF", "SURF", "SURFACE"),
    "STATS": ("Stats", "STA"),
    "DNS": ("DNS", "DENS", "DENSITY", "RHO"),
    "ISD": ("ISD", "IsoDens", "Isodensity"),
}


def surface_name_variants(name):
    words = name.split("_")
    return ("_".join(parts) for parts in product(*(_SURFACE_WORDS.get(w.upper(), (w,)) for w in words)))


def inherited_table_aliases(model):
    # A short parent alias such as espdmp also resolves espdmp_Run_Summary.
    for parent, aliases in _MODEL_ALIASES.items():
        if model.__name__.startswith(parent.__name__ + "_"):
            suffix = model.__name__[len(parent.__name__):]
            for alias in aliases:
                yield from surface_name_variants(alias + suffix)


def _table_registry():
    # Register exported, mapped, and SQL table names for each model, alongside its CLI aliases.
    objects = make_object_mapper()
    names = {}
    tags = {}
    for exported, model in list(objects.items()):
        tag = _API_TAGS.get(model, model.__name__)
        objects[tag] = model
        aliases = names.setdefault(tag, [])
        for name in (model.__name__, model.__tablename__, tag, exported, *_MODEL_ALIASES.get(model, ()),
                     *inherited_table_aliases(model), *surface_name_variants(model.__name__)):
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


@dataclass(frozen=True)
class JobSelection:
    """A job table with any restrictions implied by its CLI name."""
    model: SQLModelMetaclass
    family: PartitionFamily | None = None

    def validate_method(self, method):
        # Population and claims must agree on which methods the alias accepts.
        if self.family == PartitionFamily.STOCKHOLDER and method and partition_method(method) == PartitionMethod.GDMA:
            raise ValueError("GDMA is excluded by the stockholder alias")

    def apply_filters(self, filters):
        # Explicit filters may narrow the selection but cannot broaden it.
        if self.family is None:
            return filters
        if set(filters.get("family", [])) - {self.family}:
            raise ValueError(f"Expected family {self.family}")
        for method in filters.get("method", []):
            self.validate_method(method)
        return {**filters, "family": [self.family]}


_STOCKHOLDER = JobSelection(ElectrostaticPartitioning, PartitionFamily.STOCKHOLDER)


def get_job_for_tag(tag) -> JobSelection:
    # Keep restricted aliases out of table-only operations such as reset.
    if isinstance(tag, str) and tag.lower() in {"stockholder", "electrostatic_partitioning_only_stockholder"}:
        return _STOCKHOLDER
    return JobSelection(get_object_for_tag(tag))


def table_mapper(tag: str) -> SQLModelMetaclass:
    # File endpoints accept any registered ORM file model, including per-job archives.
    model = get_object_for_tag(tag)
    if not issubclass(model, File_Model):
        raise ValueError(f"{tag!r} is not a file table")
    return model
