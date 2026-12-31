import sqlite3

from .. import *
from util.storage_info import storage_report

from orm_import.utils import object_mapper

def info_functions(app, SessionDep, storage_info):

    @app.get("/storage_info")
    def storage():
        # Only inspect the active server's database and storage directory.
        try:
            return storage_report(app.state.database_file, storage_info.storage_root_directory)
        except (sqlite3.Error, OSError, ValueError) as error:
            raise HTTPException(HTTPStatus.CONFLICT, str(error)) from error

    # Root function some info when calling the server
    @app.get("/")
    def root(
        session: SessionDep,
    ):
        return {'message': 'qcAPI server is running'}
        
    @app.get("/info/{object}")
    def info(
        object : str ,
        session: SessionDep,
        delay: float = 600,
    ):
        try:
            timestamp=time.time()

            # Count rows by status without looking up their primary keys.
            the_object = get_object_for_tag(object)
            totals = dict(session.exec(select(the_object.status, func.count()).group_by(the_object.status)).all())
            counts = {status.name: totals.get(status, 0) for status in RecordStatus}

            # Single and batch claims store host/model/record_id. Match the literal model segment.
            num_active_workers = session.exec(
                select(func.count())
                .select_from(Worker)
                .where(Worker.timestamp > timestamp - delay)
                .where(Worker.hostname.contains(f"/{the_object.__name__}/", autoescape=True))
            ).one()
            counts.update({"recently_active_workers":num_active_workers})
            return counts

        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, analyse_exception(ex))
