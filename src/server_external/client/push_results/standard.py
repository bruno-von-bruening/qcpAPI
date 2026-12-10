"""Prepare and submit the standard worker result payload."""

import json
import os
from http import HTTPStatus
from typing import List

from qcp_global_utils.shell_processes.execution import run_shell_command
from sqlmodel import SQLModel

from orm_import.database_declaration import Hirshfeld_Partitioning, Wave_Function
from orm_import.qcAPI_database import RecordStatus
from orm_import.utils import get_object_for_tag
from qcpAPI.data_passing import job_results
from receiver.get_request import get_message_and_error
from util.import_helper import val_call
from util.run_utils import Tracker
from util.sql_util import get_primary_key, is_record_type

from .generic import push_results_generic


def get_name_from_record(entry:dict) -> str:
    assert '__name__' in entry, f"Expected entry to have a key '__name__', got {list(entry.keys())}"
    UNIQUE_NAME=entry['__name__']
    assert isinstance(UNIQUE_NAME, str), f"Expected entry['__name__'] to be a string, got {type(UNIQUE_NAME)}"
    return UNIQUE_NAME


@val_call
def check_record_convereged(tracker,entry:SQLModel) -> bool:
    if entry.status!=RecordStatus.succeeded:
        message=f"Failed to compute property {type(entry).__name__}:"
        errors=tracker.errors
        if isinstance(errors, str):
            errors=json.loads(errors)
        if len(errors)==0:
            message+=f"\nNo errors message pushed from calculation"
        else:
            for e in errors:
                message+=f'\n{e}'
        raise Exception(message)
    else:
        return True


def push_standard_results(tracker:Tracker,results:job_results, serv_adr, worker_id:str, do_test=False, delete_local=True):
    """
    1. Process the results of the job to universal form for upload
    2. push them to the server

    delete_local: if True, then delete files after upload
    """
    record=results.record
    the_model=type(record)

    import socket
    socket.gethostname()
    # Wave-function and partitioning runs have archives and no run-summary tables.
    if not (
        is_record_type(record, Wave_Function)
        or is_record_type(record, Hirshfeld_Partitioning)
    ):
        run_data_model = get_object_for_tag(f"{the_model.__name__}_Run_Summary")
        run_data = run_data_model(
            **tracker.model_dump(for_database=True),
            **results.run_data.resource_usage,
            id=get_primary_key(record),
        )
        results.sub_entries[run_data_model.__name__] = run_data

    # The entry should correspond to a SQLModel class
    # the_model=get_object_for_tag(UNIQUE_NAME)

    results.inherit_id_to_subentries()


    if do_test:
        try:
            check_record_convereged(tracker,record)
        except Exception as ex: raise Exception(f"Record did not converged. Terminating since test was requested."+
                                                f"\nThe run directory is {os.path.realpath(results.run_data.run_directory)}:\n {ex}") from ex

    # Leave the worker directory before submitting results and cleaning up.
    os.chdir('..')
    try:
        out_fi=os.path.join( results.run_data.run_directory, 'results_for_database.json' )
        with open(out_fi, 'w') as wr:
            json.dump(results.model_dump(), wr, indent=4)
        results.run_data.run_files_to_store.update({f"dumped_results": out_fi})
    except Exception as ex:
        raise Exception(f"Could not prepare results_for_database.json for upload: {ex}") from ex
    try:
        # Serialize the lead record and its related entries for the fill endpoint.
        def drop_them(v:dict|List[dict]|SQLModel|List[SQLModel]):
            if isinstance(v,list):
                return [ drop_them(vi) for vi in v ]
            elif isinstance(v,dict):
                return { k: drop_them(vi) for k,vi in v.items() }
            elif issubclass(type(v), SQLModel):
                if hasattr(v, 'validated'):
                    return v.validated().model_dump()
                else:
                    return v.model_dump()
            else:
                return v
        data=dict(
            main_record=record.model_dump(mode="json"),
            sub_entries= dict( (k, drop_them(v))
                          for k,v in results.sub_entries.items()
            ),
        )
        response = push_results_generic(
            tracker, record, f"{serv_adr}/fill/{the_model.__name__}/{worker_id}", data,
            run_directory=results.run_data.run_directory, files_for_entries=results.files_for_entries,
            delete_local=delete_local,
        )

    except Exception as ex:
        lead_text=f"Failure in processing return of job and uploading results to server. Error was: {ex}"
        if do_test:
            # In case this is a test, then keep the run_directory to be able to perform error tracing:
            #   1. add the file name to a file that could be used for clean-up
            #   2. raise the exception and inform the user where run directory is and that it has to be deleted manually
            run_directory=results.run_data.run_directory
            def store_path_to_be_deleted():
                qcAPI_hidden_dir=f"{os.environ['HOME']}/.qcpAPI"
                if not os.path.isdir(qcAPI_hidden_dir):
                    os.mkdir(qcAPI_hidden_dir)
                to_delete_file=os.path.join( qcAPI_hidden_dir, f"files_to_be_deleted.txt")
                if not os.path.isfile(to_delete_file): run_shell_command(f"touch {to_delete_file}")
                # Append directory to be deleted to the file keeping track of this
                run_shell_command( f"sed -i '$ a\{run_directory}' {to_delete_file}" ) # avoided appending with >> since my function does not like it
            store_path_to_be_deleted()
            raise Exception(f"{lead_text}\n The job run directory {os.path.realpath(results.run_data.run_directory)} was not deleted and could serve for error tracing. Please delete after you finished you anlaysis.") from ex
        else:
            raise Exception(lead_text) from ex

    # Show the outcome returned by the standard fill endpoint.
    if response.status_code == HTTPStatus.OK:
        message, error = get_message_and_error(response)
        print("NORMAL RETURN"
              + (f"\n  Message={message}" if message else "")
              + (f"\n  Error={error}" if error else ""))
    elif response.status_code == HTTPStatus.NO_CONTENT:
        print("Record already converged. Proceeding to the next task.")
