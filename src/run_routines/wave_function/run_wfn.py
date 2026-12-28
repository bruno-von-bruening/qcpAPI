from . import *

from math import isfinite

from qcp_objects.convention.multipolar_ordering import CartesianComponentOrder
from qcp_objects.objects.properties import MolecularMultipoleMoments
from orm_import.database_declaration import Molecular_Multipoles

from ..psi4.run_psi4_base import job_opts, run_psi4_base
from ..psi4.run_psi4_help import get_fchk_file, get_from_storage, wave_function_data


def density_multipoles(results, wave_function_id):
    # Single-point workers report available moments in Cartesian component order by label.
    components = results.get("MolMoms_from_dens")
    if components is None:
        return {}
    if not components:
        raise ValueError("Empty MolMoms_from_dens in single-point results")

    # Keep the worker's expansion origin and identify the standalone producer.
    moments = MolecularMultipoleMoments(
        components, ordering=CartesianComponentOrder.LOWER_TRIANGULAR,
        expansion_center=results["properties"]["expansion_center"],
        type_of_center=MolecularMultipoleMoments.__allowed_centers__.CONC,
    )
    entry = Molecular_Multipoles.from_object(
        moments, wfn_id=wave_function_id, evaluated_through=Molecular_Multipoles.eval_kind.density,
        side_result_from=f"{Wave_Function.__name__}%{wave_function_id}", traceless=False,
    )
    return {Molecular_Multipoles.__name__: [entry]}


@val_call
def compute_wave_function(
    python, psi4_script, tracker: Tracker, record: Wave_Function, *,
    geom: geometry, max_iter: int | None = None,
) -> Tuple[Tracker, job_results]:
    """Run a Psi4 single point and collect the energy, checkpoint and available molecular moments."""
    run_data = my_run_data(run_directory=tracker.working_dir)
    files_for_entries = {}
    sub_entries = {}

    try:
        tracker, record, run_data = run_psi4_base(
            python, psi4_script, tracker, record, record, geom, job_opts.SINGLE_POINT,
            None, max_iter=max_iter,
        )
        if record.status == RecordStatus.succeeded:
            storage_file = run_data.files["storage_file"]
            stored = get_from_storage(storage_file, "results")
            energy = float(stored["energy"])
            if not isfinite(energy):
                raise ValueError(f"Invalid single-point energy in {storage_file}: {energy}")
            tracker, files_for_entries = get_fchk_file(tracker, storage_file, id=record.id)
            sub_entries = density_multipoles(stored, record.id) | wave_function_data(stored, record.id)
            record.energy = energy
    except Exception as ex:
        tracker.add_error(f"Could not complete wave-function calculation: {ex}")
        record.status = RecordStatus.failed

    results = job_results(
        record=record,
        run_data=run_data,
        run_info={"status": tracker.status, "status_code": tracker.status_code, "warnings": tracker.warnings},
        files_for_entries=files_for_entries,
        sub_entries=sub_entries,
    )
    return tracker, results
