"""Entry points for packing and submitting worker results."""

from sqlmodel import SQLModel

from orm_import.database_declaration import KLD_calculation
from qcpAPI.data_passing import job_results
from util.job_warnings import job_log_warnings
from util.run_utils import Tracker
from util.sql_util import is_record_type

from ..util import cd
from .generic import pack_results_files, push_results_generic
from .kld import populate_kld, push_kld_results
from .standard import check_record_convereged, get_name_from_record, push_standard_results

# Keep the original import available to callers using the KLD function directly.
push_kld_result = push_kld_results

__all__ = [
    "check_record_convereged",
    "get_name_from_record",
    "pack_results_files",
    "populate_kld",
    "process_job_results",
    "push_kld_result",
    "push_kld_results",
    "push_results_generic",
    "push_standard_results",
]


def process_job_results(
    tracker: Tracker, results: job_results | SQLModel, serv_adr, worker_id: str,
    do_test=False, delete_local=True, *, client_warnings=(),
):
    """Choose the submission function from the calculation's record type."""
    # Finalize the same warnings for the archived payload and its database row.
    for message in client_warnings:
        tracker.add_warning(message)
    directory = results.run_data.run_directory if isinstance(results, job_results) else tracker.working_dir
    for _, _, message in job_log_warnings(directory):
        tracker.add_warning(message)
    if isinstance(results, job_results):
        results.run_info.update(warnings=tracker.warnings, status=tracker.status, status_code=tracker.status_code)

    record = results.record if isinstance(results, job_results) else results
    if is_record_type(record, KLD_calculation):
        return push_kld_results(serv_adr, record, tracker, delete_local=delete_local)

    # Preserve the standard handler's working-directory context for its output files.
    with cd(tracker.working_dir):
        return push_standard_results(tracker, results, serv_adr, worker_id, do_test=do_test, delete_local=delete_local)
