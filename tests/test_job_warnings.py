import logging
import sys
import warnings
from pathlib import Path

import pytest

from util.job_warnings import capture_job_warnings, job_log_warnings


def test_calculation_warnings_stay_with_the_job(capsys):
    # Keep normal output visible, including warnings printed across several writes.
    with pytest.warns(UserWarning, match=r"^first line\nsecond line$"), capture_job_warnings() as messages:
        print("Warn", end="")
        print("ing: rank limited")
        warnings.warn("first line\nsecond line")
        logging.getLogger(__name__).warning("custom logger")
        sys.stderr.write("WARNING: partial last line")
    assert set(messages) == {"rank limited", "first line\nsecond line", "custom logger", "partial last line"}
    assert "Warning: rank limited" in capsys.readouterr().out

    # A subsequent job in the same process starts with its own empty collection.
    with capture_job_warnings() as following:
        print("ordinary output")
    assert not following


def test_scientific_log_warnings(tmp_path):
    # Scientific output can echo input code containing unexecuted warning branches.
    nested = tmp_path / "dma" / "OUT"
    nested.mkdir(parents=True)
    log = nested / "calculation.psi4out"
    log.write_text('print_out(f"WARNING: could not save timing: {ex}")\n'
                   "FCHKWriter: !WARNING! method renamed\n"
                   "  /env/grid.py:889: UserWarning: Lebedev weights are negative\n")
    (tmp_path / "input.log").symlink_to(log)
    assert [message for _, _, message in job_log_warnings(tmp_path)] == [
        "FCHKWriter: !WARNING! method renamed", "Lebedev weights are negative",
    ]


def test_raised_worker_error_retains_warnings_and_directory(tmp_path):
    from orm_import.database_declaration import Wave_Function
    from orm_import.qcAPI_database import RecordStatus
    from server_external.client.body import execute_job_script
    from util.run_utils import Tracker

    # A worker can emit warnings and leave files before a calculation raises.
    record = Wave_Function(method="hf", basis="sto-3g", conformation_id="test")
    tracker = Tracker(record_type=Wave_Function, worker_id="test", main_record_id=record.id,
                      server_address="http://localhost", scratch_dir=str(tmp_path))
    directory = Path(tracker.working_dir)
    assert directory.parent == tmp_path
    directory.mkdir()

    def failing_calculation():
        (directory / "partial.out").write_text("partial output")
        print("WARNING: missing sample")
        raise ValueError("calculation failed")

    tracker, result = execute_job_script(failing_calculation, tracker, record)
    assert result.record.status == RecordStatus.failed
    assert Path(result.run_data.run_directory) == directory
    assert tracker.errors == ["ValueError: calculation failed"]
    assert tracker.warnings == ["missing sample"]
