#!/usr/bin/env python

# import sys, os ; sys.path.insert(1, os.environ['SCR'])
# import modules.mod_utils as m_utl
from shlex import join

from . import *
from orm_import.qcAPI_database import RecordStatus
from util.environment import file
from qcp_global_utils.shell_processes.execution import  run_shell_command

@validate_call
def setup_environment(tracker: Tracker, record_id: str|int, worker_id: str, fchk_file: file, grid_fis: List[file]):
    # Generate jobname and switch to designated work directory
    jobname=f"ESP_{make_jobname(record_id, worker_id)}"
    work_dir=make_dir(jobname)
    os.chdir(work_dir)

    # Check prerequisites
    assert os.path.isfile(fchk_file)
    for grid_fi in grid_fis:
        assert os.path.isfile(grid_fi), f"Not a file: {grid_fi}"
    # Create link to fchk file
    linked_file=f"ln_{os.path.basename(fchk_file)}"
    if os.path.islink(linked_file):
        os.unlink(linked_file)
    run_shell_command(f'ln -s {fchk_file} {linked_file}')

    # Copy the grid_file
    for grid_fi in grid_fis:
        shutil.copy(grid_fi,'.')
    return tracker, work_dir, linked_file, [ os.path.basename(x) for x in grid_fis]


@validate_call
def execute(tracker: Tracker, python_exc: file, script_exc: file, linked_file: file,
            grid_fis: List[file], num_threads: int | None, dispatcher: bool = False):
    # The qcp_dens dispatcher configures threading inside its ESP backend.
    job = ["ESP", "--exe"] if dispatcher else []
    if dispatcher and num_threads is not None:
        job.extend(["--nthreads", str(num_threads)])
    run_shell_command(join([python_exc, script_exc, *job, "--dens", linked_file, "--surf", *grid_fis]))
    return tracker


def run_esp_surf(python_exc, script_exc, fchk_file, surface_file, record, worker_id, num_threads, scratch_dir, do_test,
        dispatcher=False,
):
    """ """
    starting_time=time.time()
    tracker=Tracker()
    record_id=record['id']
    grid_fis=[surface_file]

    converged = RecordStatus.failed
    run_data=None

    tracker,work_dir, dens_file, grid_fis=setup_environment(tracker, record_id, worker_id, fchk_file, grid_fis )

    if tracker.no_error:
        try:
            tracker=execute(tracker, python_exc, script_exc, dens_file, grid_fis, num_threads, dispatcher=dispatcher)
        except Exception as ex:
            tracker.add_error(f"Error in execution {ex}")
    
    # Copy to scratch_dir
    if tracker.no_error:
        try:
            new_dir=os.path.join(scratch_dir, os.path.basename(work_dir))
            os.chdir('..')
            assert os.path.isdir(work_dir)
            cmd=f"cp -r {work_dir} {new_dir}"
            stdout,stderr=run_shell_command(cmd)
            tracker.add_message(" and successful copying")
        except Exception as ex:
            tracker.add_error(f"Error in copying files: {ex} {stderr.decode()}")
            tracker.add_message(' but failed copying')
            raise Exception(ex)
    
    # Recover results
    if tracker.no_error:
        try:
            os.chdir(os.path.realpath(new_dir))
            results_files='results.yaml'
            assert os.path.isfile(results_files), f"Not a file {os.path.realpath(results_files)}"

            with open(results_files, 'r') as rd:
                content=yaml.safe_load(rd)
            try:
                esp_maps=content['files']['esp-maps']
                if len(esp_maps)!=1:
                    raise Exception(f"Expceted exactely one esp map, found {esp_maps}")
                esp_map=list(esp_maps.keys())[0]
            except Exception as ex:
                raise Exception(f"Error in recovering esp maps: {str(ex)}")

            try:
                with open(esp_map,'r') as rd:
                    data=json.load(rd)
                    stats=data['statistics']
                assert isinstance(stats, dict), f"Excpected stats as dictionary, got {type(stats)}:\n{stats}"
            except Exception as ex:
                stats=None
                tracker.add_warning(f"Could not retrieve statistical indicators from {results_files}: {str(ex)}")
            if not isinstance(stats, type(None)):
                try:
                    stats=Map_Stats_Model(**stats)
                    stats=stats.model_dump()
                except Exception as ex:
                    tracker.add_warning(f"Failure in generating {Map_Stats_Model.__name__} fomr map_file=\'{esp_map}\':\n{ex}")
                    stats=None
            
            #with open(esp_map,'r') as rd:
            #    content=json.load(rd)
            #    scalars_bytes=np.array( content['surface_values'], dtype=np.float32 ).tobytes()
            #    with open('test.bytes','wb') as wr:
            #        wr.write(scalars_bytes)
            #esp_map_di={
            #    'file_name' : os.path.basename(esp_map),
            #    'hostname'  : os.uname()[1],
            #    'path_to_container' : os.path.relpath(os.path.realpath(os.path.dirname(esp_map)), os.environ['HOME']),
            #    'path_in_container' : '.',
            #}

            run_data=dict(
                files={
                    DNS_ESP_SRF_File.__name__:os.path.realpath(esp_map)
                },
                sub_entries={
                    DNS_ESP_SRF_Stats.__name__: stats
                },
            )
            converged = RecordStatus.succeeded
        except Exception as ex:
            if do_test:
                raise Exception(f"Error in recovering results: {str(ex)}")
    
    record.update({"converged":converged, **tracker.model_dump()})
    run_info={'status':tracker.status, 'status_code':tracker.status_code}
    record.update({"run_data":run_data, 'run_info':run_info})
    return record
    

    
