from pathlib import Path
from socket import gethostname
import tarfile
from tempfile import TemporaryDirectory

import yaml


from . import *

from orm_import.qcAPI_database import RecordStatus


from receiver.get_request import upload_file
from util.sql_util import get_primary_key, is_record_type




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





# Work on that
def process_job_results(tracker:Tracker,results:job_results, serv_adr, worker_id:str, do_test=False, delete_local=True):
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

    request=f"{serv_adr}/fill/{the_model.__name__}/{worker_id}"
    # if   NAME_WFN       == UNIQUE_NAME:
    #     request=f"{serv_adr}/fill/wfn/{worker_id}"
    # elif NAME_PART      == UNIQUE_NAME:
    #     request=f"{serv_adr}/fill/part/{worker_id}"
    # elif UNIQUE_NAME==NAME_IDSURF:
    #     request=f"{serv_adr}/fill/isosurf/{worker_id}"
    # elif NAME_ESPRHO == UNIQUE_NAME:
    #     request=f"{serv_adr}/fill/esprho/{worker_id}"
    # elif NAME_ESPDMP == UNIQUE_NAME:
    #     request=f"{serv_adr}/fill/espdmp/{worker_id}"
    # elif NAME_ESPCMP == UNIQUE_NAME:
    #     request=f"{serv_adr}/fill/espcmp/{worker_id}"
    # elif NAME_DISPOL == UNIQUE_NAME:
    #     request=f"{serv_adr}/fill/dispol/{worker_id}"
    # else:
    #     raise Exception(f"Did not implement case for {UNIQUE_NAME}")
    

    # EXTRACT all the data necessary so that no local files are necessary anymore
    # Store all files that should be stored by uploading them to the central database
    # After that, delete the files to free up space
    os.chdir('..')
    id=get_primary_key(record)
    try:
        from .body import pack_run_directory
        out_fi=os.path.join( results.run_data.run_directory, 'results_for_database.json' )
        with open(out_fi, 'w') as wr:
            json.dump(results.model_dump(), wr, indent=4)
        results.run_data.run_files_to_store.update({f"dumped_results": out_fi}) 
        the_file=pack_run_directory(results.run_data.run_directory, results.run_data.run_directory, the_model, id, worker_id)
    except Exception as ex: 
        raise Exception(f"Could not pack run directory for upload: {ex}") from ex 
    try: # Try and if fails then clean up

        # Upload the data for storage
        try:
            model=get_object_for_tag(f"{the_model.__name__}_Run_Files")
            upload_file( serv_adr, model, id, the_file, delete_old=True)
        except Exception as ex:
            raise Exception(f"Could not upload the RUN FILES: {ex}") from ex

        # Push files will allways be the same array and files will not be changed
        #the_push=partial(push_file_from_tag, files)
        if record.status==RecordStatus.succeeded:
            for tag, file in results.files_for_entries.items():
                if isinstance(file, SQLModel):
                    id=get_primary_key(file)
                    file=file.realpath
                try:
                    upload_file(serv_adr,get_object_for_tag(tag) if isinstance(tag, str) else tag, id,file)
                except Exception as ex:
                    raise Exception(f"Could not upload the file (\'{file}\'): {ex}") from ex
        # Upload the lead record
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
            main_record= record.model_dump(),
            sub_entries= dict( (k, drop_them(v))
                          for k,v in results.sub_entries.items()
            ),
        )
        try:
            response = requests.put(request, json=data )
        except requests.exceptions.Timeout as ex:
            raise Exception(f"Timeout of upload entry with request {request}: {ex}")
        # Check success of request
        status_code=response.status_code
        if status_code == HTTPStatus.OK: # desired

            from receiver.get_request import get_message_and_error
            message, error = get_message_and_error(response)
            print(f"NORMAL RETURN" +
                  #+(f" No message" if message is None else '') + ( f" No errors" if error is None else "" ) +
                  (f"\n  Message={message}" if message else "") +
                  (f"\n  Error={error}" if error else "")
            )
            error=None
        elif status_code == HTTPStatus.NO_CONTENT:
            print(f"Record already converged:\n Will not update record and proceed to next task.")
            error=None
        elif status_code == HTTPStatus.INTERNAL_SERVER_ERROR:
            error=f"Error in processing"
        elif status_code == HTTPStatus.UNPROCESSABLE_ENTITY: # error in function definition
            error= f"Bad communication with function (check function argument)"
        else:
            error= f"Undescribed error"
        
        if not error is None:
            try:
                resp=json.loads(response.text)['detail']
            except:
                resp=response.text
            raise Exception(f"Error updating record ({request}) with code {status_code}: {error}\n{resp}")

    except Exception as ex:
        lead_text=f"Failure in processing return of job and uploading results to server. Error was: {ex}" 
        if do_test:
            # In case this is a test, then keep the run_directory to be able to perform error tracing:
            #   1. add the file name to a file that could be used for clean-up
            #   2. raise the exception and inform the user where run directory is and that it has to be deleted manually
            delete_local=False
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
    finally:
        if delete_local:
            run_dir=results.run_data.run_directory
            try:
                if os.path.isdir(run_dir):
                    run_shell_command(f"rm -r {run_dir}")
            except Exception as ex:
                warn(f"Problem in deleting job run directory ({os.path.realpath(run_dir)}). This is not critical but if these directories are not cleaned this will polute the fiel system")
            print(f"Deleted job run directory: {os.path.realpath(run_dir)}")


def populate_kld(address, record, grid):
    response = requests.post(
        f"{address}/populate/KLD_calculation",
        json={"part_id": record.part_id, "grid": grid.model_dump(mode="json")},
    )
    response.raise_for_status()
    record.status = RecordStatus(response.json()["status"])


def push_kld_result(address, record, tracker):
    from orm_import.database_declaration import KLD_calculation_Run_Files

    directory = Path(tracker.working_dir)
    result_file = directory / "RESULTS_KLD.yaml"
    timings = yaml.safe_load(result_file.read_text())["timings"]
    data = record.model_dump(mode="json", include={"KLD", "KLD_local", "KLD_local_aniso"})
    data["run_summary"] = {
        **tracker.model_dump(for_database=True), "timings": timings, "machine": gethostname(),
    }
    (directory / "results_for_database.json").write_text(
        json.dumps({"main_record": record.model_dump(mode="json"),
                    "run_summary": data["run_summary"]}, indent=2) + "\n",
        encoding="utf-8",
    )
    with TemporaryDirectory(dir=directory) as temporary:
        archive = Path(temporary) / "kld.tar.xz"
        with tarfile.open(archive, "w:xz") as bundle:
            for filename in ("results_for_database.json", "RESULTS_KLD.yaml",
                             "KLD.yaml", "solution.json", "kld.out", "kld.err"):
                bundle.add(directory / filename, arcname=filename, recursive=False)
        upload_file(address, KLD_calculation_Run_Files, record.part_id, str(archive),
                    grid_hash=record.grid_hash)
    response = requests.put(
        f"{address}/fill/KLD_calculation/{record.part_id}/{record.grid_hash}",
        json=data,
    )
    response.raise_for_status()
