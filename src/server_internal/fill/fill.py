from .. import *
import uuid
from pathlib import Path

from .uploads import write_upload
from server_internal.writers import write_access
from server_internal.worker_claims import release_claim
from .fill_ext import fill_espdmp, fill_esprho, fill_idsurf, fill_part, fill_espcmp
from orm_import.result_provenance import record_result_version
from server_internal.summed_multipoles import refresh_sums
from orm_import.qcAPI_database import File_Model
from orm_import.database_declaration import (
    KLD, Molecular_Multipoles, Distributed_Multipoles, Molecular_Polarizability, Wave_Function, WFN_DATA,
    DMP_ESP_SRF, MOL_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF,
)
from util.esp_series import selections, stats_identity, trial_for


RANKED = (DMP_ESP_SRF, MOL_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF)


def validated_statistics(session, producer, key, children):
    # Validate the full set before writing any cutoff. Client IDs never select an existing statistic.
    name = producer.__name__ + "_Stats"
    model = get_object_for_tag(name)
    trial = trial_for(session.get(producer, key))
    expected = [stats_identity(trial, key, *pair) for pair in selections(trial)]
    values = children.get(name)
    if not isinstance(values, list):
        values = [values]
    if len(values) != len(expected):
        raise ValueError(f"Incomplete statistics for {name} {key}")
    rows = []
    for fields, identity in zip(values, expected, strict=True):
        if not fields or fields.get("id") is not None or any(fields.get(k) != v for k, v in identity.items()):
            raise ValueError(f"Unexpected statistics for {name} {key}")
        rows.append(model.model_validate(fields).model_dump())
    return {**children, name: rows}



def kill_the_worker(session,worker_id):
    # Kill worker
    worker = session.get(Worker, uuid.UUID(worker_id))
    if worker is None:
        raise HTTPException(HTTPStatus.PRECONDITION_FAILED, detail="Worker does not exist")
    session.delete(worker)

def link_side_result_archive(session, record, producer, producer_id):
    # Use the archive already uploaded by the worker that produced this result.
    if not hasattr(record, "status") or getattr(record, "side_result_from", None) != f"{producer.__name__}%{producer_id}":
        return
    source_model = get_object_for_tag(f"{producer.__name__}_Run_Files")
    source = session.get(source_model, producer_id)
    if source is None:
        raise ValueError(f"Missing run archive for {record.side_result_from}")

    # Newly inserted side results may have a database-assigned primary key.
    session.flush()
    target_model = get_object_for_tag(f"{type(record).__name__}_Run_Files")
    key = {get_primary_key_name(target_model): get_primary_key(record)}
    session.merge(target_model(**key, **source.model_dump(include=set(File_Model.model_fields))))


@val_call
def wrapper_gen_fill(entry, session, worker_id, property, tracker, version_key: str, sub_entries=None, stats_only=False):
    successful_run = entry["status"] == RecordStatus.succeeded
    producer = get_object_for_tag(property)
    producer_id = entry[get_primary_key_name(producer)]

    @val_call
    def fill(tracker,the_object:SQLModelMetaclass, entry:dict|List[dict], lead=True):
        """
        lead means that is a core object and not a dependant (e.g. outsourced file or data table )
        """

        def for_single(entry:dict):
            try:
                prim_key= get_primary_key_name(the_object)
                id=entry[prim_key]
                # Only serialize fields involved in the uniqueness lookup.
                if hasattr(the_object, "job_key"):
                    unique_sets = [set(the_object.job_key())]
                else:
                    unique_sets = the_object.unique_sets() if hasattr(the_object, "unique_sets") else []
                prev_record = None
                if len(unique_sets) == 1:
                    key = the_object(**entry).model_dump(include=unique_sets[0])
                    prev_record = session.exec(select(the_object).filter_by(**key)).one_or_none()
                elif unique_sets:
                    prev_record = the_object.check_for_unique(session, entry)

                if prev_record is None and id is not None:
                    prev_record = session.get(the_object, id)
                
                if lead:
                    if prev_record is None:
                        raise HTTPException(status_code=HTTPStatus.CONFLICT, detail="Record does not exist")
                    if prev_record.status == RecordStatus.succeeded:
                        raise HTTPException(status_code=HTTPStatus.NO_CONTENT, detail="Record already converged")
            except HTTPException as ex: raise ex
            except Exception as ex: my_exception(f"Problem in finding previous record for {the_object.__name__}",ex)

            try:
                if 'status' in entry.keys():
                    fill=( entry['status'] == RecordStatus.succeeded )
                else: fill=False
                record=the_object(**entry, fill=fill)
                # Normalize JSON-backed moment fields before SQLAlchemy persists them.
                if the_object is Molecular_Multipoles:
                    record = record.validated()
                converged_key='status'
                if hasattr(record, converged_key):
                    record_status=getattr(record, 'status')
                    assert record_status in [RecordStatus.succeeded,RecordStatus.failed], f"Unexpected status, {record_status}"
            except Exception as ex: my_exception(f"Problem in data of record {the_object}", ex)
                #record.warnings=json.dumps( json.loads(record.warnings)+warnings )
                
            if prev_record is not None:
                try:
                    new_id=getattr(record, get_primary_key_name(the_object))
                    old_id=getattr(prev_record, get_primary_key_name(the_object))
                    if new_id is None: setattr(record,get_primary_key_name(the_object),old_id)
                    elif new_id!=old_id: raise Exception(f"Primary key of {type(record).__name__} cannot be changed (old: {old_id} (type={type(old_id)}), new: {new_id} (type={type(new_id)}))") 

                    # Take care of status (recognize if it should be filled by another)
                    if hasattr(record, 'status'):
                        if prev_record.status==RecordStatus.no_run_intended:
                            if record.status in [RecordStatus.succeeded, RecordStatus.filled_by_another]:
                                record.status=RecordStatus.filled_by_another
                    record = update_record(session, prev_record, record, commit=False)
                except Exception as ex: my_exception(f"Problem in updating record",ex)
            else:
                try:
                    session.add(record)
                except Exception as ex: my_exception(f"Problem in creating record",ex)

            # Link the side result within the lead job's transaction.
            if not lead:
                link_side_result_archive(session, record, producer, producer_id)

            # Attribute the stored row only when the producing calculation succeeded.
            if successful_run and getattr(record, "status", RecordStatus.succeeded) in (
                RecordStatus.succeeded, RecordStatus.filled_by_another,
            ):
                record_result_version(session, record, version_key)
                if the_object is Distributed_Multipoles:
                    refresh_sums(session, record, version_key)
        
        if isinstance(entry, dict):
            for_single(entry)
        elif isinstance(entry, list):
            [ for_single(e) for e in entry ]

        return tracker
    @val_call
    def fill_sub_entries(tracker,sub_entries:dict):
        try:
            for k,v in sub_entries.items():
                the_model=get_object_for_tag(k)
                if the_model is WFN_DATA:
                    parent = {Wave_Function: producer_id, Molecular_Polarizability: entry.get("wfn_id")}.get(producer)
                    data = WFN_DATA.model_validate(v)
                    if not successful_run or data.wave_function_id != parent:
                        raise ValueError("Invalid WFN_DATA parent")
                    v = data.model_dump()
                tracker=fill(tracker, the_model, v, lead=False)
        except Exception as ex: my_exception(f"Problem in filling sub_entries:",ex)

    # Preserve the precondition error for uploads from an expired claim.
    kill_the_worker(session=session, worker_id=worker_id)

    try:
        UNIQUE_NAME=get_unique_tag(property)
        warnings=[]
        if producer in RANKED and successful_run:
            sub_entries = validated_statistics(session, producer, producer_id, sub_entries or {})
        if UNIQUE_NAME==NAME_PART:
            the_model=get_object_for_tag(UNIQUE_NAME)
            # Failed calculations can still supply a summary of warnings and errors.
            if sub_entries or entry['status'] == RecordStatus.succeeded:
                tracker=fill_part(session, tracker, the_model, entry, sub_entries, version_key)
            tracker=fill(tracker, the_model, entry)
        elif producer is Distributed_Multipoles:
            # A standalone evaluation fills its own row and cannot replace native moments.
            job = session.get(producer, producer_id)
            if job is None or job.side_result_from != "none" or any(
                    entry.get(key) != getattr(job, key) for key in producer.job_key()):
                raise ValueError("Unexpected distributed multipole job identity")
            if successful_run:
                producer.model_validate(entry)
            fill_sub_entries(tracker, sub_entries)
            tracker = fill(tracker, producer, entry)
        elif NAME_DISPOL == UNIQUE_NAME or UNIQUE_NAME == "KLD":
            the_model=get_object_for_tag(UNIQUE_NAME)
            #if entry['status']==RecordStatus.succeeded and sub_entries is not None:
            fill_sub_entries(tracker, sub_entries)
            tracker=fill(tracker, the_model, entry)
        elif NAME_WFN == UNIQUE_NAME:
            the_model=get_object_for_tag(UNIQUE_NAME)
            fill_sub_entries(tracker, sub_entries)
            tracker=fill(tracker, the_model, entry)
        elif UNIQUE_NAME==NAME_IDSURF:
            the_model=get_object_for_tag(UNIQUE_NAME)
            fill_sub_entries(tracker, sub_entries)
            tracker=fill(tracker, the_model, entry)
        elif NAME_ESPRHO==UNIQUE_NAME:
            the_model=get_object_for_tag(UNIQUE_NAME)
            fill_sub_entries(tracker, sub_entries)
            tracker=fill(tracker, the_model, entry)
        elif NAME_ESPDMP==UNIQUE_NAME:
            the_model=get_object_for_tag(UNIQUE_NAME)
            fill_sub_entries(tracker, sub_entries)
            tracker=fill(tracker, the_model, entry)
        elif UNIQUE_NAME in (NAME_ESPCMP, "MOL_ESP_SRF", "MOL_vs_DNS_ESP_SRF"):
            the_model=get_object_for_tag(UNIQUE_NAME)
            fill_sub_entries(tracker, sub_entries)
            tracker=fill(tracker, the_model, entry)
        elif NAME_MOLPOL == UNIQUE_NAME:
            the_model=get_object_for_tag(UNIQUE_NAME)
            fill_sub_entries(tracker, sub_entries)
            tracker=fill(tracker, the_model, entry)
        else:
            raise Exception(f"Unkown property \'{UNIQUE_NAME}\'")
        # A statistics-only rerun must not expose the previous calculation's map.
        if successful_run and stats_only and producer in RANKED:
            if not sub_entries or producer.__name__ + "_Stats" not in sub_entries:
                raise ValueError("Missing surface statistics")
            previous = session.get(get_object_for_tag(producer.__name__ + "_File"), producer_id)
            if previous is not None:
                session.delete(previous)

        # Publish the lead result, summary, side archive links and worker release together.
        session.commit()
        return tracker
    except HTTPException as ex:
        session.rollback()
        if ex.status_code == HTTPStatus.NO_CONTENT:
            # Another worker already finished the job. Release this claim as well.
            kill_the_worker(session, worker_id)
            session.commit()
        raise
    except Exception as ex:
        session.rollback()
        my_exception(f"Could not execute {wrapper_gen_fill}:",ex)


from util.config import qcAPI_storage_info
def add_upload_functions(app, SessionDep,
    storage_info: qcAPI_storage_info # Information about storage    
):
    """ Http requests to be added to app """

    @app.put("/fill/{property}/{worker_id}", dependencies=[write_access])
    def fill(
        data: dict, 
        worker_id: str, 
        property: str, 
        session: SessionDep, request: Request,
    ):
        try:

            @val_call
            def process_data(data:dict) -> Tuple[dict, dict|List[dict]]:
                entry_key='main_record'
                sub_key='sub_entries'

                assert entry_key in data.keys(), f"Expected \'{entry_key}\', got {list(data.keys())}"
                entry=data[entry_key]
                assert isinstance(entry, dict), f"Expected dictionary as entry!"
                
                if not sub_key in data.keys():
                    sub_entries=None
                else:
                    sub_entries=data[sub_key]
                    # Check
                    if sub_entries is None:
                        pass
                    elif isinstance(sub_entries, dict):
                        def is_okay(v):
                            if isinstance(v, dict): return True
                            elif isinstance(v, list): return all(isinstance(vi, dict) for vi in v)
                            elif v is None: return True
                            else: return False
                        assert all( is_okay(v) for k,v in sub_entries.items() ), f"Expected dictionary (or list of dictionaries) of dictionaries, got:\n{sub_entries}"
                    else: raise Exception(f"Unexpected datatype for sub entries ({type(sub_entries)}): {sub_entries}")

                return entry, sub_entries


            tracker=track_http_request()

            entry, sub_entries=process_data(data)

            # Apply the ORM result rules to KLD submissions from any worker.
            if get_object_for_tag(property) is KLD:
                try:
                    entry = KLD.model_validate(entry).model_dump(mode="json")
                except ValueError as ex:
                    raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, str(ex)) from ex
            # Serialize ownership checks and the result update with concurrent claims.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            tracker=wrapper_gen_fill(entry, session, worker_id, property, tracker,
                                     request.app.state.version_key, sub_entries=sub_entries,
                                     stats_only=data.get("stats_only") is True)

            return tracker.dump()
        #except HTTPException as ex:
        #    raise HTTPException(HTTPStatis.INTERNAL_SERVER_ERROR,ex)
        except HTTPException as ex:
            raise HTTPException(ex.status_code, ex.detail)
        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed request: {analyse_exception(ex)}")
    @app.post("/kill_worker/{worker_id}", dependencies=[write_access])
    def kill_worker(
        worker_id: str,
        session: SessionDep, request: Request,
    ):
        try:
            tracker=track_http_request()

            # An interrupted single run must release its row as well as its worker.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            worker = session.get(Worker, uuid.UUID(worker_id))
            if worker is not None:
                release_claim(session, worker)
            session.commit()
            return tracker.dump()
        except HTTPException as ex:
            raise HTTPException(ex.status_code, ex.detail)
        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed request: {analyse_exception(ex)}")

    def publish_file(session, staged, model, key, worker_id):
        # Direct clients upload before /fill. Check the claim before replacing a file.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if worker_id is not None and session.get(Worker, worker_id) is None:
            raise HTTPException(HTTPStatus.PRECONDITION_FAILED, "Worker claim expired")
        session.merge(staged[0].publish(model, key))
        session.commit()

    @app.post("/upload_file/{the_property}/{id}")
    async def upload_file(
        the_property: str, 
        id: str,
        session: SessionDep, request: Request,
        file: UploadFile = File(...),
        worker_id: uuid.UUID | None = None,
    ):
        try:
            tracker=track_http_request()

            #UNIQUE_NAME=get_unique_tag(the_property)
            the_model=get_object_for_tag(the_property)
            assert issubclass( the_model, File_Model ), f"{the_model} is not a subclass of {File_Model}"

            await write_upload(request, session, storage_info, [file], publish_file, the_model, id, worker_id)

            return tracker.dump()
        except HTTPException as ex:
            raise HTTPException(ex.status_code, ex.detail)
        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed request: {str(ex)}")

    
    return app
