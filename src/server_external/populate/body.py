import pickle
from fastapi.encoders import jsonable_encoder
from util.util import auto_inchi
from util.auxiliary import indent
from qcp_global_utils.encoding_and_conversion.encoding import element_symbol_to_nuclear_charge, nuclear_charge_to_element_symbol

from .. import *
from orm_import.utils import get_job_for_tag
from .populate_extension import get_url_func

def process_return(response):
    """ Print message dependant on the return from the server (success code) """
    status_code=response.status_code
    if status_code!=HTTPStatus.OK:
        detail=str(response.json()['detail'])
        raise Exception(f"Request \'{response.url}\' failed with code {status_code}:\n{indent(detail,indent_length=1, indent_character='|   ')}")

    # Preserve the server's aligned columns, including multiline tag comments.
    result = response.json() or {}
    print(result.get("message") or "Population completed.")


def post_populate(request_code, json=None):
    try:
        response = requests.post( request_code, json=json)
    except requests.exceptions.ConnectionError as hex: # ConnectionError shadows the built-in class!
        raise Exception(f"Could not connect to server, is it running? {hex}")
    process_return(response)


def population_inputs(names, filenames):
    """Resolve all sections before sending the first request. CLI order determines submission order."""
    selections = [get_job_for_tag(name) for name in names]
    groups = {selection: [] for selection in selections}
    if len(groups) != len(names):
        raise ValueError("Select each population property only once")

    for path in filenames:
        content = load_json_or_yaml(path)
        if len(groups) == 1:
            groups[selections[0]].append((path, content))
            continue

        # A misspelled or absent section must never default to every eligible parent.
        if not isinstance(content, dict) or not content:
            raise ValueError(f"{path} needs one section per selected property")
        seen = set()
        for key, section in content.items():
            selection = get_job_for_tag(key)
            if selection not in groups or selection in seen:
                raise ValueError(f"Unexpected or repeated population section {key!r} in {path}")
            seen.add(selection)
            if section is not None and not isinstance(section, (dict, list)):
                raise ValueError(f"Expected a mapping or list under {key!r} in {path}")
            groups[selection].append((path, None if section == {} else section))

    for selection, sources in groups.items():
        if filenames and not sources:
            raise ValueError(f"Missing section for {selection.model.__name__}")
        if len(sources) > 1 and any(content is None for _, content in sources):
            raise ValueError(f"Cannot combine defaults with more inputs for {selection.model.__name__}")
    return groups


def process_arguments(sources):
    # Resolve geometry paths in the context of each input before combining batches.
    from pathlib import Path
    contents = []
    for filename, content in sources:
        rows = content.get("records", []) if isinstance(content, dict) else content
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and str(row.get("geometry", "")).startswith("$HERE/"):
                row["geometry"] = str(Path(filename).resolve().parent / row["geometry"][6:])
        contents.append(content)

    if len(contents) < 2:
        return (contents[0], sources[0][0]) if contents else (None, None)

    # Keep row order and require shared batch options to agree across files.
    if all(isinstance(content, list) for content in contents):
        return [item for content in contents for item in content], sources[0][0]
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
    return merged, sources[0][0]
