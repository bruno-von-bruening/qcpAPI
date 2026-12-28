from pathlib import Path

from pydantic import ConfigDict
from sqlalchemy import and_, func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlmodel import delete

from . import *
from .writers import write_access, write_if_forced
from orm_import.database_declaration import ElectrostaticPartitioning_Run_Files, MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF
from orm_import.qcAPI_database import File_Model
from util.sql_util import get_primary_key, get_duplicate_entries, normalize_filter

from orm_import.utils import object_mapper, get_object_for_tag
@validate_call
def parse_dict(filters_plain:List[str]):
    try:
        new_filters={}
        for x in filters_plain:
            sep='--'
            ar=x.split(sep)
            assert len(ar)==2, f"Expected separator '{sep}' in filters option but got {x}"

            if ar[0] in new_filters.keys():
                if not isinstance(new_filters[ar[0]], list):
                    new_filters[ar[0]]=[ new_filters[ar[0]] ]
                new_filters[ar[0]].append(ar[1])
            else:
                new_filters[ar[0]]=ar[1]
        return new_filters
    except Exception as ex: my_exception(f"Could not interprete as dictionary:\n{filters_plain}",ex)

def unlink_unreferenced_files(session, paths, storage_root, messanger):
    # Compare canonical paths across file tables because side results can share an archive.
    try:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        file_models = {model for model in object_mapper.values() if issubclass(model, File_Model)}
        for model in file_models:
            for record in session.exec(select(model)):
                paths.discard(Path(record.realpath))
            if not paths:
                break

        # Unlink within server storage only, after the database delete has committed.
        for path in sorted(paths):
            if not path.is_relative_to(storage_root) or path == storage_root:
                messanger.add_message(f"File left outside server storage: {path}")
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                messanger.add_message(f"Could not remove stored file {path}: {error}")
    except SQLAlchemyError as error:
        messanger.add_message(f"Database rows were deleted. File cleanup could not run: {error}")
    finally:
        session.rollback()


def delete_cascade(session, model, filters, force, storage_root, messenger):
    """Follow referencing foreign keys, including composite and shared-parent keys."""
    from util.sql_util import filter_db_query

    # A preview needs a consistent snapshot but never upgrades to a writer.
    session.connection().exec_driver_sql("BEGIN IMMEDIATE" if force else "BEGIN")
    file_models = {item.__table__: item for item in object_mapper.values() if issubclass(item, File_Model)}
    children = {}
    for table in model.metadata.tables.values():
        for fk in table.foreign_key_constraints:
            children.setdefault(fk.referred_table, []).append(fk)

    # Walk descendants before parents so each deletion satisfies the live foreign keys.
    seen, ordered, paths = set(), [], set()
    def visit(table, row):
        key = tuple(row[column] for column in table.primary_key)
        if (table, key) in seen:
            return
        seen.add((table, key))
        for fk in children.get(table, []):
            if any(row[edge.column] is None for edge in fk.elements):
                continue
            query = fk.table.select().where(and_(*(edge.parent == row[edge.column] for edge in fk.elements)))
            for child in session.execute(query).mappings():
                visit(fk.table, child)
        ordered.append((table, key))
        if table in file_models:
            record = session.get(file_models[table], key)
            paths.add(Path(record.realpath))

    table = model.__table__
    query = filter_db_query(model, filter_args=filters).with_only_columns(*table.columns)
    try:
        for row in session.execute(query).mappings():
            visit(table, row)
        if not force:
            session.rollback()
            messenger.add_message(f"Cascade matched {len(ordered)} rows including dependents. "
                                  "Nothing was deleted. Use --force to apply the deletion.")
            return
        for table, key in ordered:
            session.execute(table.delete().where(and_(*(col == value for col, value in zip(table.primary_key, key)))))
        session.commit()
        messenger.add_message(f"Deleted {len(ordered)} rows including dependents.")
    except Exception:
        session.rollback()
        raise

    # Files shared with surviving records are retained.
    if paths:
        unlink_unreferenced_files(session, paths, storage_root, messenger)


class deleter(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    doubly_converged:List[int|str]=[]
    pending: List[int|str]=[]
    failed: List[int|str]=[]
    delete_requested: List[int|str]=[]
    def delete(self,session, the_object, messanger, force=False, *, storage_root):
        try:
            to_delete=dict([ (k,getattr(self,k)) for k in ['doubly_converged','pending','failed','delete_requested']])
            to_be_deleted=list(chain( *[v for v in to_delete.values()]))

            if len(self.doubly_converged)>0 and not force:
                messanger.add_message(f"Found {len(self.doubly_converged)} items that are at least doubly converged. "
                                      "Nothing was deleted. Use --force to apply the deletion.")
            elif len(to_be_deleted)>0:
                if not force:
                    messanger.add_message(f"Matched {len(to_be_deleted)} rows. "
                                          "Nothing was deleted. Use --force to apply the deletion.")
                else:
                    selected = get_primary_key(the_object).in_(to_be_deleted)
                    paths = set()
                    # Failed partitionings can own diagnostic archive rows without a cascading foreign key.
                    if the_object is ElectrostaticPartitioning:
                        failed_ids = select(ElectrostaticPartitioning.id).where(
                            selected, ElectrostaticPartitioning.status == RecordStatus.failed
                        )
                        archives = delete(ElectrostaticPartitioning_Run_Files).where(
                            ElectrostaticPartitioning_Run_Files.id.in_(failed_ids)
                        ).returning(ElectrostaticPartitioning_Run_Files)
                        paths.update(Path(record.realpath) for record in session.exec(archives).scalars())

                    # Capture the file paths while the deleted rows are still available.
                    query = delete(the_object).where(selected)
                    if issubclass(the_object, File_Model):
                        paths.update(Path(record.realpath) for record in session.exec(query.returning(the_object)).scalars())
                    else:
                        session.exec(query)
                    session.commit()
                    messanger.add_message([f"Deleted rows by status"]+[ f"   - {k:<20} : {len(v)}" for k,v in to_delete.items()])
                    if paths:
                        unlink_unreferenced_files(session, paths, storage_root, messanger)
            else:
                messanger.add_message(f"Found no entries to delete from table {the_object.__name__}")
            return messanger
        except IntegrityError as error:
            session.rollback()
            if getattr(error.orig, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_FOREIGNKEY":
                raise HTTPException(
                    HTTPStatus.CONFLICT,
                    f"Cannot delete {the_object.__name__} records while other records still reference them. "
                    "No records were deleted.",
                ) from error
            raise
        except Exception as ex:
            raise Exception(f"Could not delete entries from table {the_object.__name__}: {analyse_exception(ex)}")



def operation_functions(app, SessionDep, storage_info):
    storage_root = Path(storage_info.storage_root_directory).resolve()
    @app.post("/drop_table/{prop}", dependencies=[write_if_forced])
    def drop_table(
        prop: str,
        session: SessionDep,
        force: bool=False,
        help: bool=False
    ):
        """
        this is for development, I do not know what would happen in a multi access database.... 
        or if workers have already been started based on old table definition
        force is for safety
        """
        if help: raise HTTPException(HTTPStatus.IM_A_TEAPOT, drop_table.__doc__)

        try:
            the_object=get_object_for_tag(prop)
            engine = session.get_bind()
            if not force: 
                raise Exception(f"Expect to provide --force keyword for safety!")
            else:
                the_object.__table__.drop(engine)
                the_object.__table__.create(engine)
                return {'message':f"Deleted old table object and created new one"}
        except Exception as ex: 
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Could not process drop_table request: {analyse_exception(ex)}")


    @app.post("/reset/{prop}", dependencies=[write_if_forced])
    def reset(
        prop: str,
        session: SessionDep,
        ids: List[str|int] = Query(None),
        filters: List[str] = Query([]),
        force: bool=False,
        help: bool=False,
    ):
        """Preview the number of matching records, or reset them to pending with force=true."""
        if help:
            raise HTTPException(HTTPStatus.IM_A_TEAPOT, reset.__doc__)

        # Restrict the update to the selected IDs and filters.
        try:
            model = get_object_for_tag(prop)
            if "status" not in model.model_fields:
                raise ValueError(f"{model.__name__} has no status to reset")
            query = select(model)
            if ids is not None:
                query = query.where(get_primary_key(model).in_(ids))
            selected = parse_dict(filters)
            for name, value in selected.items():
                if name not in model.model_fields:
                    raise ValueError(f"Unknown {model.__name__} filter {name}")
                value = normalize_filter(model, name, value)
                column = getattr(model, name)
                query = query.where(column.in_(value) if isinstance(value, list) else column == value)
        except (ValueError, KeyError) as error:
            raise HTTPException(HTTPStatus.BAD_REQUEST, str(error)) from error

        try:
            # Count the same selection without loading or changing records.
            if not force:
                count = session.exec(select(func.count()).select_from(query.subquery())).one()
                return {"message": f"Matched {count} {model.__name__} records. Use --force to reset them to pending."}

            # Keep new claims from changing the selection before the reset commits.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            results = session.exec(query).all()
            for record in results:
                record.status = RecordStatus.pending
            session.commit()
        except SQLAlchemyError as error:
            session.rollback()
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Reset failed for {model.__name__}") from error
        return {"message": f"Reset {len(results)} {model.__name__} records to pending."}


    @app.post("/delete/{prop}", dependencies=[write_if_forced])
    def delete(
        prop: str,
        session: SessionDep,
        force: bool=False,
        filters: List[str] = Query([]),
        cascade: bool = True,
    ):
        messanger=message_tracker()
        try:
            filters=parse_dict(filters)
        except Exception as ex: raise HTTPException(HTTPStatus.BAD_REQUEST, f"Cannot parse {filters} to dictionary (via {parse_dict}): {str(ex)}")

        try:
            the_object=get_object_for_tag(prop)
        except Exception as ex: raise HTTPException(HTTPStatus.BAD_REQUEST, f"Cannot find table object for key '{prop}', available keys are {object_mapper.keys()}:\n{str(ex)}")

        try:
            if cascade:
                delete_cascade(session, the_object, filters, force, storage_root, messanger)
                return {"message": messanger.message}
            # Lock before selecting IDs so a claim cannot race a filtered delete.
            if force:
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            ids=filter_db(session, the_object, filter_args=filters, only_ids=True)
            if len(ids)==0:
                messanger.add_message(f"Found no entry of table {the_object.__name__} that matches your search ({str(filters)})")
            else:
                messanger.add_message(f"Found {len(ids)} entries of table {the_object.__name__}" + ( f" considering filters: {str(filters)}" if len(filters)>0 else f"") )
                dele=deleter(
                    delete_requested=ids
                )
                dele.delete(session, the_object, messanger, force=force, storage_root=storage_root)
        except HTTPException:
            raise
        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Could not execute delete for {prop}: {analyse_exception(ex)}")
        return {'message':f"{messanger.message}"}

    @app.post("/clean_pending/{prop}", dependencies=[write_access])
    def clean_double(
        prop: str,
        session: SessionDep,
        force:bool=False,
    ):
        try:
            the_object=get_object_for_tag(prop)
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            the_pending=session.exec(
                select(the_object)
                .where(the_object.status == RecordStatus.pending)
            ).all()
            [ session.delete(x) for x in the_pending ]
            session.commit()
            message=f"Deleted {len(the_pending)} objects of type {the_object.__name__}"
            return {'message':message}
        except Exception as ex: raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR,f"Could not execute {clean_double}: {analyse_exception(ex)}")

    @app.post("/clean_double/{prop}", dependencies=[write_if_forced])
    def clean_double(
        prop: str,
        session: SessionDep,
        force:bool=False,
    ):
        try:
            the_object=get_object_for_tag(prop)
            messanger=message_tracker()
            if force:
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            to_delete=deleter()
            if the_object in (ISD_SRF, DNS_ESP_SRF, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF,
                              MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF):
                # Group by the full stored identity so distinct settings and producer versions survive cleanup.
                columns = [getattr(the_object, name) for name in the_object.job_key()]
                query = select(the_object.id, the_object.status, *columns).order_by(the_object.id)
                groups = {}
                for key, status, *identity in session.exec(query):
                    groups.setdefault(tuple(identity), []).append((key, status))

                # Retain the first success, or the first pending job while no result exists.
                for rows in groups.values():
                    successes = [key for key, status in rows if status == RecordStatus.succeeded]
                    pending = [key for key, status in rows if status == RecordStatus.pending]
                    to_delete.doubly_converged.extend(successes[1:])
                    to_delete.pending.extend(pending if successes else pending[1:])
                to_delete.delete(session, the_object, messanger, force=force, storage_root=storage_root)
                return {"message": messanger.message}

            elif the_object==Distributed_Polarisabilities:
                track_deleter=deleter()
                id_groups, uniques= get_duplicate_entries(session,the_object)
                
                id_to_converged= np.array( session.exec(select( 
                    get_primary_key(the_object), getattr(the_object, 'status'), getattr(the_object,'timestamp')
                )).all()  )

                entries=[]
                for ids in id_groups:
                    if len(ids)==1:
                        pass
                    else:
                        convergence_status=[  [id, *(id_to_converged[id_to_converged[:,0]==id][:,1:][0].tolist()) ]
                            for id in ids]
                        status_map = {i.name: i.value for i in RecordStatus}
                        id_by_status=dict([ (k, 
                            sorted( list( [ [x[0],x[2]] for x in convergence_status if x[1]==tag ] )  , key=lambda x:x[1], reverse=True) ) 
                            for k,tag in status_map.items()])
                        entries+=[id_by_status]
                
                for id_by_status in entries:
                    print(id_by_status)
                    def get_id(array):
                        return [x[0] for x in array]
                    if len(id_by_status['status'])>0:
                        if len(id_by_status['status'])>1:
                            track_deleter.doubly_converged+= get_id(id_by_status['status'][1:])
                        track_deleter.pending+= get_id(id_by_status['pending'][:])
                        track_deleter.failed+= get_id(id_by_status['failed'][:])
                    elif len(id_by_status['failed'])>0:
                        if len(id_by_status['failed'])>1:
                            track_deleter.failed+=get_id(id_by_status['failed'][1:])
                        track_deleter.pending+=get_id(id_by_status['pending'][:])
                    elif len(id_by_status['pending'])>0:
                        if len(id_by_status['pending'])>1:
                            track_deleter.pending+=get_id(id_by_status['pending'][1:])
                    else:
                        raise Exception(f"No entry in {id_by_status}")

                messanger=track_deleter.delete(session, the_object, messanger=messanger)
                return messanger.dump()
            else:
                raise Exception(f"Method {the_object.__name__} not implemented yet")
        except Exception as ex: raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR,
            f"Couldn not execute {clean_double}: {analyse_exception(ex)}")

