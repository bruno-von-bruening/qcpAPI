"""Run a checkpoint partition through run_camcasp's PART interface."""

from util.producers import PartitionMethod
import json
from pathlib import Path
from shlex import join
import traceback

import numpy as np
import yaml
from qcp_global_utils.shell_processes.execution import run_shell_command
from qcp_objects.file_readers.camcasp_reader import read_camcasp_solution
from qcp_objects.objects.properties import geometry

from orm_import.database_declaration import Distributed_Multipoles, ISA_Weights, MOM_File, grid_setup
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from run_routines.resource_usage import resource_summary
from util.camcasp import check_dma_grid
from run_routines.worker_config import worker_example, edit_config
from . import molecular_radial_basis
from .run_partitioning import read_distributed_moments


def apply_camcasp_grid(document: dict, grid: grid_setup | None) -> None:
    """Apply a stored quadrature to a run_camcasp YAML mapping in place."""
    # Analytical DMA has no integration grid.
    method = document["part_method"]
    if method == "DMA":
        settings = document["part_settings"]
        check_dma_grid(settings, grid)
        if grid is None:
            if document["grid"] is not None:
                raise ValueError("Expected a null DMA0 example grid")
            return
    elif method != "BS-ISA" or grid is None:
        raise ValueError("Expected DMA or BS-ISA with a CamCASP grid")

    # DMA stores smoothing under part_settings. Keep quality and neighbour controls intact.
    recipe = grid.camcasp_grid()
    if method == "DMA":
        edit_config(settings, {"becke_smoothing": recipe.pop("becke_smoothing")})
    edit_config(document["grid"], recipe, "grid.")


def partition_input(record, checkpoint, wfn, grid, *, template):
    # Apply only the scientific options stored on this calculation.
    settings = json.loads(record.settings)
    method = "BS-ISA" if record.method == PartitionMethod.BSISA else "DMA"
    if template["part_method"] != method:
        raise ValueError("CamCASP template does not match the requested partitioning method")
    multipoles = dict(max_rank=settings.pop("max_rank"))
    if method == "BS-ISA":
        settings["isa_basis"] = settings.pop("basis")
        edit_config(template["grid"], {"algorithms": settings.pop("algorithms")})
        multipoles["compute_on_grid"] = settings.pop("compute_on_grid")
        multipoles["grid_algorithm"] = settings.pop("grid_algorithm")
    else:
        check_dma_grid(settings, grid)
        if grid is not None and settings["becke_smoothing"] != grid.becke_order:
            raise ValueError("DMA smoothing must match the selected grid")

    wave = dict(fchk=str(checkpoint.resolve()), qm_method=wfn.method, qm_basis=wfn.basis)
    edit_config(template, dict(input=dict(wave_function=wave), part_settings=settings, multipoles=multipoles))
    apply_camcasp_grid(template, grid)
    return template


def read_weights(path, record_id, sites):
    # Check the molecular convergence flag before reusing the shape functions.
    reader = read_camcasp_solution(str(path))
    if reader.converged is False:
        raise ValueError("BS-ISA did not converge")
    solution = reader.dic

    # The reader combines the rounded COORDS and SITES fields. Keep the
    # checkpoint centers after checking absolute displacements in bohr.
    sites.units.LENGTH = "BOHR"
    centers = np.asarray(sites.coordinates)
    if centers.shape != np.shape(solution["coordinates"]) or not np.allclose(
            centers, solution["coordinates"], atol=1e-6, rtol=0):
        raise ValueError("BS-ISA sites do not match the checkpoint")
    basis = molecular_radial_basis(atom_types=solution["atom_types"], centers=centers.tolist(),
                                   basis_expansions=solution["atoms"])
    return ISA_Weights(id=record_id, **basis.for_qcAPI())


def run_camcasp(python, driver, tracker, record, *, checkpoint, wfn, grid):
    files, children = {}, {}
    usage = {}
    try:
        # Generate the YAML in the worker environment which owns its defaults.
        example = "BS-ISA" if record.method == PartitionMethod.BSISA else ("DMA0" if grid is None else "DMA")
        source = example.lower().replace("-", "_") + ".yaml"
        template = worker_example([python, driver, "part", "--example", example], source, job="PART")
        document = partition_input(record, checkpoint, wfn, grid, template=template)
        Path("partition.yaml").write_text(yaml.safe_dump(document, sort_keys=False))

        # The runner measures its own process tree, including native CamCASP.
        run_shell_command(join(["env", f"SCRATCH={Path.cwd()}", f"CAMCASP_SCRATCH={Path.cwd()}",
                                f"OMP_NUM_THREADS={tracker.num_threads or 1}", python, driver,
                                "part", "--settings", "partition.yaml", "--exc"]),
                          stdout_file="camcasp.out", stderr_file="camcasp.err")
        target = "part" if record.method == PartitionMethod.BSISA else "dma"
        storage = yaml.safe_load(Path(f"STORAGE_{checkpoint.stem}_{target}.yaml").read_text())
        usage = resource_summary(storage["resource_usage"])
        usage["timing_list"] = json.dumps(storage["timings"])

        # Read the files indexed by this run, including any numbered ISA solution.
        outputs = storage["files"]
        sites = geometry(str(checkpoint))
        if record.method == PartitionMethod.BSISA:
            children[ISA_Weights.__name__] = read_weights(Path(outputs["solution"]), record.id, sites)
        key = "grid_multipoles" if document["multipoles"].get("compute_on_grid") else "multipoles"
        moment_file = Path(outputs[key])
        moments = read_distributed_moments(moment_file.resolve(), record.id, site_geometry=sites)
        children[Distributed_Multipoles.__name__] = moments
        files[MOM_File.__name__] = str(moment_file.resolve())
        record.status = RecordStatus.succeeded
    except Exception as exc:
        # Older MOM readers put the parse failure only in the exception chain.
        detail = str(exc) or type(exc).__name__
        cause = exc.__cause__
        if cause is not None and detail.endswith(":"):
            detail += f" {str(cause) or type(cause).__name__}"
        tracker.add_error(f"Could not complete {record.method}: {detail}")

        # Keep the traceback in the archived job even after scratch cleanup.
        try:
            with Path("camcasp.err").open("a", encoding="utf-8") as log:
                traceback.print_exc(file=log)
        except OSError as error:
            tracker.add_warning(f"Could not save CamCASP traceback: {error}")
        record.status = RecordStatus.failed
        children.clear()
    run_data = my_run_data(run_directory=tracker.working_dir, resource_usage=usage)
    return tracker, job_results(record=record, run_data=run_data,
                                sub_entries=children, files_for_entries=files)
