
from . import *
from orm_import.qcAPI_database import File_Model

# Solution https://stackoverflow.com/questions/60716529/download-file-using-fastapi
from starlette.responses import FileResponse
from orm_import.utils import table_mapper

def get_file_from_table(record: File_Model):
    try:
        return record.get_realpath(check=True)
    except Exception as ex:
        my_exception(f"Could not resolve the stored file for {record}", ex)

def file_response(file_path):
    response = FileResponse(path=os.path.realpath(file_path), filename=os.path.basename(file_path))
    return response

@validate_call
def get_file_table(file_type:str) -> SQLModelMetaclass:
    """ Should handle any classes that are subclasses of base type """
    file_class=table_mapper(file_type)
    assert issubclass(file_class, File_Model)
    return file_class
