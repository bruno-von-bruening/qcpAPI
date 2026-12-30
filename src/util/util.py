from . import *
from util.import_helper import *

import rdkit.Chem as rdchem
from rdkit.Chem import rdDetermineBonds, rdmolops

from .auxiliary import my_exception, analyse_exception
from typing import Literal, Union, Dict, List, Tuple

from functools import partial
import os, subprocess
from enum import Enum

from qcp_global_utils.encoding_and_conversion.encoding import element_symbol_to_nuclear_charge, nuclear_charge_to_element_symbol
from qcp_global_utils.encoding_and_conversion.constants import BOHR, BOHR_TO_ANGSTROM, ANGSTROM_TO_BOHR
from qcp_global_utils.pydantic.pydantic import file as pdtc_file, directory as pdtc_directory

FAVICON_KEY='QCAPI_FAVICON'


NAME_BSISA='bsisa'
NAME_LISA='lisa'
NAME_GDMA='gdma'
NAME_MBIS='mbis'


from rdkit import Chem
from qcp_objects.objects.properties import geometry



@val_call
def auto_inchi_hidden(coordinates:List[Tuple[float,float,float]]|geometry, atom_types:List[str], charge:int=0):
    """ Needs to be in anstrom!"""
    #https://www.rdkit.org/docs/source/rdkit.Chem.inchi.html
    mol_block=f"{len(coordinates)}\n\n"
    for ty,coor in zip( atom_types, coordinates):
        fac=BOHR_TO_ANGSTROM
        coor=[f"{x:.8f}" for x in coor]
        mol_block+=f"{ty} {' '.join(coor)}\n"

    
    raw_mol=rdchem.MolFromXYZBlock(mol_block)
    for atom in raw_mol.GetAtoms():
        atom.SetNoImplicit(True)
    rdchem.SanitizeMol(
        raw_mol     ,
        sanitizeOps=rdchem.SanitizeFlags.SANITIZE_ALL
                    ^ rdchem.SanitizeFlags.SANITIZE_ADJUSTHS
    )

    from rdkit.Chem import rdDetermineBonds
    rdmol = Chem.Mol(raw_mol)
    rdDetermineBonds.DetermineConnectivity(rdmol)

    if rdmol.GetNumAtoms() == 1:
        auto_inchi = f'InChI=1S/{rdmol.GetAtomWithIdx(0).GetSymbol()}'
        if charge != 0:
            # Get the charge: e.g. InChI=1S/Mg/q+2 (including sign!)
            auto_inchi += f"/q{charge:+d}"
        auto_inchi_key = Chem.InchiToInchiKey(auto_inchi)
    else:
        auto_inchi = rdchem.inchi.MolToInchi(rdmol)
        auto_inchi_key = rdchem.inchi.MolToInchiKey(rdmol)


    return auto_inchi, auto_inchi_key



@val_call
def auto_inchi(
    coordinates: List[Tuple[float, float, float]] = None,
    atom_types: List[str] = None,
    charge: int|None = None,
    geom: geometry = None,
):
    """
    Higher-level function to generate InChI and InChIKey.
    Accepts either (coordinates, atom_types, charge) or a geometry object.
    """
    if geom is not None:
        geom.units.LENGTH = 'ANGSTROM'
        assert charge is None or charge==geom.charge, f"Charge do not agree {charge} {geom.charge}"
        return auto_inchi_hidden(geom.coordinates, geom.atom_types, geom.charge)
    elif coordinates is not None and atom_types is not None:
        assert charge is not None, f"Provide charge explicitly when coordinates are provided"
        return auto_inchi_hidden(coordinates, atom_types, charge)
    else:
        raise ValueError("Provide either a geometry object or both coordinates and atom_types.")


print_flush = partial(print, flush=True)

@validate_call
def make_lower(string:str):
    return string.lower()
part_method_choice=Annotated[ Literal['isa','mbis','lisa','gisa','gdma','bsisa'], BeforeValidator(make_lower)]



def make_dir(jobname, base_dir=None ):
    # Make a directory (designated by job name) to run the changes within
    if isinstance(base_dir,type(None)):
        base_dir=os.getcwd()
    check_dir_exists(base_dir)
    target_dir=os.path.join(base_dir,jobname)
    # over write if already exists
    if os.path.isdir(target_dir):
        print(f"Removing directory {target_dir} in order to create a new one")
        p=subprocess.Popen(f"rm -r {target_dir}", shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = p.communicate()
        assert p.returncode==0, f"Could not remove directory {target_dir}"

    os.mkdir(target_dir)
    return target_dir

def check_dir_exists(dir):
    hostname=os.uname()[1]
    assert os.path.isdir(dir), f"Cannot find target directory \'{dir}\' in respect to {hostname}:{os.getcwd()}"

def check_response(response):
    status_code=response.status_code






from util.environment import directory, file
@validate_call
def link_file(source:file, target:directory=os.getcwd()):
    link_file='ln_'+os.path.basename(source)
    cop=sp.Popen(f"ln -s {source} {link_file}", shell=True)
    cop.communicate()
    return link_file

@validate_call
def copy_file(
    source:file, link:bool=False, target:directory=os.getcwd()
) -> file:
    """ Copy source to target, if link provided instead of copying link"""
    if os.path.realpath(os.path.dirname(source))==os.path.realpath(target):
        return source
    else:
        if link:
            copied_file=link_file(source, target)
        else:
            copied_file=os.path.basename(source)
            shutil.copy(source, os.path.join(target,copied_file))
        return copied_file






@val_call
def exit(msg:str):
    print(msg)
    sys.exit(1)
