## These functions will run on fastapi server
from orm_import.qcAPI_database import RecordStatus
from . import *
from .util import pop_tracker
from .prepare_populate import register_code
from .make_jobs_to_populate import populate_records
from .populate_ext import populate_group
from server_internal.writers import write_access

from fastapi import Query
from sqlalchemy import event
from sqlmodel import Session as ModelSession
from server_internal.dependencies import refresh_before_commit, track_changes
from .body import generic_populate, gen_prepare_records_switch
from orm_import.database_declaration import grid_setup


class PreviewStep(BaseModel):
    table: str
    payload: dict
    ids: list[str | int] | Literal["all", "inherit_all"] = "all"
    force: bool = False
    force_code: bool = False
    force_settings: bool = False


def preview_population(session, steps):
    # Keep one outer SQLite transaction even if a population helper commits or rolls back.
    connection = session.connection()
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    messages = ["Population preview (no changes saved)"]
    summaries = []
    try:
        with ModelSession(bind=connection, join_transaction_mode="create_savepoint") as trial:
            trial.info["population_preview"] = True
            trial.info["version_key"] = session.info.get("version_key")
            event.listen(trial, "after_flush", track_changes)
            event.listen(trial, "before_commit", refresh_before_commit)

            # Use normal validation and duplicate detection, including earlier steps.
            for step in steps:
                if step.table.lower() == "code":
                    register_code(trial, step.payload)
                    continue
                model = get_object_for_tag(step.table)
                ids = "all" if step.ids in ("inherit_all", ["all"]) else step.ids
                result = populate_main(model, trial, ids=ids, json=step.payload, force=step.force,
                                       force_code=step.force_code, force_settings=step.force_settings)
                messages.append(result["message"])
                summaries.append(dict(table=model.__name__, counts=result.get("counts"), message=result["message"]))
    finally:
        session.rollback()

    # Provisional IDs must never be treated as live job identifiers.
    return {"message": "\n".join(messages), "tables": summaries}


@val_call
def populate_main(
        object:SQLModelMetaclass,
        session:Session,
        ids: List[str|int]|Literal['all']='all',
        json:dict={},
        force:bool=False,
        force_code:bool=False,
        force_settings:bool=False,
        method: str | None = None,
        basis: str | None = None,
):
    """ Populate a given objects """

    try:
        tracker=pop_tracker(session=session)
        if object is ElectrostaticPartitioning:
            # Metadata updates alone cannot migrate an older partitioning table.
            columns = session.connection().exec_driver_sql("PRAGMA table_info(electrostatic_partitioning)")
            if not {"method_settings_hash", "extra_settings_hash"} <= {row[1] for row in columns}:
                raise HTTPException(409, "Partitioning schema lacks the settings hashes. Drain workers, stop the "
                                         "server, back up the database and preview qcp_api schema_update --file "
                                         "DATABASE with qcp_orm >= 0.6.2.")
        defaults = {}
        if object is not ElectrostaticPartitioning:
            force = force or force_code
        if object is Group:
            return populate_group(session, json.get("records", []))
        if object is Distributed_Polarisabilities:
            records = json.get("records", [{"wave_function_id": "inherit_all", "partitioning_id": "inherit_all"}])
            populate_records(tracker, object, records, force, prepared_key=("wave_function_id", "partitioning_id"))
            return {
                "ids": tracker.id_tracker.model_dump(), "counts": tracker.counter.model_dump(), "message": tracker.messanger.message}
        if object in (Wave_Function, Molecular_Polarizability):
            selection = json.get("wfn_id", json.get("ids", ids)) if object is Molecular_Polarizability else json.get("ids", ids)
            ids = "all" if selection in ("inherit_all", ["inherit_all"]) else selection
            if ids != "all" and not isinstance(ids, list):
                raise HTTPException(422, "Provide inherit_all or a list of parent IDs")
            # The existing explicit Psi4 scheduling path can produce its parent checkpoint as a side result.
            if object is Molecular_Polarizability and ("wfn_id" in json or selection in ("inherit_all", ["inherit_all"])):
                eligible = select(Wave_Function.id).where(Wave_Function.status == RecordStatus.succeeded)
                if isinstance(ids, list):
                    eligible = eligible.where(Wave_Function.id.in_(ids))
                ids = session.exec(eligible).all()
        direct_inputs = hasattr(object, "job_key") or object is grid_setup

        # Jobs accept explicit inputs or generate them from eligible parents.
        if direct_inputs:
            records = json.get("records")
            if "records" not in json and hasattr(object, "job_key"):
                if not json.get("code_tag"):
                    raise HTTPException(422, "Provide the scientific worker code_tag for population")
                allowed = {"code_tag", "method", "basis"}
                if object is ElectrostaticPartitioning:
                    allowed.add("kld_code_tag")
                if object.__name__ == "KLD":
                    allowed.add("density_map_id")
                if unknown := json.keys() - allowed:
                    raise HTTPException(422, f"Put parent selectors and job settings under records: {sorted(unknown)}")
                defaults = dict(code_tag=json["code_tag"], ids=ids,
                                method=json.get("method", method), basis=json.get("basis", basis))
                if object.__name__ == "KLD" and "density_map_id" in json:
                    defaults["density_map_id"] = json["density_map_id"]
        elif object not in (Compound, Conformation, Wave_Function, Molecular_Polarizability):
            raise HTTPException(422, f"{object.__name__} is populated by its owning workflow or schema")
        else:
            tracker, records = gen_prepare_records_switch(tracker, object, ids, json_data=json)

        # Direct job requests report insertions and reuse. Prepared inputs also report prerequisites.
        if object is ElectrostaticPartitioning:
            defaults["kld_code_tag"] = json.get("kld_code_tag")
            defaults.update(force_code=force_code, force_settings=force_settings)
        tracker = generic_populate(tracker, object, records, force, **defaults)
        return {"ids": tracker.id_tracker.model_dump(include={"succeeded", "omitted"} if direct_inputs else None),
                "counts": tracker.counter.model_dump(include={"populated", "already_there"} if direct_inputs else None),
                "message": tracker.messanger.message}
    except HTTPException:
        raise
    except Exception as ex: my_exception(f"Population did not work for object {object}:", ex)

def populate_functions(app, SessionDep): 

    @app.post("/population_preview", dependencies=[write_access])
    def preview(steps: list[PreviewStep], session: SessionDep):
        return preview_population(session, steps)

    @app.post("/populate/{object}", dependencies=[write_access])
    def do_populate(
        object: str,
        session: SessionDep,
        ids: List[str|int|Literal['all']|None]=Query(None),
        method: str | None = None,
        basis: str | None = None,
        force: bool = False,
        force_code: bool = False,
        force_settings: bool = False,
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
            return populate_main(obj, session, ids=ids, json=json, force=force, method=method, basis=basis,
                                 force_code=force_code, force_settings=force_settings)
        except HTTPException:
            raise
        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Problem in populating object of type \'{object}\': {str(ex)}")
    
    return do_populate
