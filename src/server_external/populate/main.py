from util.producers import PartitionMethod, Producer, choose_partition_code, partition_method
from pydantic import ConfigDict

from . import *


from .body import (
    get_url_func,
    post_populate,
    population_inputs,
    process_arguments,
)

from .populate_extension import (
    PopulationWarningReport,
)
from urllib.parse import urlencode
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

    ids: List[str]|Literal['all', 'inherit_all']='inherit_all' # wfn ids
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
def get_kwargs_MolPol(data, content_file, config_file:pdtc_file):
    """ Needs config file to get code entry for run_psi4 """
    parent_selector = data.pop("wfn_id", None) if isinstance(data, dict) else None
    if parent_selector is not None and ("ids" in data or not (parent_selector == "inherit_all" or isinstance(parent_selector, list))):
        raise ValueError("Use wfn_id with inherit_all or a list of IDs")
    if data is None:
        checked_d=MolPol_data()
    else:
        try:
            checked_d=MolPol_data(**data)
        except Exception as ex:
            error=f"Could not process data from {content_file}:\n{ex}"
            dummy_file=f"dummy_molpol_data.yaml"
            with open(dummy_file,'w') as wr:
                yaml.safe_dump(MolPol_data().model_dump(), wr)
            error+=f"\nWrote dummy file as reference to \'{dummy_file}\'"
            raise Exception(error)
    
    try:
        from util.code_version import executable_version
        from server_external.client.util import get_python_exc_and_script
        python_exc, script = get_python_exc_and_script(config_file, Producer.PSI4)
        name, version = executable_version((python_exc, script))
        code = Code(code=name, reported_version=version)
        for rec in checked_d.records:
            rec.code_tag=code.tag
        checked_d.codes.append(code.model_dump())
    except Exception as ex:
        raise Exception(f"Could not generate code entry for run_psi4: {ex}")

    kwargs=checked_d.model_dump()
    if parent_selector is not None:
        kwargs["wfn_id"] = parent_selector

    return kwargs

def build_job_payload(content, method, basis):
    """Build the request body from CLI defaults or explicit YAML records."""
    # Without a file, the server chooses eligible parents for these inputs.
    if content is None:
        return {"method": method, "basis": basis}

    # Copy each explicit record so adding producer tags preserves the caller's input.
    records = content.get("records") if isinstance(content, dict) else content
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        raise ValueError("Supply a list of job inputs or a mapping containing records")
    return {"records": [row.copy() for row in records]}


def producer_tag(address, command, plan):
    from util.code_version import executable_version, populate_code_tag

    # Preview new producers in the same transaction as the jobs that use them.
    if plan is None:
        return populate_code_tag(address, command)
    name, version = executable_version(command)
    data = dict(code=name, reported_version=version)
    plan.append(dict(table="Code", payload=data))
    return Code(**data).tag


def fill_job_code_tags(payload, selection, address, config, method, plan=None):
    """Fill missing code_tag fields with the registered producer's tag, in place."""
    from server_external.client.util import PROPERTY_WORKERS, get_python_exc_and_script
    from util.dependency_envo import check_dependencies

    # Validate the selection even when an explicit tag skips producer lookup.
    prop = selection.model
    by_producer = {}
    for inputs in payload.get("records", [payload]):
        requested_method = inputs.get("method") or method
        selection.validate_method(requested_method)
        if inputs.get("code_tag"):
            continue

        producer = PROPERTY_WORKERS[prop][0]
        # A mixed request can include CamCASP and Horton fits.
        if prop is ElectrostaticPartitioning:
            producer = choose_partition_code(requested_method or "")
        by_producer.setdefault(producer, []).append(inputs)

    # Check and register only the producers used by this request.
    check_dependencies(config, workers=by_producer)
    for producer, records in by_producer.items():
        command = get_python_exc_and_script(config, producer)
        tag = producer_tag(address, command, plan)
        for inputs in records:
            inputs["code_tag"] = tag

    # KLD has its own producer, even when the fit comes from CamCASP.
    if prop is ElectrostaticPartitioning and any(
        partition_method(row.get("method") or method or "") != PartitionMethod.GDMA
        for row in payload.get("records", [payload])
    ):
        command = get_python_exc_and_script(config, Producer.DENSITY)
        payload["kld_code_tag"] = producer_tag(address, command, plan)


@val_call
def main(
    filenames:List[file_pdtc],address, config_file:pdtc_file,
    prop:sqlmodel_meta|str|List[str],
    method:str|None=None, 
    basis:str|None=None, 
    do_test=False, force=False, force_code=False, force_settings=False, preview=False
):
    """Translate population files into requests for the selected table.

    Calculation jobs can be queued from defaults or explicit records. Compound
    input lists PubChem keys. Conformation input supplies inline coordinates or
    geometry files and may require a separate request to create parent compounds.
    The remaining table-specific branches prepare arguments for the shared POST.
    """
    names = prop if isinstance(prop, list) else [prop]
    plan = [] if preview else None
    for selection, sources in population_inputs(names, filenames).items():
        submit_table(selection, sources, address, config_file, method, basis, force, force_code, force_settings, plan)

    # A separate endpoint ensures older servers cannot silently ignore the preview flag.
    if preview:
        post_populate(f"{address}/population_preview", json=plan)


def submit_table(selection, sources, address, config_file, method, basis, force, force_code=False,
                 force_settings=False, plan=None):
    # Keep parent and child requests in CLI order for multi-table previews.
    def submit(table, payload, **options):
        if plan is not None:
            plan.append(dict(table=table, payload=payload, **options))
            return
        query = "?" + urlencode(options, doseq=True) if options else ""
        return post_populate(f"{address}/populate/{table}{query}", json=payload)

    # Grid setup accepts multiple independent settings dictionaries.
    prop = selection.model
    if prop is not ElectrostaticPartitioning:
        force = force or force_code
    if prop.__name__ == "grid_setup":
        records = []
        for _, content in sources or [(None, None)]:
            if content is None:
                content = {}
            records.extend(content.get("records", [content]) if isinstance(content, dict) else content)
        return submit(prop.__name__, {"records": records})

    # Models with job_key() expose the unique job columns used by the shared population routine.
    content, content_file = process_arguments(sources)
    if hasattr(prop, "job_key"):
        payload = build_job_payload(content, method, basis)
        fill_job_code_tags(payload, selection, address, config_file, method, plan)
        options = dict(force=force)
        if prop is ElectrostaticPartitioning:
            options.update(force_code=force_code, force_settings=force_settings)
        return submit(prop.__name__, payload, **options)
    if prop is Distributed_Polarisabilities:
        payload = build_job_payload(content, method, basis) if content is not None else {}
        return submit(prop.__name__, payload)
    if prop is Group:
        records = content.get("records", [content]) if isinstance(content, dict) else content
        return submit(prop.__name__, {"records": records})
    # Keep the input filename so geometry paths and diagnostics refer to the user's YAML.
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
        # Accept either a YAML list or the same list under a records key.
        records=[]
        if content is None:
            exit(f"No content provided, nothing todo.")
        elif isinstance(content, list):
            records+=content
        elif isinstance(content, dict):
            assert 'records' in content.keys(), f"Expected \'records\' in \'{content_file}\'"
            assert all( isinstance(x, dict) for x in content['records'] ), f"Expected list of dictionaries in \'records\' in \'{content_file}\'"
            records+=content['records']


        # Several geometry records can share one parent compound and one PubChem lookup.
        inchikey_to_inchi={}
        geometry_sources = {}
        report = PopulationWarningReport()
        default_charge = []
        default_multiplicity = []
        invalid_records = []
        mismatches = {"major": [], "minor": []}
        validated_inputs = []
        for record_number, rec in enumerate(records, start=1):
            source = f"{content_file} record {record_number}"
            # Inline ORM records already carry the parent ID. Geometry-file records need RDKit.
            if not isinstance(rec, dict) or "coordinates" in rec or "geometry" not in rec:
                try:
                    # Send the checked geometry and ID together so the server preserves its frame.
                    validated_inputs.append(Conformation(**rec).model_dump())
                except Exception as ex:
                    invalid_records.append(f"{source}: {ex}")
                continue
            else:
                from qcp_objects.objects.properties import geometry as geom_geom
                class conf_data(myBaseModel):
                    """Resolve a geometry file relative to its population YAML and load it on demand."""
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
                                directory = os.path.dirname(os.path.abspath(source_file))
                                data['geometry'] = data['geometry'].replace('$HERE', directory, 1)
                            data['geometry']=os.path.expandvars(data['geometry'])
                        super().__init__(**data)
                    @property
                    def processed_geometry(self):
                        if self._geometry is None:
                            if self.charge is None:
                                self.charge=0
                                default_charge.append(f"{source} ({self.geometry})")
                            if self.multiplicity is None:
                                self.multiplicity=1
                                default_multiplicity.append(f"{source} ({self.geometry})")

                            self._geometry=geom_geom(self.geometry, charge=self.charge, multiplicity=self.multiplicity)
                        self._geometry.units.LENGTH='BOHR'
                        return self._geometry

                try:
                    # Derive both identifiers once from the geometry used for population.
                    conf = conf_data(**rec, source_file=content_file)
                    geom = conf.processed_geometry
                    inchi, generated_key = auto_inchi(geom=geom)

                    # RDKit reads angstroms. Store the coordinates in the database's bohr units.
                    geom.units.LENGTH = "BOHR"
                    key = generated_key if conf.inchikey.lower() == "auto" else conf.inchikey
                    raw = dict(compound_id=key, coordinates=geom.coordinates.reshape(-1).tolist(),
                               elements=geom.atom_types)
                    validated_inputs.append(Conformation(**raw).model_dump())
                except Exception as ex:
                    invalid_records.append(f"{source} ({rec.get('geometry')}): {ex}")
                    continue

                # The first InChIKey block encodes the molecular skeleton.
                source = f"{content_file} record {record_number} ({conf.geometry})"
                if key != generated_key:
                    same_connectivity = key.partition("-")[0] == generated_key.partition("-")[0]
                    severity = "minor" if same_connectivity else "major"
                    mismatches[severity].append(f"{source}: supplied {key}, RDKit {generated_key} ({inchi})")

                # Keep the geometry locations for any subsequent PubChem lookup errors.
                inchikey_to_inchi[key] = inchi
                geometry_sources.setdefault(key, []).append(source)

        # Report default values and each mismatch severity once before the lookups.
        report.write("Assumed charge 0", default_charge)
        report.write("Assumed multiplicity 1", default_multiplicity)
        for severity, comparison in (("major", "differs"), ("minor", "matches")):
            report.write(f"{severity.upper()} RDKit InChIKey mismatches (connectivity block {comparison})",
                         mismatches[severity])

        if invalid_records:
            report.write("Invalid conformation records", invalid_records)
            raise ValueError(f"Population aborted for {len(invalid_records)} invalid conformation records. "
                             f"Details in {report.path}")

        # Create missing parent compounds before posting any child conformations.
        from receiver.get_request import get_row
        missing_inchis = []
        if inchikey_to_inchi:
            entries = get_row(address, 'compound', ids=list(inchikey_to_inchi))
            existing = {r[get_primary_key_name(Compound)] for r in json.loads(entries['json'])['record']}
            missing_inchis = [key for key in inchikey_to_inchi if key not in existing]

        from .populate_extension import load_pubchem_data
        if len(missing_inchis)>0:
            compounds=load_pubchem_data(missing_inchis, inchi_mapper=inchikey_to_inchi, sources=geometry_sources,
                                       report=report)


            opts, json_content= get_url_func(Compound)(records=compounds)
            submit(get_unique_tag(Compound).lower(), json_content, **opts)

        kwargs = dict(records=validated_inputs)
        
    elif prop==Wave_Function:
        conf_ids = "all"
        if isinstance(content, dict):
            conf_ids = content.get("ids", "inherit_all")
            content = content["records"]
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
            from util.config import load_worker_config

            default_tag = None
            if any(not lot.code_tag for lot in lots):
                if Producer.PSI4 in load_worker_config(config_file).environment:
                    default_tag = producer_tag(address, get_python_exc_and_script(config_file, Producer.PSI4), plan)
            for lot in lots:
                lot.code_tag = lot.code_tag or default_tag
        kwargs=dict(records=[ x.model_dump() for x in lots],conf_ids=conf_ids)
    elif prop==Molecular_Polarizability:
        kwargs=get_kwargs_MolPol(content, content_file, config_file)
    else:
        raise Exception(f"No case implemented for handling property {property}")

    
    # Each table's URL helper separates the query parameters from the JSON body.
    opts, json_content= func(**kwargs)
    if force and prop in (Wave_Function, Molecular_Polarizability):
        opts["force"] = True
    submit(prop.__name__, json_content, **opts)
