"""Run a checkpoint partition through run_camcasp's PART interface."""

import json
from pathlib import Path
from shlex import join

import numpy as np
import yaml
from qcp_global_utils.shell_processes.execution import run_shell_command
from qcp_objects.file_readers.camcasp_reader import read_camcasp_solution
from qcp_objects.objects.properties import geometry

from orm_import.database_declaration import Distributed_Multipoles, ISA_Weights, MOM_File, grid_setup
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from run_routines.resource_usage import resource_summary
from util.camcasp import DMASettings, camcasp_settings
from . import molecular_radial_basis
from .run_partitioning import read_distributed_moments


def apply_camcasp_grid(document: dict, grid: grid_setup | None) -> None:
    """Apply a stored quadrature to a run_camcasp YAML mapping in place."""
    # Analytical DMA has no integration grid.
    method = document["part_method"]
    if method == "DMA":
        settings = document.setdefault("part_settings", {})
        DMASettings.model_validate(settings).check_grid(grid)
        if grid is None:
            document["grid"] = None
            return
    elif method != "BS-ISA" or grid is None:
        raise ValueError("Expected DMA or BS-ISA with a CamCASP grid")

    # Preserve template-specific algorithms, quality and neighbour settings.
    recipe = grid.camcasp_grid()
    if method == "DMA":
        settings["becke_smoothing"] = recipe["becke_smoothing"]
    document["grid"] = {**(document.get("grid") or {}), **recipe}


def partition_input(record, checkpoint, wfn, grid, *, template=None):
    # Translate API names into the worker's separate method, grid and rank sections.
    options = camcasp_settings(record.method, record.settings)
    settings = options.model_dump()
    multipoles = dict(max_rank=settings.pop("max_rank"))
    method = "BS-ISA" if record.method == "BSISA" else "DMA"
    document = template if template is not None else {"job": "PART", "part_method": method}
    if document["part_method"] != method:
        raise ValueError("CamCASP template does not match the requested partitioning method")
    if record.method == "BSISA":
        settings["isa_basis"] = settings.pop("basis")
        document.setdefault("grid", {})["algorithms"] = settings.pop("algorithms")
        multipoles["compute_on_grid"] = settings.pop("compute_on_grid")
        multipoles["grid_algorithm"] = settings.pop("grid_algorithm")
    elif grid is not None and options.switch > 0 and settings["becke_smoothing"] != grid.becke_order:
        raise ValueError("DMA smoothing must match the selected grid")

    # Apply the recovered grid last, just as for an editable YAML template.
    wave = document.setdefault("input", {}).setdefault("wave_function", {})
    wave.update(fchk=str(checkpoint.resolve()), qm_method=wfn.method, qm_basis=wfn.basis)
    document.setdefault("part_settings", {}).update(settings)
    document.setdefault("multipoles", {}).update(multipoles)
    apply_camcasp_grid(document, grid)
    return document


def read_weights(path, record_id, sites):
    # Check the molecular convergence flag before reusing the shape functions.
    reader = read_camcasp_solution(str(path))
    if reader.converged is False:
        raise ValueError("BS-ISA did not converge")
    solution = reader.dic

    # ISA rounds bohr coordinates to six decimals. Retain the checkpoint grid centers.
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
        example = "BS-ISA" if record.method == "BSISA" else ("DMA0" if grid is None else "DMA")
        run_shell_command(join([python, driver, "part", "--example", example]),
                          stdout_file="template.out", stderr_file="template.err")
        source = Path(example.lower().replace("-", "_") + ".yaml")
        document = partition_input(record, checkpoint, wfn, grid, template=yaml.safe_load(source.read_text()))
        Path("partition.yaml").write_text(yaml.safe_dump(document, sort_keys=False))

        # The runner measures its own process tree, including native CamCASP.
        run_shell_command(join(["env", f"SCRATCH={Path.cwd()}", f"CAMCASP_SCRATCH={Path.cwd()}",
                                f"OMP_NUM_THREADS={tracker.num_threads or 1}", python, driver,
                                "part", "--settings", "partition.yaml", "--exc"]),
                          stdout_file="camcasp.out", stderr_file="camcasp.err")
        target = "part" if record.method == "BSISA" else "dma"
        storage = yaml.safe_load(Path(f"STORAGE_{checkpoint.stem}_{target}.yaml").read_text())
        usage = resource_summary(storage["resource_usage"])
        usage["timing_list"] = json.dumps(storage["timings"])

        # Read the files indexed by this run, including any numbered ISA solution.
        outputs = storage["files"]
        sites = geometry(str(checkpoint))
        if record.method == "BSISA":
            children[ISA_Weights.__name__] = read_weights(Path(outputs["solution"]), record.id, sites)
        key = "grid_multipoles" if document["multipoles"].get("compute_on_grid") else "multipoles"
        moment_file = Path(outputs[key])
        moments = read_distributed_moments(moment_file.resolve(), record.id, site_geometry=sites)
        children[Distributed_Multipoles.__name__] = moments
        files[MOM_File.__name__] = str(moment_file.resolve())
        record.status = RecordStatus.succeeded
    except Exception as exc:
        tracker.add_error(f"Could not complete {record.method}: {exc}")
        record.status = RecordStatus.failed
        children.clear()
    run_data = my_run_data(run_directory=tracker.working_dir, resource_usage=usage)
    return tracker, job_results(record=record, run_data=run_data,
                                sub_entries=children, files_for_entries=files)
