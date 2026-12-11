from pathlib import Path
from tempfile import NamedTemporaryFile

from .. import *
from util.util import part_method_choice
from util.sql_util import *
from orm_import.database_declaration import Compound, Conformation

from util.type_helpers.data_types import Wave_Function_pass
def wave_functions_url(
        records: List[Wave_Function_pass],
        conf_ids: List[str]|str='all', 
        do_test:bool=False
):
    # Keep selected conformation IDs in the query and levels of theory in the body.
    return {"ids": conf_ids}, {"records": records}

def conformations_url(conformations):
    """ Given a list of conformations generate """
    # get inchikey

    # Post and print what has been copied
    request_code=f"{address}/populate/conformation"
    the_json={'conformations':conformation,'ids':None}
    return request_code, the_json

class PopulationWarningReport:
    def __init__(self):
        self.path = None

    def write(self, category, details):
        # Create a unique report only when the run has something to record.
        if not details:
            return
        if self.path is None:
            with NamedTemporaryFile(dir=".", prefix="population_warnings_", suffix=".txt", delete=False) as report:
                self.path = Path(report.name).resolve()

        # Keep individual occurrences on disk and send one summary to the console.
        summary = f"{category}: {len(details)}"
        with self.path.open("a", encoding="utf-8") as report:
            report.write(f"{summary}\n" + "\n".join(details) + "\n\n")
        warn(f"{summary}. Details in {self.path}")


def _lookup_detail(key, sources, detail=None):
    """Format the key, optional lookup detail and affected geometry locations."""
    description = f"{key}: {detail}" if detail else key
    return " | ".join([description, *(sources or {}).get(key, [])])


@val_call
def load_pubchem_data(inchi_keys:List[str], inchi_mapper:dict|None=None, sources:dict[str, list[str]]|None=None,
                      report:PopulationWarningReport|None=None):
    """Classify the PubChem batch and convert it only when every key has a match."""
    from helper.pubchempy_handler import iter_pubchem_matches, pubchem_handler

    # Direct compound imports need their own report. Conformation imports pass one in.
    if report is None:
        report = PopulationWarningReport()
    if not inchi_keys:
        raise ValueError("Provide at least one InChIKey for the PubChem lookup.")

    # Record every missing key. For any match, select the lowest CID.
    missing = []
    ambiguous = []
    selected = []
    print(f"Loading {len(inchi_keys)} compounds from PubChem")
    for key, matches in iter_pubchem_matches(inchi_keys):
        if not matches:
            missing.append(_lookup_detail(key, sources, (inchi_mapper or {}).get(key)))
            continue

        chosen = matches[0]
        selected.append(chosen)
        if len(matches) > 1:
            cids = [compound.cid for compound in matches]
            ambiguous.append(_lookup_detail(key, sources, f"selected CID {chosen.cid} from {cids}"))

    # Save both categories before deciding whether the entire batch can proceed.
    report.write("Multiple PubChem matches", ambiguous)
    report.write("Missing PubChem matches", missing)
    if missing:
        raise ValueError(f"Population aborted. PubChem returned no match for {len(missing)} requested InChIKeys. "
                         f"Details in {report.path}")

    return [pubchem_handler(input=compound).to_database_entry() for compound in selected]


@val_call
def compounds_url( 
    records: List[dict],
    do_test=False
):
    the_json={}
    the_json={'records':records, 'inchikeys':[], 'compound_ids':[]}
    opts={}
    return opts, the_json

@val_call
def partitionings_url(method: part_method_choice, basis: str | None = None, do_test=False):
    return {}, {"method": method, "basis": basis}
def isodsurf_url(do_test=False):
    """"""
    if do_test:
        pairs=[(1.e-4, 0.5)]
    else:
        pairs=[ 
                (1.e-2,0.2),
                #(3.e-7,0.5) camcasp_script,camcasp_ {}camcaspcamcasp_script,
                #(1.e-7,0.5),
                #(3.e-2,0.2)
                #(1.e-2,0.2)
                #(1.e-6, 0.5),
                #(3.e-6, 0.5),
                #(1.e-5, 0.4),
                #(2.e-4, 0.4),
                #(1.e-3, 0.1),
        ]
        #pairs=[ 
        #    (1.e-3, 0.1 ), 
        #    (2.e-3, 0.1 ), 
        #    (5.e-3, 0.1 ), 
        #    (1.e-4, 0.2 ), 
        #    (2.e-4, 0.2 ), 
        #    (5.e-4, 0.2 ), 
        #    (1.e-5, 0.4 ), 
        #    (2.e-5, 0.4 ), 
        #    (5.e-4, 0.4 ),
        #]

    the_json={'grid_pairs':pairs}
    opts={}
    return opts, the_json

def rhoesp_url(do_test=False):
    """ """
    opts={}
    the_json={}
    return opts, the_json
def dmpesp_url(do_test=False):
    """ """
    opts={}
    the_json={}
    return opts, the_json
       
def espcmp_url(do_test=False):
    """ """
    opts={}
    the_json={}
    return opts, the_json

@val_call
def molpol_url(ids:List[str]|str='all', records:List[Molecular_Polarizability]=[], codes:List[dict | Code]=[], do_test=False):
    """ """
    opts=dict(
        ids=ids,
    )
    the_json=dict(
        records=[r.model_dump() for r in records],
        codes=[c.model_dump() if isinstance(c, Code) else c for c in codes]
    )
    return opts, the_json

def groups_url(content_file:str, do_test=False):
    """ """

    assert os.path.isfile(content_file)
    extension=os.path.basename(content_file).split('.')
    assert len(extension)>1
    extension=extension[-1].lower()

    with open(content_file, 'r') as rd:
        if extension=='json':
            data=json.load(rd)
        elif extension=='yaml':
            data=yaml.safe_load(rd)
        else:
            raise Exception(f"Unkown extension of file \'{os.path.realpath(content_file)}\': {extension}")
    
    # Get the code entry
    the_json={'records':data}
    opts={}
    return opts, the_json


@val_call
def conformations_url(
    records: List[dict],
    do_test: bool=False,
):
    confs=[]
    for rec in records:
        try:
            confs+=[ Conformation(**rec).model_dump() ]
        except Exception as ex: raise Exception(f"Could not generate record for {rec}: {ex}")

    the_json={'records':confs} 
    opts={}
    return opts, the_json

@val_call
def dispol_url(
    do_test=False,
):
    opts={}
    the_json={'ids':'all'}
    return opts, the_json

url_funcs_map={
    Compound.__tablename__: compounds_url,
    Conformation.__tablename__: conformations_url,
    NAME_GROUP: groups_url,
    #
    NAME_WFN: wave_functions_url,
    NAME_PART: partitionings_url,
    NAME_DISPOL: dispol_url,
    #
    NAME_IDSURF: isodsurf_url, 
    NAME_ESPRHO: rhoesp_url,
    NAME_ESPDMP: dmpesp_url,
    NAME_ESPCMP: espcmp_url,
    #
    NAME_MOLPOL: molpol_url,
}

@val_call
def get_url_func(tag:str|SQLModelMetaclass):

    # Resolve model names and CLI aliases through the same registry.
    tag = get_unique_tag(tag)

    assert tag in url_funcs_map.keys(), f"Key \'{tag}\' not in available keys: {list(url_funcs_map.keys())}"
    return url_funcs_map[tag]

