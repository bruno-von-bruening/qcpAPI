from pydantic import ConfigDict

from . import *


from .body import (
    get_url_func,
    post_populate,
    process_arguments,
)

from .populate_extension import (
    load_pubchem_data,
)
from util.requests import make_url
from qcp_objects.objects.properties import geometry

from util.util import exit
def open_file(f):
    try:
        data=load_json_or_yaml(f)
        return data
    except Exception as ex:
        exit(f"Could not process file \'{f}\' as json or yaml file:\n{ex}")

class MolPol_data(myBaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    ids: List[str]|Literal['all']='all' # wfn ids
    records: List[Molecular_Polarizability]=[ Molecular_Polarizability(blank=True) ]
    codes: List[dict] = []
    # def create_records(self)-> List[dict]:
    #     pass
    # def model_dump(self,**kwargs)-> dict:
    #     dic= super().model_dump(**kwargs)
    #     dic['approach']= self.approach if isinstance(self.approach, (Molecular_Polarizability.allowed_approaches,str)) else [ x for x in self.approach ]
    #     return dic
    def model_dump(self,**kwargs)-> dict:
        dic= super().model_dump(**kwargs)
        dic['records']= [ x.model_dump() for x in self.records ]
        return dic

@val_call
def get_kwargs_MolPol(files:List[pdtc_file], config_file:pdtc_file):
    """ Needs config file to get code entry for run_psi4 """
    data = [load_json_or_yaml(f) for f in files]
    if len(data)>1:
        raise NotImplementedError(f"Implement merging of multiple MolPol data files.")
    elif len(data)==0:
        checked_d=MolPol_data()
    else:
        try:
            checked_d=MolPol_data(**(data[0]))
        except Exception as ex:
            error=f"Could not process data from {files}:\n{ex}"
            dummy_file=f"dummy_molpol_data.yaml"
            with open(dummy_file,'w') as wr:
                yaml.safe_dump(MolPol_data().model_dump(), wr)
            error+=f"\nWrote dummy file as reference to \'{dummy_file}\'"
            raise Exception(error)
    
    try:
        from util.code_version import executable_version
        from server_external.client.util import get_python_exc_and_script
        python_exc,script=get_python_exc_and_script(config_file,'run_psi4')
        name, version = executable_version((python_exc, script))
        code = Code(code=name, reported_version=version)
        for rec in checked_d.records:
            rec.code_tag=code.tag
        checked_d.codes.append(code.model_dump())
    except Exception as ex:
        raise Exception(f"Could not generate code entry for run_psi4: {ex}")

    kwargs=checked_d.model_dump()

    return kwargs

@val_call
def main(
    filenames:List[file_pdtc],address, config_file:pdtc_file,
    prop:sqlmodel_meta|str, 
    method:str|None=None, 
    basis:str|None=None, 
    do_test=False
):
    """ Switch dependant on which property to compute"""
    if isinstance(prop, str):
        prop=get_object_for_tag(prop)

    if prop.__name__ == "KLD_calculation":
        return post_populate(make_url(address, "populate/KLD_calculation", {}), json={})

    content, content_file= ( process_arguments(filenames)
                            if len(filenames)>0 else (None, None) )
    func=get_url_func(prop)

    
    if prop==Compound:
        inchikey_tag='inchi_keys'
        from .populate_extension import load_pubchem_data
        if not content is None:
            assert inchikey_tag in content.keys(), f"Expected key \'{inchikey_tag}\' in \'{content_file}\'"
            inchi_keys=content[inchikey_tag]
        else: 
            exit(f"Provide a file in which you dropped a dictionary with key \'{inchikey_tag}\' that holds a list of inchikeys")

        compounds=load_pubchem_data(inchi_keys)
        kwargs=dict(records=compounds)
    elif prop==Conformation:
        records=[]
        if content is None:
            exit(f"No content provided, nothing todo.")
        elif isinstance(content, list):
            records+=content
        elif isinstance(content, dict):
            assert 'records' in content.keys(), f"Expected \'records\' in \'{content_file}\'"
            assert all( isinstance(x, dict) for x in content['records'] ), f"Expected list of dictionaries in \'records\' in \'{content_file}\'"
            records+=content['records']


        inchikey_to_inchi={}
        rec_ref=[]
        for rec in records:
            try:
                rec_ref+=[ Conformation(**rec) ]
            except Exception as ex: 
                from qcp_objects.objects.properties import geometry as geom_geom
                class conf_data(myBaseModel):
                    inchikey: str='auto'
                    geometry: str # Supposed to be a file
                    charge: int|None=None
                    multiplicity: int|None=None
                    _geometry: geom_geom|None=None
                    def __init__(self, source_file=None, **data):
                        if data.get('geometry'):
                            # replace any $ in geometry path with environment variables ($HERE is the dirname of the input file)
                            if re.match(r'\$HERE', data['geometry']):
                                if not source_file:
                                    raise Exception(f"Provided geometry path starts with $HERE but no source file provided to resolve it.")
                                else:
                                    data['geometry']=data['geometry'].replace('$HERE', os.path.dirname(source_file))
                            data['geometry']=os.path.expandvars(data['geometry'])
                        super().__init__(**data)
                    @property
                    def processed_inchikey(self):
                        inchi, inchikey=auto_inchi(geom=self.processed_geometry)
                        if self.inchikey.lower()=='auto':
                            return inchikey
                        else:
                            if inchikey!=self.inchikey:
                                warn(f"Provided inchikey \'{self.inchikey}\' does not match generated inchikey \'{inchikey}\' (inchi={inchi}) from geometry through rdkit (very usual) !")
                            return self.inchikey
                    @property
                    def processed_geometry(self):
                        if self._geometry is None:
                            if self.charge is None:
                                self.charge=0
                                warn(f"Setting default charge 0 for {self.geometry}")
                            if self.multiplicity is None:
                                self.multiplicity=1
                                warn(f"Setting default multiplicity 1 for {self.geometry}")

                            self._geometry=geom_geom(self.geometry, charge=self.charge, multiplicity=self.multiplicity)
                        self._geometry.units.LENGTH='BOHR'
                        return self._geometry

                    def to_conf_model(self):
                        return Conformation(
                            compound_id=self.processed_inchikey,
                            coordinates=self.processed_geometry.coordinates.reshape(-1),
                            elements=self.processed_geometry.atom_types,
                        )
                try:
                    conf=conf_data(**rec, source_file=content_file)
                    rec_ref+=[ conf.to_conf_model() ]
                except Exception as ex:
                    raise Exception(f"Could not generate record for {rec}: {ex}")
                inchikey_to_inchi.update( dict([ tuple([
                    conf.processed_inchikey, auto_inchi(geom=conf.processed_geometry)[0]
                    ]) ])  ) # needs to be reveresed

        # inchis=[ r.compound_id for r in rec_ref ]
        from receiver.get_request import get_row
        entries=get_row(address, 'compound', ids=list(set(inchikey_to_inchi.keys())) )
        existing_inchis=[ r[get_primary_key_name(Compound)] for r in json.loads(entries['json'])['record'] ]
        missing_inchis=[ x for x in inchikey_to_inchi.keys() if x not in existing_inchis ]

        from .populate_extension import load_pubchem_data
        if len(missing_inchis)>0:
            compounds=load_pubchem_data(missing_inchis, inchi_mapper=inchikey_to_inchi)


            opts, json_content= get_url_func(Compound)(records=compounds)
            request_body=f"populate/{get_unique_tag(Compound).lower()}"
            request_code=make_url(address, request_body, opts)
            print(f"Posting request code: {request_code}")

            post_populate(request_code, json=json_content)

        #json_content=dict(records=[x.model_dump() for x in rec_ref])        
        kwargs=dict(records=[x.model_dump() for x in rec_ref])
        
    elif prop==Wave_Function:
        #assert all([ os.path.isfile(x) for x in filenames ])
        #from util.type_helpers.data_types import Wave_Function_pass
        # filenames=[]

        if content is not None:
            try:
                assert isinstance(content, list), f"Expected list of level_of_theory entries in file \'{content_file}\'"
                assert all( isinstance(x, dict) for x in content), f"Expected list of dictionaries in file \'{content_file}\'"
                lots= [ Wave_Function(**x, blank=True) for x in content ]
            except Exception as ex: raise Exception(f"Could not process content of file \'{content_file}\' as {Wave_Function}:\n{ex}")
        else:
            lots=[]
        
        cnt=sum([ x is not  None for x in [method,basis] ])
        if cnt==0:
            pass
        elif cnt==1:
            exit(f"Provided only method or basis set but both needed to make wave function level of theory.")
        else: # cnt==2
            lots+=[ Wave_Function(method=method, basis=basis, blank=True)]

        # The ORM uses the producer tag when it generates the wave-function ID.
        if "code_tag" in Wave_Function.model_fields:
            from server_external.client.util import get_python_exc_and_script
            from util.code_version import populate_code_tag
            from util.config import load_worker_config

            default_tag = None
            if any(not lot.code_tag for lot in lots):
                if "run_psi4" in load_worker_config(config_file).environment:
                    default_tag = populate_code_tag(address, get_python_exc_and_script(config_file, "run_psi4"))
            for lot in lots:
                lot.code_tag = lot.code_tag or default_tag
        kwargs=dict(records=[ x.model_dump() for x in lots],conf_ids='all')
    elif prop==ElectrostaticPartitioning:
        kwargs=dict(method=method, basis=basis)
    elif prop==IsoDens_Surface:
        kwargs={}
    elif prop==RHO_ESP_Map:
        kwargs={}
    elif prop==DMP_ESP_Map:
        kwargs={}
    elif prop==DMP_vs_RHO_ESP_Map:
        kwargs={}
    elif prop==Group:
        kwargs=dict(content_file=content_file)
    elif prop==Distributed_Polarisabilities:
        kwargs={}
    elif prop==Molecular_Polarizability:
        kwargs=get_kwargs_MolPol(filenames, config_file)
    else:
        raise Exception(f"No case implemented for handling property {property}")

    
    opts, json_content= func(**kwargs)
    request_body=f"populate/{prop.__name__}"
    request_code=make_url(address, request_body, opts)
    print(f"Posting request code: {request_code}")

    post_populate(request_code, json=json_content)
