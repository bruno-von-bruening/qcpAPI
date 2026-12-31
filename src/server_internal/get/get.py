from . import *
from .get_main import get_object, get_group_structure, plain_scalar_table, dump_scalar_table
from util.sql_util import *
from orm_import.qcAPI_database import File_Model
from server_internal.writers import write_access, write_if_heartbeat



def get_functions(app, SessionDep):

    @app.get("/get/{object}")
    def get(
        session     : SessionDep,
        object      : str,
        links       : List[str]=Query([]),
        filters     : List[str]=Query([]),
        ids         : List[str|int]=Query(None),
        settings_hash: str | None = Query(None, pattern=r"^[0-9a-f]{32}$"),
    ):

        messanger=message_tracker()
        if object in ['group_structure','group_tree']:
            try:
                messanger,return_di=get_group_structure(session,messanger)
            except Exception as ex: raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Error in recovering Group structure: {analyse_exception(ex)}")
        else:
            messanger.start_timing()
            # Parse filters into dictionary
            try:
                filters=parse_dict(filters)
            except Exception as ex: raise HTTPException(HTTPStatus.BAD_REQUEST, f"Filters argument has error: {analyse_exception(ex)}\nfilters={filters}")
            # Checks
            try: 

                # Check table
                object_table=get_object_for_tag(object)
                the_link_tabs    = [ get_object_for_tag(y) for y in links ]

                # Allow a plain hash query without the JSON quoting of generic filters.
                if settings_hash is not None:
                    if object_table is not ElectrostaticPartitioning or "settings_hash" not in object_table.model_fields:
                        raise ValueError("Settings hash lookup requires the updated ElectrostaticPartitioning table")
                    if "settings_hash" in filters and filters["settings_hash"] != settings_hash:
                        raise ValueError("Conflicting settings_hash filters")
                    filters["settings_hash"] = settings_hash

                # Check ids
                if ids is [] or ids is None:
                    raise Exception(f"Provided empty ids!")

                # Composite-key tables can be read by their leading key and column filters.
                primary_key = list(object_table.__table__.primary_key.columns)
                if len(primary_key) > 1 and not the_link_tabs:
                    query = filter_db_query(object_table, filters)
                    if 'all' not in ids:
                        query = query.where(primary_key[0].in_(ids))
                    data = {
                        'primary_keys': {object_table.__name__: [column.name for column in primary_key]},
                        'record': [row.model_dump(mode='json') for row in session.exec(query)],
                    }
                    return {**messanger.dump(), 'json': json.dumps(data)}

            except Exception as ex: raise HTTPException(HTTPStatus.BAD_REQUEST, f"Probelm in preprocessing provided argument: {analyse_exception(ex)}")        
            messanger.stop_timing('Preparation')

            try:
                # Full-table exports can encode plain columns directly.
                if not links and "all" in ids and plain_scalar_table(object_table):
                    messanger.start_timing()
                    json_str = dump_scalar_table(session, object_table, filters)
                    messanger.stop_timing("Reading and encoding table")
                    return {**messanger.dump(), "json": json_str}

                messanger, return_di=get_object(session, messanger, object_table, ids, filters=filters, links=links)
            except Exception as ex: raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, analyse_exception(ex))

        try:
            json_str=return_di.model_dump_json()
        except Exception as ex: raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Problem in serializing data to JSON: {analyse_exception(ex)}")
        try:
            return {**messanger.dump(), 'json':json_str}
        except Exception as ex: raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, f"Problem in returning data: {analyse_exception(ex)}")

    @app.get("/get_status/{property}/{id}", dependencies=[write_if_heartbeat])
    def get_status(id: str, property: str, session: SessionDep, worker_id: str = None):
        try:
            if worker_id is not None:
                # update worker timestamp
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                worker = session.get(Worker, uuid.UUID(worker_id))
                if worker is not None:
                    worker.timestamp = datetime.datetime.now().timestamp()
                    session.add(worker)
                    session.commit()
            the_object=object_mapper[ get_unique_tag(property) ]
            record = session.get(the_object, id)
                    
            return record.status
        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, analyse_exception(ex))

    @app.get("/get_next/{property}", dependencies=[write_access])
    def get_next(
        session: SessionDep, 
        request: Request,
        property: str,
        method: str = None,
        for_production: bool=True,
        record_id: str | None = None,
    ):
        # Retrieve the record
        try:
            data=create_new_worker(session,request,property, method, for_production=for_production, record_id=record_id)
        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, detail=f"Could not get next entry: {str(ex)}")
        
        # Check if record is empty
        try:
            if data is None:
                raise HTTPException(HTTPStatus.NO_CONTENT, detail=f"No more record to process!")
            else:
                return data
        except HTTPException as ex: raise ex
        except Exception as ex: raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, detail=f"Could not return results: {analyse_exception(ex)}")
    
    @app.get("/get_file/{file_type}")
    def get_file( session: SessionDep,
        file_type:str,
        ids: List[str|int]=Query([]),
    ) -> file_response:
        """ Returns a file 
        In case no errors are found
        """


        # Provide info which objects are available
        if file_type=='info':
            available_tables=get_all_available_tables(session)
            available_tables=[ t.__name__ for t in available_tables if issubclass(t, File_Model) ]
            raise HTTPException(HTTPStatus.IM_A_TEAPOT, 
                                '\n'.join( ["Available tables:"]+[f'    - {x}' for x in available_tables ])
            )
        # 
        else:
            # Give some explicit help in case no ids are provided
            if len(ids)==0:
                raise HTTPException(HTTPStatus.BAD_REQUEST, f"Please provide ids through \'?ids=<single id>\' or \'?ids=<first id>&ids=<second id>...\'")
            try:
                the_model=get_object_for_tag(file_type)
                assert issubclass(the_model, File_Model), f"Chosen model {the_model.__name__} is not a subclass of {File_Model.__name__}"
            except Exception as ex:
                raise HTTPException(HTTPStatus.BAD_REQUEST, f"Provided file type argument (\'{file_type}\') could not be recognized: {analyse_exception(ex)}")
        
        try:
            try:
                objects=[session.get(the_model, id) for id in ids]
                files=[ get_file_from_table(x) for x in objects ]
            except Exception as ex: my_exception(f"Problem when recovering files from files:", ex )
        except Exception as ex: raise HTTPException( HTTPStatus.INTERNAL_SERVER_ERROR, str(ex))
            
        if len(files) == 0:
            raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, f"No file found for ids={ids}")

        try:
            # A slow download should not occupy a database connection.
            session.close()
            return file_response(files[0])
        except Exception as ex: my_exception(f"Error when trying to return files:", ex)
    
    return app
