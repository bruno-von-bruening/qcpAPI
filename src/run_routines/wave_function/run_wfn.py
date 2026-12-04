from . import *

from math import isfinite

from qcp_versioning.foreign_version import get_foreign_version

from ..psi4.run_psi4_base import job_opts, run_psi4_base
from ..psi4.run_psi4_help import get_fchk_file, get_from_storage


@val_call
def compute_wave_function(
    python, psi4_script, tracker: Tracker, record: Wave_Function, *,
    geom: geometry, max_iter: int | None = None,
) -> Tuple[Tracker, job_results]:
    """Run a Psi4 single point and collect the energy and formatted checkpoint."""
    run_data = my_run_data(run_directory=tracker.working_dir)
    files_for_entries = {}

    try:
        code = Code(code="run_psi4", version_hash=get_foreign_version(python, "run_psi4"))
        tracker, record, run_data = run_psi4_base(
            python, psi4_script, tracker, record, record, geom, job_opts.SINGLE_POINT,
            code, max_iter=max_iter,
        )
        if record.status == RecordStatus.succeeded:
            storage_file = run_data.files["storage_file"]
            energy = float(get_from_storage(storage_file, ["results", "energy"]))
            if not isfinite(energy):
                raise ValueError(f"Invalid single-point energy in {storage_file}: {energy}")
            tracker, files_for_entries = get_fchk_file(tracker, storage_file, id=record.id)
            record.energy = energy
    except Exception as ex:
        tracker.add_error(f"Could not complete wave-function calculation: {ex}")
        record.status = RecordStatus.failed

    results = job_results(
        record=record,
        run_data=run_data,
        run_info={"status": tracker.status, "status_code": tracker.status_code},
        files_for_entries=files_for_entries,
    )
    return tracker, results
