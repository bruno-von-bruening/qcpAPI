
from . import *

from util.http_util import pdtc_address, pdtc_address_tollerant
from util.requests import get_request
from util.sql_util import get_primary_key, SQLModelMetaclass
from orm_import.utils import get_object_for_tag


@validate_call
def get_file(address: pdtc_address, object:str ,id: str|int, drop_name: str=None, binary:bool|None=None) -> file:

    
    the_object=object
    if drop_name is None:
        drop_name=f"{object}_{id}"
    
    request_code=f"{address}/get_file/{the_object}?ids={id}"
    response=requests.get(request_code)
    status_code=response.status_code
    if status_code!=HTTPStatus.OK:
        raise Exception(f"{status_code}: {response.text}")

    # Get name of file
    try:
        d = response.headers['content-disposition']
        fname = re.findall("filename=(.+)", d)[0].strip('\'').strip('\"')
    except Exception as ex: raise Exception(f"Cannot get filename from response: {ex}")

    # Get the extension of the file and if provided filename has an extension verify that they are identical
    try:
        def get_extension(fname):
            ext=fname.split('.')
            assert len(ext)>1, f"File name without extension {fname}!: {ext}"
            ext=ext[-1]
            return ext
        extension=get_extension(fname)
        #assert extension.upper() in ['JSON','YAML'], extension
        if len(os.path.basename(drop_name).split('.'))>1:
            provided_extension=get_extension(drop_name)
            assert extension.upper()==provided_extension.upper(), f"Extension of file found on database and provided output file disagree: databse_extension={extension} provided_extension={provided_extension}"
        else:
            drop_name='.'.join(
                [drop_name]+fname.split('.')[1:]
            )
    except Exception as ex: raise Exception(f"Problem in processing extension: {ex}")
    
    #raise Exception(response.content)

    if binary is None:
        if extension.lower() in ['json','mom','yaml','fchk','pol']: do_decode=True
        elif extension.lower() in ['gz','xz']: do_decode=False
        else:
            default_decode=True
            print(f"Do not know if extension {extension} should be interpreted as binary or not choosing {default_decode}")
            do_decode=default_decode
    else:
        do_decode=binary
    
    try:
        content=response.content
        if do_decode: 
            content=content.decode()
            edit_code='w'
        else:
            edit_code='wb'
        with open(drop_name,edit_code) as wr:
            wr.write(content)
    except Exception as ex: raise Exception(f"Probelm in processing file from content: {ex}")

    return drop_name
    
@validate_call
def get_row(
    address: pdtc_address, 
    object:str, 
    ids:List[str|int]|Literal['all']|str|int, 
    links: List[str|int]|None=None,
    filters: dict|None=None,         
            #dependencies: List[str]|None=None, merges: List[str]|None=None,
):
    """ Makes HTTP Request according to the provided arguments and returns the resultof this request"""
    the_object=object
    
    if not isinstance(ids, list):
        ids=[ids]

    request_code=f"{address}/get/{the_object}"

    opts=[ f"ids={i}" for i in ids]
    #if not dependencies is None:
    #    request_code+=''.join([ 
    #        f"&deps={dep}" for dep in dependencies
    #    ])
    #if not merges is None:
    #    request_code+=''.join([
    #        f"&merge={m}" for m in merges
    #    ])
    if not links is None:
        opts+=[ f"links={m}" for m in links ]
    if not filters is None:
        for k,v in filters.items():
            opts+=[ f"filters={'--'.join([k,json.dumps(v)])}" ]

    if len(opts)>0:
        request_code+='?'+'&'.join(opts)
    
    content=get_request(request_code).json()
    return content
    
#@validate_call
#def get_depencencies(address: pdtc_address, object:str, dependenices: List[str]):

@validate_call
def get_group_tree(address: pdtc_address):
    """ """
    request_code=f"{address}/get/group_tree"
    return get_request(request_code).json()['json']


def get_message_and_error(response):
    message=response.json()['message']
    error=response.json()['error']
    if message=="": message=None
    if isinstance(message, list) and len(message)==0: message=None
    if error=="": error=None
    if isinstance(error, list) and len(error)==0: error=None
    return message, error

@val_call
def upload_file(
    srv_address: pdtc_address_tollerant, # will try to get response from server but if serve busy terminates
    table: SQLModelMetaclass,
    id: str|int,
    file: pdtc_file,
    delete_old: bool=False,
    *,
    grid_hash: str | None = None,
):

    url=f"{srv_address}/upload_file/{table.__name__}/{id}"

    # Post the files
    with open(file,'rb') as rd:
        files={"file": (rd.name, rd, "multipart/form-data")}
        try:
            params = {"grid_hash": grid_hash} if grid_hash is not None else None
            response=requests.post(url=url, files=files, params=params)
            error=None
        except requests.exceptions.Timeout as ex:
            error=f"Timeout of posting file {files}."
            

    if not error:
        status_code=response.status_code
        if status_code == HTTPStatus.OK: # desired
            message, error = get_message_and_error(response)
            print(
                f"UPLOADED FILE with basename: \'{os.path.basename(file)}\'"+ 
                # (' No message' if message is None else '') +
                # (' No errors' if error is None else '') +
                (f"\n  Message={message}" if message else "") +
                (f"\n  Error={error}" if error else "")
            )   
            error=None
        #elif status_code == HTTPStatus.NO_CONTENT:
        #    print(f"Record already converged:\n Will not update record and proceed to next task.")
        #    error=None
        elif status_code == HTTPStatus.INTERNAL_SERVER_ERROR:
            error=f"Error in processing"
        elif status_code == HTTPStatus.UNPROCESSABLE_ENTITY: # error in function definition
            error= f"Bad communication with function (check function argument)"
        else:
            error= f"Undescribed error"

    if not error is None:
        raise Exception(f"Error updating record ({url}) with code {status_code}: {error}\n{response.text}")
    elif delete_old:
        run_shell_command(f"rm {file}")
