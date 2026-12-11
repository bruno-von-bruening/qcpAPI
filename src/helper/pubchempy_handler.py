from collections import defaultdict

import pubchempy as pcp
from . import *
from qcp_orm.tables.tables import Compound_Base
import rdkit.Chem as rdchem

import logging
logging.getLogger("pubchempy").setLevel(logging.ERROR)

def iter_pubchem_matches(inchikeys):
    """Yield each requested key with its candidates in ascending CID order."""
    # Fetch the batch once and index the response, which can omit keys or reorder them.
    matches = defaultdict(list)
    for compound in pcp.get_compounds(inchikeys, 'inchikey', record_type='2d'):
        matches[compound.inchikey].append(compound)

    # Preserve the caller's input order and repeated keys.
    for key in inchikeys:
        yield key, sorted(matches[key], key=lambda compound: compound.cid)


@val_call
def load_compounds_from_pubchem(cids:List[int]=[], inchikeys:List[str]=[], inchi_mapper:dict|None=None, critical:bool=True):
    """Look up CIDs and keys, returning the lowest-CID candidate for each matched key."""
    assert cids or inchikeys, "Did not provide any keys!"
    compounds = list(pcp.get_compounds(cids, 'cid', record_type='2d')) if cids else []

    # Preserve the standalone helper's strict and permissive missing-key modes.
    if inchikeys:
        for key, matches in iter_pubchem_matches(inchikeys):
            if not matches and critical:
                inchi = (inchi_mapper or {}).get(key, "")
                raise ValueError(f"Could not find compound with InChIKey {key} {inchi} in PubChem")
            if len(matches) > 1:
                warn(f"Multiple PubChem matches for {key}: selected CID {matches[0].cid} "
                     f"from {[compound.cid for compound in matches]}")
            compounds.append(matches[0] if matches else None)
    return compounds


class pubchem_handler(BaseModel):
    # isomeric_smiles:str|None=None
    #canonical_smiles:str|None=None
    connectivity_smiles:str|None=None
    isomeric_smiles:str|None=None
    iupac_name: str|None=None
    molecular_formula: str

    cid: int
    inchi: str
    inchikey: str
    synonyms: List[str]
    
    charge: int
    elements: List[str]
    molecular_weight: float|None=None
    bonds: List[dict]
class pubchem_handler(pubchem_handler):
    def __init__(self,input=None,**kwargs):
        if not input is None:
            assert isinstance(input, pcp.Compound)
            interesting_keys = ['connectivity_smiles', 'smiles', 'charge', 'elements', 'bonds', 'iupac_name',
                                'molecular_formula', 'molecular_weight', 'synonyms', 'cid', 'inchikey', 'inchi']
            # if hasattr(input, 'synonyms'):
            #     if input.synonyms is not None and len(input.synonyms)>0: interesting_keys+=['synonyms']
            tmp=time.time()
            kwargs=input.to_dict(properties=interesting_keys)
            kwargs['isomeric_smiles'] = kwargs.pop('smiles')
            #dic.update(input.to_dict(properties=['aids','synonyms','sids']))
            #keys_not_there=[k for k in interesting_keys if k not in dic.keys()]
            #if len(keys_not_there)>0: raise Exception(keys_not_there)
            #kwargs.update(dict([
            #    (k, dic[k]) for k in interesting_keys
            #]))
        super().__init__(**kwargs)
    def to_database_entry(self):
        # Get that into shape of compound_base
        keys=['charge','elements','bonds','molecular_formula','inchi','inchikey','iupac_name','molecular_weight',
              'isomeric_smiles']
        self_di=self.model_dump()
        
        kwargs=dict(
            source='pubchem', comments=None, multiplicity=1
        )
        kwargs.update(dict([
            (k,self_di[k]) for k in keys
        ]))

        comp=Compound_Base(**kwargs)
        return comp.model_dump()
