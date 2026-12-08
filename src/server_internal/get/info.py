from .. import *

from orm_import.utils import object_mapper

def info_functions(app, SessionDep):

    # Root function some info when calling the server
    @app.get("/")
    async def root(
        session: SessionDep,
    ):
        return {'message': 'qcAPI server is running'}
        
    @app.get("/info/{object}")
    async def info(
        object : str ,
        session: SessionDep,
    ):
        try:
            timestamp=time.time()
            delay=600

            # Count rows by status without looking up their primary keys.
            the_object = get_object_for_tag(object)
            records = filter_db(session, the_object, filter_args={})
            counts = {
                name: sum(1 for record in records if record.status == status)
                for name, status in RecordStatus.to_dict().items()
            }

            # Count workers active within the delay window.
            num_active_workers = session.exec(
                select(func.count())
                .select_from(Worker)
                .where(Worker.timestamp > timestamp - delay)
            ).one()
            counts.update({"recently_active_workers":num_active_workers})
            return counts

        except Exception as ex:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, analyse_exception(ex))
