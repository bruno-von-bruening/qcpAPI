import json
import math
from pathlib import Path
from shlex import join

import numpy as np

from qcp_global_utils.shell_processes.execution import run_shell_command
from qcp_objects.objects.properties import DistributedMultipoleMoments

from orm_import.database_declaration import (
    Distributed_Multipoles,
    ElectrostaticPartitioning,
    ISA_Weights,
    MOM_File,
)
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.data_passing import job_results, my_run_data
from util.import_helper import val_call
from util.run_utils import Tracker

from . import molecular_radial_basis


def read_distributed_moments(moment_file, partitioning_id, site_geometry=None):
    # Parse the MOM file in qcp_objects and let qcp_orm encode it for storage.
    moments = DistributedMultipoleMoments(moment_file)

    if site_geometry is not None:
        # CamCASP labels sites by atom index. Match the checkpoint before assigning atom types.
        site_geometry.units.LENGTH = moments.length_units
        if (np.shape(site_geometry.coordinates) != moments.atom_coordinates.shape
                or not np.allclose(site_geometry.coordinates, moments.atom_coordinates, atol=1e-7, rtol=0)):
            raise ValueError("GDMA site coordinates differ from the checkpoint geometry")
        moments.atom_types = site_geometry.atom_types
    return Distributed_Multipoles.from_object(moments, id=partitioning_id)


def recover_horton_results(partitioning_id: int):
    # Load the distributed moments and the fitted stockholder weights for this run.
    files = json.loads(Path("results.json").read_text())["files"]
    moment_file = Path(files["moments"]).resolve()
    moments = read_distributed_moments(moment_file, partitioning_id)

    solution_file = Path(files["solution"])
    solution = json.loads(solution_file.read_text())
    if "basis_expansions" in solution:
        radial_basis = molecular_radial_basis(**solution)
    else:
        radial_basis = molecular_radial_basis(str(solution_file))
    weights = radial_basis.for_qcAPI()

    kld_history = Path(files["kld_history"])
    history = [
        float(line) for line in kld_history.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not history or not math.isfinite(history[-1]):
        raise ValueError(f"No finite final KLD value in {kld_history}")

    return (
        moments,
        ISA_Weights(id=partitioning_id, **weights),
        str(moment_file),
        history[-1],
    )


@val_call
def exc_partitioning(
    python: str, horton_script: str, tracker: Tracker, record: ElectrostaticPartitioning,
    *, checkpoint: Path,
) -> tuple[Tracker, job_results]:
    run_data = my_run_data(run_directory=tracker.working_dir)
    sub_entries = {}
    files_for_entries = {}
    try:
        method = getattr(record.method, "value", record.method)
        if method not in {"MBIS", "LISA"}:
            raise ValueError(f"Horton partitioning supports MBIS and LISA, got {method}")

        args = [
            python, horton_script,
            "--method", method, "--wfn", str(checkpoint), "--ang_grid_dens", "insane", "--exc",
        ]
        basis = json.loads(record.settings).get("basis")
        if basis is not None:
            args.extend(["--basis", basis])
        run_shell_command(join(args), stdout_file="horton.out", stderr_file="horton.err")

        moments, weights, moment_file, kld = recover_horton_results(record.id)
        sub_entries = {
            Distributed_Multipoles.__name__: moments,
            ISA_Weights.__name__: weights,
        }
        files_for_entries = {MOM_File.__name__: moment_file}
        if "KLD" in type(record).model_fields:
            record.KLD = kld
        record.status = RecordStatus.succeeded
    except Exception as ex:
        tracker.add_error(f"Could not complete Horton partitioning: {ex}")
        record.status = RecordStatus.failed

    return tracker, job_results(
        record=record,
        run_data=run_data,
        run_info={"status": tracker.status, "status_code": tracker.status_code, "warnings": tracker.warnings},
        sub_entries=sub_entries,
        files_for_entries=files_for_entries,
    )
