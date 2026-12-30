import json

from util.producers import HORTON_METHODS
from .. import *
from orm_import.result_provenance import record_result_version
from server_internal.summed_multipoles import refresh_sums
from sqlmodel import select


def store_moments(session, values, parent):
    # Native moments are owned by the partitioning, even when result IDs diverge.
    origin = f"ElectrostaticPartitioning%{parent['id']}"
    previous = session.exec(select(Distributed_Multipoles.id).where(
        Distributed_Multipoles.partitioning_id == parent["id"],
        Distributed_Multipoles.side_result_from == origin,
    )).one_or_none()
    result = Distributed_Multipoles.model_validate(dict(
        values, id=previous, side_result_from=origin, status=RecordStatus.succeeded,
        partitioning_id=parent["id"], wave_function_id=parent["wave_function_id"],
        code_tag=parent["code_tag"], grid_id=parent.get("grid_id"),
        timestamp=parent["timestamp"], max_rank=max(values["ranks"]),
    ))
    return session.merge(result)


@validate_call
def get_previous_record_wrap(session, object, id: str|int):
    """ Get the previous record.
    If the record the calculation has been started with does not exist anymore then there is something wrong
    If it is already converged we will not overwrite it
    """
    old_record=get_prev_record(session, object, id)
    if old_record is None:
        raise HTTPException(status_code=HTTPStatus.CONFLICT, detail="Record does not exist")
    if old_record.status == RecordStatus.succeeded:
        raise HTTPException(status_code=HTTPStatus.NO_CONTENT, detail="Record already converged")
    return old_record

@validate_call
def get_run_data(entry:dict):
    try:
        run_data_key='run_data'
        assert run_data_key in entry.keys(), f"Expected key \'{run_data_key}\' in entry!"
        run_data=entry[run_data_key]
        del entry[run_data_key]

        run_info_key='run_info'
        if run_info_key in entry.keys():
            del entry[run_info_key]

        return entry, run_data
    except Exception as ex: my_exception(f"Problem in processing run_data:", ex)

@validate_call
def get_from_run_data(data:dict, keys: List):
    found=[]
    for key in keys:
        if not key in data.keys(): 
            raise Exception(f"Excepted key \'{key}\' but found {data.keys()}")
        else:
            found.append(data[key])
    return found

def fill_idsurf(session, entry):
    object=ISD_SRF
    id=entry['id']
    old_record=get_previous_record_wrap(session, object, id)

    run_data=entry['run_data']
    surface_file=run_data['surface_file']
    surface_file.update({'id':id})
    create_record(session, ISD_SRF_File, surface_file)
    
    if entry['status'] not in (RecordStatus.failed, RecordStatus.succeeded, RecordStatus.filled_by_another):
        return {"message": "Record not processed. Ignoring."}
    else:
        pass
    new_record=object(**entry)
    return old_record, new_record
def fill_esprho(session, entry):
    the_object=DNS_ESP_SRF
    file_obj=DNS_ESP_SRF_File

    id=entry['id']
    old_record=get_previous_record_wrap(session,the_object, id)

    run_data=entry['run_data']
    del entry['run_data']

    if entry['status'] not in (RecordStatus.failed, RecordStatus.succeeded, RecordStatus.filled_by_another):
        return {"message": "Record not processed. Ignoring."}
    elif entry['status'] != RecordStatus.failed:
        if run_data is None:
            entry['status'] = RecordStatus.failed
        else:
            map_key='map_file'
            if map_key in run_data.keys():
                the_file=run_data[map_key]
                if isinstance(the_file, dict):
                    the_file.update({'id':id})
                    create_record(session, file_obj, the_file)
                else:
                    entry['status'] = RecordStatus.failed
            else:
                entry['status'] = RecordStatus.failed
    
        stats_key='stats'
        if stats_key in run_data.keys():
            stats=run_data[stats_key]
            if stats is not None:
                assert isinstance(stats, dict),  f"Expected dictinoary for stats, got {type(stats)}"
                stats.update({'id':id})
                stats=create_record(session, DNS_ESP_SRF_Stats, stats)
    
    new_record=the_object(**entry)
    return old_record, new_record

@val_call
def fill_part(session:Session, tracker:track_http_request, the_model:SQLModelMetaclass, entry:dict, sub_entries:dict, version_key:str):
    """  """

    # create enriched dictionary
    try:
        def get_model(tag):
            try:
                the_model=get_object_for_tag(tag)
                return the_model
            except Exception as ex: my_exception(f"Could not interprete {tag} as model", ex)
        
        mapper=dict(   )
        for k,v in sub_entries.items():
            child_model=get_model(k)
            the_key=child_model.__name__
            assert the_key not in mapper.keys(), f"Double assignment of entry (maps to {the_key})"
            if entry['method'].upper() in ['GDMA'] and the_key==ISA_Weights.__name__:
                assert v is None
            else:
                mapper.update({
                    the_key:dict(
                        entry=v,
                        the_model=child_model,
                    )
                })
    except Exception as ex: my_exception(f"Error in preparing sub entries", ex)
    
    ### CHECKS
    try:
        # Only the stored job can opt out of native multipoles.
        parent = session.get(the_model, entry["id"])
        weights_only = parent.method in HORTON_METHODS and json.loads(parent.settings).get("lmax", 5) is None
        if weights_only and {Distributed_Multipoles.__name__, MOM_File.__name__}.intersection(mapper):
            raise ValueError("A weights-only fit cannot supply native multipoles")
        expected=dict(  (x['model'].__name__, x) for x in
            [ dict(model=Distributed_Multipoles, mandatory=not weights_only),
            dict(model=ISA_Weights, mandatory=( entry['method'].upper() not in ['GDMA'] ) ),
            dict(model=MOM_File, mandatory=False),
            ]
        )
        if hasattr(the_model, "run_summary"):
            summary = the_model.run_summary.property.mapper.class_
            expected[summary.__name__] = {"model": summary, "mandatory": True}
        for k,v in mapper.items():
            assert k in expected.keys(), f"Key {k} not recognized"
        for k,v in expected.items():
            if entry['status']==RecordStatus.succeeded:
                if v['mandatory']:
                    assert k in mapper.keys(), f"Expected key for {k}"
                    assert mapper[k] is  not None, f"Expected dictionary for {k} but is None"
                    assert isinstance(mapper[k] , dict), f"Expected dictionary for {k} but is {mapper[k]}"
    except Exception as ex: raise Exception(f"Problem during check of validity of provided sub entries", ex)
        #entry['status'] = RecordStatus.failed
        #tracker.add_error(f"Could not fill the record, {str(ex)}")
        #return entry

    ###
    try:
        for result in mapper.values():
            model = result["the_model"]
            if model is Distributed_Multipoles:
                record = store_moments(session, result["entry"], entry)
            else:
                child = model.model_validate(result["entry"])
                if child.id != entry["id"]:
                    raise ValueError(f"{model.__name__} belongs to a different partitioning")
                record = session.merge(child)

            # Partitioning writes its side results through this dedicated path.
            if entry["status"] == RecordStatus.succeeded:
                record_result_version(session, record, version_key)
                if model is Distributed_Multipoles:
                    refresh_sums(session, record, version_key)
    except Exception as ex: my_exception(f"Problem in populating records", ex)
    
    return tracker
    
@val_call
def fill_map_file(
    session,file_obj:SQLModelMetaclass, stats_obj:SQLModelMetaclass, entry:dict
) -> dict:

    def inner_func():
        try:
            run_data=entry['run_data']
            del entry['run_data']
                # Process input
        except Exception as ex:
            raise Exception(f"Did not find run_data in entry: {ex}")

        if run_data is None:
            raise Exception(f"Could not fill: run_data is None")
        else:
            try:
                parent_id=entry['id']
                map_file=run_data['map_file']
                stats=run_data['stats']
            except Exception as ex:
                raise Exception(f"Provided run_data appears to be incomplete ({run_data}): {ex}")

        # Try to update map file
        try:
            assert isinstance(map_file, dict),f"Expected dictionary for map file"
            map_file.update({'id':parent_id})
            try:
                file=create_record(session, file_obj, map_file)
            except Exception as ex:
                raise Exception(f"Could not implement object {file_obj.__name__} with {map_file}:\nerror={ex}")
        except Exception as ex:
            raise Exception(f"Could not process creation of {file_obj.__name__}: {ex}")

        # Try to update statistics
        try:
            if stats is not None:
                assert isinstance(stats, dict),  f"Expected dictinoary for stats, got {type(stats)}"
                stats.update({'id':parent_id})
                stats=create_record(session, stats_obj, stats)
        except Exception as ex:
            entry['warnings'].append(f"Could not process creation of {stats_obj.__name__}: {ex}")
        return entry

    try:
        entry=inner_func()
    except Exception as ex:
        entry['errors']=json.dumps( json.loads(entry['errors'])+[str(ex)])
        entry.update({'status': RecordStatus.failed})
    return entry


@validate_call
def fill_espdmp(session, entry: dict):
    the_object      = DMP_ESP_SRF
    file_obj        = DMP_ESP_SRF_File
    stats_obj       = DMP_ESP_SRF_Stats

    id=entry['id']
    old_record=get_previous_record_wrap(session,the_object, id)

    converged=entry['status']
    if converged==RecordStatus.succeeded:
        entry=fill_map_file(session, file_obj, stats_obj, entry)

    new_record=the_object(**entry)
    return old_record, new_record

@validate_call
def fill_espcmp(
    session, 
    entry:dict,
) -> Tuple[pdtc_sql_row, pdtc_sql_row]:
    the_object      = DMP_vs_DNS_ESP_SRF
    file_obj        = DMP_vs_DNS_ESP_SRF_File
    stats_obj       = DMP_vs_DNS_ESP_SRF_Stats
    try:
        id=entry['id']
        old_record=get_previous_record_wrap(session,the_object, id)

        converged=entry['status']
        if converged==RecordStatus.succeeded:
            entry=fill_map_file(session, file_obj, stats_obj, entry)

        new_record=the_object(**entry)
    except Exception as ex:
        raise Exception(f"Problem in executing {fill_espcmp}: {analyse_exception(ex)}")
    return old_record, new_record


