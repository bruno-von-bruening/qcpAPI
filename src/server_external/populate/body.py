import pickle
from fastapi.encoders import jsonable_encoder
from util.util import auto_inchi
from util.auxiliary import indent
from qcp_global_utils.encoding_and_conversion.encoding import element_symbol_to_nuclear_charge, nuclear_charge_to_element_symbol

from .. import *
from .populate_extension import get_url_func

def process_return(response):
    """ Print message dependant on the return from the server (success code) """
    status_code=response.status_code
    if status_code!=HTTPStatus.OK:
        detail=str(response.json()['detail'])
        raise Exception(f"Request \'{response.url}\' failed with code {status_code}:\n{indent(detail,indent_length=1, indent_character='|   ')}")
    else:
        json_obj=response.json()
        if json_obj is not None:
            if 'message' in json_obj:
                message=indent(json_obj['message'])
                print(f"Successful population with message:\n{message}")
            else:
                print(f"Successful population without message.")
        else:
            print(f"Successful population without message.")


def post_populate(request_code, json=None):
    try:
        response = requests.post( request_code, json=json)
    except requests.exceptions.ConnectionError as hex: # ConnectionError shadows the built-in class!
        raise Exception(f"Could not connect to server, is it running? {hex}")
    process_return(response)


@val_call
def process_arguments(filenames:List[file_pdtc]):
    # Resolve geometry paths in the context of each input before combining batches.
    from pathlib import Path
    contents = []
    for filename in filenames:
        content = load_json_or_yaml(filename)
        rows = content.get("records", []) if isinstance(content, dict) else content
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and str(row.get("geometry", "")).startswith("$HERE/"):
                row["geometry"] = str(Path(filename).resolve().parent / row["geometry"][6:])
        contents.append(content)

    if len(contents) < 2:
        return (contents[0], filenames[0]) if contents else (None, None)

    # Keep row order and require shared batch options to agree across files.
    if all(isinstance(content, list) for content in contents):
        return [item for content in contents for item in content], filenames[0]
    merged = {}
    for content in contents:
        if isinstance(content, list):
            content = {"records": content}
        if not isinstance(content, dict):
            raise ValueError("Expected a list or mapping in each population file")
        for key, value in content.items():
            if key in ("records", "inchi_keys", "codes"):
                if not isinstance(value, list):
                    raise ValueError(f"{key} must be a list")
                merged.setdefault(key, []).extend(value)
            elif key in merged and merged[key] != value:
                raise ValueError(f"Conflicting batch option {key} across population files")
            else:
                merged[key] = value
    return merged, filenames[0]
