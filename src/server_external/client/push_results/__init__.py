"""Entry points for packing and submitting worker results."""

from qcpAPI.data_passing import job_results
from util.job_warnings import job_log_warnings
from util.run_utils import Tracker

from ..util import cd
from .generic import pack_results_files, push_results_generic
from .standard import check_record_convereged, get_name_from_record, push_standard_results

__all__ = [
    "check_record_convereged",
    "get_name_from_record",
    "pack_results_files",
    "process_job_results",
    "push_results_generic",
    "push_standard_results",
]


def finalize_diagnostics(tracker, results, client_warnings):
    # Finalize the same warnings for the archived payload and its database row.
    for message in client_warnings:
        tracker.add_warning(message)
    for _, _, message in job_log_warnings(results.run_data.run_directory):
        tracker.add_warning(message)
    results.run_info.update(warnings=tracker.warnings, status=tracker.status, status_code=tracker.status_code)


def process_job_results(
    tracker: Tracker, results: job_results, serv_adr, worker_id: str,
    do_test=False, delete_local=True, *, client_warnings=(),
):
    """Collect worker diagnostics and submit the calculation and its run files."""
    finalize_diagnostics(tracker, results, client_warnings)

    # Preserve the standard handler's working-directory context for its output files.
    with cd(tracker.working_dir):
        return push_standard_results(tracker, results, serv_adr, worker_id, do_test=do_test, delete_local=delete_local)
