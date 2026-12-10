## These functions will run on fastapi server
from . import *
from .util import pop_tracker
from .prepare_populate import register_code

from fastapi import Query
from .body import generic_populate, gen_prepare_records_switch
from orm_import.database_declaration import grid_setup, Isosurface_Setup

@val_call
def populate_main(
        object:SQLModelMetaclass,
        session:Session,
        ids: List[str|int]|Literal['all']='all',
        json:dict={},
        force:bool=False,
        method: str | None = None,
        basis: str | None = None,
):
    """ Populate a given objects """

    try:
        tracker=pop_tracker(session=session)
        defaults = {}
        direct_inputs = hasattr(object, "job_key") or object in (grid_setup, Isosurface_Setup)

        # Jobs accept explicit inputs or generate them from eligible parents.
        if direct_inputs:
            records = json.get("records")
            if "records" not in json and hasattr(object, "job_key"):
                if not json.get("code_tag"):
                    raise HTTPException(422, "Provide the scientific worker code_tag for population")
                defaults = dict(code_tag=json["code_tag"], ids=ids,
                                method=json.get("method", method), basis=json.get("basis", basis))
        else:
            tracker, records = gen_prepare_records_switch(tracker, object, ids, json_data=json)

        # Direct job requests report insertions and reuse. Prepared inputs also report prerequisites.
        tracker = generic_populate(tracker, object, records, force, **defaults)
        return {"ids": tracker.id_tracker.model_dump(include={"succeeded", "omitted"} if direct_inputs else None),
                "counts": tracker.counter.model_dump(include={"populated", "already_there"} if direct_inputs else None),
                "message": tracker.messanger.message}
    except HTTPException:
        raise
    except Exception as ex: my_exception(f"Population did not work for object {object}:", ex)

def populate_functions(app, SessionDep): 

    @app.post("/populate/{object}")
    async def do_populate(
        object: str,
        session: SessionDep,
        ids: List[str|int|Literal['all']|None]=Query(None),
        method: str | None = None,
        basis: str | None = None,
        force: bool = False,
        # specs: str='{}', # suspect this is not needed anymore
        json: dict={},
    ):
        # Cast ids to string if list of length 1 provided
        try:
            if isinstance(ids, type(Query(None))):
                ids='all' # ids.default
            elif ids is None:
                ids='all'
            else:
                if len(ids)==0:
                    ids='all'
                elif len(ids)==1:
                    if ids[0]=='all':
                        ids='all'
                    elif ids[0] is None:
                        ids='all'
                else:
                    assert not any( x=='all' for x in ids), f"Cannot combine 'all' with other ids in the list."
                    assert not any( x is None for x in ids), f"Cannot combine None with other ids in the list."
        except Exception as ex:
            raise HTTPException(HTTPStatus.BAD_REQUEST, f"Problem in parsing ids parameter: {str(ex)}")

        # Actual population
        try:
            if object.lower() == "code":
                return register_code(session, json)
            obj=get_object_for_tag(object)
            return populate_main(obj, session, ids=ids, json=json, force=force, method=method, basis=basis)
        except HTTPException:
            raise
        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Problem in populating object of type \'{object}\': {str(ex)}")
    
    return do_populate
