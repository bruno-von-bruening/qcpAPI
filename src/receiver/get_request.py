
from codecs import getincrementaldecoder
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from . import *

from util.http_util import pdtc_address, pdtc_address_tollerant, retry_connect
from util.requests import get_request
from util.sql_util import get_primary_key, SQLModelMetaclass
from orm_import.utils import get_object_for_tag


@validate_call
def get_file(address: pdtc_address, object:str ,id: str|int, drop_name: str=None, binary:bool|None=None) -> file:

    
    # Resolve the original suffix while retaining the caller's destination name.
    url = f"{address}/get_file/{object}"
    with retry_connect(requests.get, url, params={"ids": id}, stream=True, timeout=300) as response:
        response.raise_for_status()
        headers = Message()
        headers["Content-Disposition"] = response.headers["content-disposition"]
        filename = Path(headers.get_filename() or "").name
        suffix = filename.partition(".")[2]
        if not suffix:
            raise ValueError(f"File name without extension: {filename}")
        destination = Path(drop_name or f"{object}_{id}")
        extension = filename.rsplit(".", 1)[1].lower()
        if not destination.suffix:
            destination = Path(f"{destination}.{suffix}")
        elif destination.suffix[1:].lower() != extension:
            raise ValueError(f"File extension mismatch for {destination} and {filename}")

        # Preserve text validation across chunk boundaries and publish only complete files.
        validate_text = extension not in {"gz", "xz", "npz"} if binary is None else binary
        decoder = getincrementaldecoder("utf-8")() if validate_text else None
        with TemporaryDirectory(dir=destination.parent) as temp:
            path = Path(temp) / "download"
            with path.open("wb") as target:
                for chunk in response.iter_content(1024 * 1024):
                    if decoder:
                        decoder.decode(chunk)
                    target.write(chunk)
                if decoder:
                    decoder.decode(b"", final=True)
            path.replace(destination)
    return str(destination)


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
    worker_id: str | None = None,
):

    url=f"{srv_address}/upload_file/{table.__name__}/{id}"
    if worker_id is not None:
        url += f"?worker_id={worker_id}"

    # Stream multipart data from disk instead of buffering the full upload.
    with open(file, "rb") as source:
        files = {"file": (Path(file).name, source, "application/octet-stream")}
        response = retry_connect(httpx.post, url, files=files, timeout=300)
    response.raise_for_status()
    message, error = get_message_and_error(response)
    if error is not None:
        raise Exception(f"Error updating record ({url}) with code {response.status_code}: {error}\n{response.text}")
    print(f"Uploaded {Path(file).name}")
    if message:
        print(message)
    if delete_old:
        Path(file).unlink()
