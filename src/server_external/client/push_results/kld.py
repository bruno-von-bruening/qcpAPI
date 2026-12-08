"""Prepare and submit KLD records and their run summaries."""

import json
from pathlib import Path
from socket import gethostname

import requests
import yaml

from orm_import.qcAPI_database import RecordStatus

from .generic import push_results_generic


def populate_kld(address, record, grid):
    response = requests.post(
        f"{address}/populate/KLD_calculation",
        json={"part_id": record.part_id, "grid": grid.model_dump(mode="json")},
    )
    response.raise_for_status()
    record.status = RecordStatus(response.json()["status"])


def push_kld_results(address, record, tracker, *, delete_local=True):
    # Prepare the database payload and its archived copy.
    directory = Path(tracker.working_dir).resolve()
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

    # Read the checkpoint name from the KLD config. The original is already
    # stored as an FCHK_File, so omit the local input and its compressed copies.
    config = yaml.safe_load((directory / "KLD.yaml").read_text())
    checkpoint = config["wave_function"]
    checkpoint_files = {checkpoint, f"{checkpoint}.gz", f"{checkpoint}.xz"}

    # Archive all other run files, including the generated weights and any diagnostics.
    push_results_generic(
        tracker, record, f"{address}/fill/KLD_calculation/{record.part_id}/{record.grid_hash}", data,
        exclude_files=checkpoint_files, delete_local=delete_local,
    )
