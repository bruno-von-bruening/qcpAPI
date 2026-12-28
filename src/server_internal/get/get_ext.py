from . import *
from orm_import.utils import get_object_for_tag
from orm_import.qcAPI_database import RecordStatus
from util.sql_util import get_primary_key_name, is_record_type

class return_data(myBaseModel):
    worker_id: str
    record_type: str
    record: SQLModel|List[SQLModel]
    sub_entries: Dict[str, SQLModel] = {}
    primary_keys: Dict[str, str] = {}

    def model_dump(self, *args, **kwargs):
        mod = super().model_dump(*args, **kwargs, exclude=['record', 'sub_entries'])
        mod['record'] = self.record.model_dump()
        mod['sub_entries'] = {
            k: v.model_dump() for k, v in self.sub_entries.items()
        }
        return mod

    def __init__(self, *args, **kwargs):
        assert 'record' in kwargs, "expected 'record' in keys"
        # Cast record to correct SQLModel type
        if isinstance(kwargs.get('record_type'), str):
            model = get_object_for_tag(kwargs['record_type'])
            if isinstance(kwargs['record'], dict):
                record = model(**kwargs['record'])
                # Partitioning IDs are constructed from the wire value before restoring the typed method.
                if model is ElectrostaticPartitioning:
                    record.method = model.model_fields["method"].annotation(record.method)
                kwargs['record'] = record
        # Cast sub_entries to correct SQLModel types
        if 'sub_entries' in kwargs and isinstance(kwargs['sub_entries'], dict):
            casted_sub_entries = {}
            for k, v in kwargs['sub_entries'].items():
                sub_model = get_object_for_tag(k)
                casted_sub_entries[k] = sub_model(**v) if isinstance(v, dict) else v
            kwargs['sub_entries'] = casted_sub_entries
        super().__init__(*args, **kwargs)

def get_objects(session, the_object, filters: dict={}):
    # Get all tables of the given type
    try:
        results= filter_db(session, object=the_object, filter_args=filters)
        return results
    except Exception as ex:
        message=f"Could not get the entries for property {the_object.__name__}: {ex}"
        raise Exception(message)
from orm_import.database_declaration import (
    Compound, Conformation, FCHK_File, ElectrostaticPartitioning,
    ISA_Weights, KLD, Distributed_Multipoles, Molecular_Polarizability, Wave_Function,
    grid_setup, ISD_SRF, DNS_ESP_SRF, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF,
)

@val_call
def make_production_data(data:return_data)->return_data:
    try:
        if is_record_type(data.record, Molecular_Polarizability):
            wfn=data.record.wave_function
            conf=wfn.conformation
            comp=conf.compound
            data.sub_entries.update({
                Wave_Function.__name__  : wfn,
                Compound.__name__       :comp,
                Conformation.__name__   :conf,
                Code.__name__          :data.record.code_entry,
            })
        elif is_record_type(data.record, Wave_Function):
            conformation = data.record.conformation
            data.sub_entries.update({
                Compound.__name__: conformation.compound,
                Conformation.__name__: conformation,
            })
        elif is_record_type(data.record, ElectrostaticPartitioning):
            fchk = data.record.wave_function.wave_function_file
            if fchk is None:
                raise ValueError(f"Missing FCHK file for {data.record.wave_function_id}")
            data.sub_entries[FCHK_File.__name__] = fchk
            data.sub_entries[Wave_Function.__name__] = data.record.wave_function
            if data.record.grid_setup is not None:
                data.sub_entries[grid_setup.__name__] = data.record.grid_setup
        # Both stockholder integrations require the solution, checkpoint and density grid.
        elif isinstance(data.record, (KLD, Distributed_Multipoles)):
            partitioning = data.record.partitioning
            if partitioning is None:
                raise ValueError(f"Missing partitioning for {data.record.partitioning_id}")
            wave_function = (data.record.wave_function if isinstance(data.record, Distributed_Multipoles)
                             else partitioning.wave_function)
            if wave_function is None:
                raise ValueError(f"Missing wavefunction for {partitioning.wave_function_id}")
            fchk = wave_function.wave_function_file
            if fchk is None:
                raise ValueError(f"Missing FCHK file for {partitioning.wave_function_id}")
            weights = partitioning.isa_weights
            if weights is None:
                raise ValueError(f"Missing ISA weights for {partitioning.id}")
            grid = data.record.grid_setup
            if grid is None:
                raise ValueError(f"Missing grid setup for {data.record.grid_id}")
            data.sub_entries.update({
                ElectrostaticPartitioning.__name__: partitioning,
                ISA_Weights.__name__: weights,
                Wave_Function.__name__: wave_function,
                FCHK_File.__name__: fchk,
                grid_setup.__name__: grid,
            })
        elif isinstance(data.record, (ISD_SRF, DNS_ESP_SRF, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF)):
            # Send the pinned producer and the numerical settings needed by this worker.
            data.sub_entries[Code.__name__] = data.record.code_entry
            if isinstance(data.record, DNS_ESP_SRF) and data.record.grid_setup is not None:
                data.sub_entries[grid_setup.__name__] = data.record.grid_setup

            # A statistics-only trial can be reconstructed from its original moment recipe.
            trial = data.record
            if isinstance(data.record, (DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF)):
                trial = data.record.dmp_map if isinstance(data.record, DMP_vs_DNS_ESP_SRF) else data.record.mol_map
                data.sub_entries[type(trial).__name__] = trial
                if trial.map_file is not None and not trial.series:
                    data.sub_entries[type(trial.map_file).__name__] = trial.map_file
                    trial = None

            # Include integrated moments in a trial or its statistics-only replay.
            if isinstance(trial, DMP_ESP_SRF) and trial.distributed_multipoles_id is not None:
                data.sub_entries[Distributed_Multipoles.__name__] = trial.distributed_multipoles

            # Native and integrated site tensors both have a stored nuclear-center sum.
            if isinstance(trial, DMP_ESP_SRF) and trial.series:
                source = trial.distributed_multipoles or trial.partitioning.distributed_multipoles
                if source is None:
                    raise ValueError(f"Missing distributed source for ESP {trial.id}")
                center = source.wave_function.conformation.center_of_nuclear_charge()
                total = next(item for item in source.molecular_multipoles if tuple(item.expansion_center) == center)
                data.sub_entries[type(total).__name__] = total.validated()

            # A molecular trial always has one source, including statistics-only replay.
            if isinstance(trial, MOL_ESP_SRF):
                source = trial.molecular_multipoles.validated()
                data.sub_entries[type(source).__name__] = source
                if source.distributed_multipoles_id is None:
                    wave = trial.molecular_multipoles.wave_function
                    for obj in (wave, wave.conformation, wave.conformation.compound):
                        data.sub_entries[type(obj).__name__] = obj
        #elif NAME_DISPOL == UNIQUE_NAME:
        #    production_data=dict(
        #        wfn_entry=record.wave_function,
        #        fchk_file_id=record.wave_function.wave_function_file.id,
        #        part=record.partitioning,
        #        part_weights=record.partitioning.isa_weights,
        #    )
        else:
            raise Exception(f"Do not know how to process property \'{type(data.record).__name__}\'")
        return data
    except Exception as ex:
        raise Exception(f"Error in getting necessary related data for production of {type(data.record).__name__}: {analyse_exception(ex)}")


def ready_jobs(query, model):
    # KLD can be queued before the fit publishes its weights.
    if model is KLD:
        return query.join(ElectrostaticPartitioning, KLD.partitioning_id == ElectrostaticPartitioning.id).join(
            ISA_Weights, ISA_Weights.id == KLD.partitioning_id
        ).where(ElectrostaticPartitioning.status > RecordStatus.failed)
    return query


def queued_jobs(session, query, model, limit):
    # Separate indexed lookups avoid sorting the whole table by a priority expression.
    ordered = ready_jobs(query, model).order_by(model.timestamp, model.id)
    jobs = session.exec(ordered.where(model.status == RecordStatus.pending).limit(limit)).all()
    if len(jobs) < limit:
        retry = ordered.where(model.status == RecordStatus.worker_lost)
        jobs.extend(session.exec(retry.limit(limit - len(jobs))).all())
    return jobs


@validate_call
def get_next_record(session, object, prop_args:my_dict={}):
    """ Get the next record to be processed
    if no unprocessed records are available break
    else create a worker
    propargs is a dict with key and target value
    - for_production: gathers all dependent information necessary to compute this property
    """

    
    ### GET THE RECORD
    # Check validity of the generic object
    keys=object.__dict__.keys()
    keys=[ k for k in keys if not k.startswith('_')]
    for mandatory_key in ['status', 'timestamp']+list(prop_args.keys()):
        if mandatory_key not in keys: raise Exception(f"Key {mandatory_key} not in available keys ({keys}) or {object}")

    # Apply the same selection and priority as the batch endpoint.
    from util.sql_util import filter_db_query
    query = filter_db_query(object, filter_args=prop_args)
    jobs = queued_jobs(session, query, object, 1)
    return jobs[0] if jobs else None

@validate_call
def create_worker(session,host_address, record):
    #   # in case no record was found start new threads for unfinished records (in case other workers are more powerful or a job is frozen)
    #   if isinstance(record, type(None)):

    #### Decide on continuation either break or create worker
    # Prepare new record and return it in case this fails send a signal
    try:
        # Create new worker
        timestamp = datetime.datetime.now().timestamp()
        # Preserve the batch claim format for single jobs too, independently of heartbeat time.
        owner = f"{host_address}/{type(record).__name__}/{record.id}"
        worker = Worker(hostname=owner, timestamp=timestamp)
        session.add(worker)

        # Update record
        record.timestamp = timestamp
        record.status = RecordStatus.running
        session.add(record)
        session.flush()
        worker_id=worker.id
        return worker_id
    except Exception as ex:
        raise Exception(f"Error while creating worker ({create_worker}): {analyse_exception(ex)}")


@val_call
def create_new_worker(session, request, property, method=None, for_production=True, record_id=None) -> dict | None:
        
    # Get the record and worker id for the next record
    try:
        UNIQUE_NAME=get_unique_tag(property)
        the_object=get_object_for_tag(UNIQUE_NAME)
        if UNIQUE_NAME not in {NAME_WFN, NAME_PART, NAME_IDSURF, NAME_ESPRHO, NAME_ESPDMP,
                               MOL_ESP_SRF.__name__, MOL_vs_DNS_ESP_SRF.__name__, NAME_ESPCMP, NAME_DISPOL, NAME_MOLPOL, KLD.__name__, Distributed_Multipoles.__name__}:
            raise ValueError(f"Cannot process property {property!r}")
        prop_args = {"method": method.lower()} if UNIQUE_NAME == NAME_PART and method else {}

        # Reserve the SQLite writer before selecting a pending job, including for untargeted claims.
        if record_id is not None:
            prop_args[get_primary_key_name(the_object)] = record_id
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        record = get_next_record(session, the_object, prop_args=prop_args)
        if record is None:
            session.rollback()
            return None

        # Commit the claim only once all requested job inputs are available.
        host_address = f"{request.client.host}:{request.client.port}"
        worker_id = create_worker(session, host_address, record)
        data = return_data(worker_id=str(worker_id), record=record, record_type=type(record).__name__)
        if for_production:
            data = make_production_data(data)

        # Serialize loaded inputs before the commit expires their ORM attributes.
        payload = data.model_dump()
        session.commit()
        return payload

    except Exception as ex:
        session.rollback()
        my_exception("Error in retrieving record and worker id:", ex)
