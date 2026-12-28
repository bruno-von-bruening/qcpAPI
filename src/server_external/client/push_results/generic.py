"""Pack, upload, and clean up run files for any calculation."""

from pathlib import Path
import re
from shutil import rmtree
import tarfile
from tempfile import TemporaryDirectory, mkdtemp
from typing import NamedTuple

import requests
from sqlmodel import SQLModel

from orm_import.database_declaration import ElectrostaticPartitioning
from orm_import.qcAPI_database import RecordStatus
from orm_import.utils import get_object_for_tag
from receiver.get_request import upload_file
from util.http_util import retry_connect
from util.logging import warn
from util.producers import CAMCASP_METHODS
from util.run_utils import Tracker
from util.sql_util import get_primary_key

_CAMCASP_SCRATCH = re.compile(
    r"^TMP_|\.(?:movecs|fchk)(?:\.(?:xz|gz|bz2|zst|zstd|lzma|lz4|zip|Z))*$", re.IGNORECASE,
)


class StandaloneFile(NamedTuple):
    tag: str | type
    key: str | int
    path: Path


def standalone_files(record, files_for_entries, directory):
    # Failed jobs have no separate uploads. Preserve their partial results in the archive.
    if record.status != RecordStatus.succeeded:
        return []

    # Side results such as a wave function can own a different key from the lead job.
    files = []
    for tag, output in (files_for_entries or {}).items():
        if isinstance(output, SQLModel):
            key, path = get_primary_key(output), output.realpath
        else:
            key, path = get_primary_key(record), output
        files.append(StandaloneFile(tag, key, (Path(directory) / path).resolve(strict=True)))
    return files


def _write_archive(archive, directory, filenames, excluded, camcasp):
    # A selection may name individual files below a shared parent directory.
    selected = {directory} if filenames is None else {directory / name for name in filenames}

    # Skip entries before tar reads them or registers them as hard-link targets.
    def add(entry):
        relative = entry.relative_to(directory)
        if entry in excluded or (camcasp and _CAMCASP_SCRATCH.search(entry.name)):
            return
        if not any(entry.is_relative_to(path) or path.is_relative_to(entry) for path in selected):
            return
        bundle.add(entry, arcname=root / relative, recursive=False)
        if not entry.is_symlink() and entry.is_dir():
            for child in entry.iterdir():
                add(child)

    # Stream directly from scratch without copying the run or creating an intermediate tar.
    root = Path(archive.name.removesuffix(".tar.xz"))
    with tarfile.open(archive, "w:xz") as bundle:
        bundle.add(directory, arcname=root, recursive=False)
        for entry in directory.iterdir():
            add(entry)


def pack_results_files(
    tracker: Tracker, record: SQLModel, *, run_directory=None, filenames=None, exclude_files=(),
    outputs=(), upload: bool = True,
) -> Path | None:
    """Pack all or selected run entries, applying exclusions to either selection."""
    # Derive the archive name from the mapped record.
    model = type(record)
    key = get_primary_key(record)
    archive_id = "_".join(map(str, key)) if isinstance(key, tuple) else str(key)

    # Match exact paths so an unrelated file with the same basename survives.
    directory = Path(run_directory if run_directory is not None else tracker.working_dir).resolve()
    excluded = {directory / name for name in exclude_files}
    excluded.update(output.path for output in outputs)
    camcasp = isinstance(record, ElectrostaticPartitioning) and record.method in CAMCASP_METHODS

    # Preserve the existing archive layout for both upload paths.
    with TemporaryDirectory(dir=directory.parent) as temporary:
        archive = Path(temporary) / f"{model.__name__}_{archive_id}_WID-{tracker.worker_id}_STORAGE.tar.xz"
        _write_archive(archive, directory, filenames, excluded, camcasp)

        # Keep a local copy when the caller plans to upload it later.
        if not upload:
            output_directory = Path(mkdtemp(prefix="run-files-", dir=directory.parent))
            try:
                archive.replace(output_directory / archive.name)
            except OSError:
                output_directory.rmdir()
                raise
            return output_directory

        # Run files share the primary key of the calculation.
        run_files_model = get_object_for_tag(f"{model.__name__}_Run_Files")
        upload_file(tracker.server_address, run_files_model, key, str(archive), worker_id=tracker.worker_id)
    return None


def push_results_generic(
    tracker: Tracker, record: SQLModel, fill_url: str, data: dict, *,
    run_directory=None, filenames=None, exclude_files=(), files_for_entries=None, delete_local: bool = True,
):
    """Upload a run archive, any separate files, and the result payload before cleanup."""
    # Upload files first so the database only marks the result complete after they are available.
    directory = Path(run_directory if run_directory is not None else tracker.working_dir).resolve()
    outputs = standalone_files(record, files_for_entries, directory)
    pack_results_files(tracker, record, run_directory=directory, filenames=filenames,
                       exclude_files=exclude_files, outputs=outputs)
    for tag, key, path in outputs:
        file_model = get_object_for_tag(tag) if isinstance(tag, str) else tag
        upload_file(tracker.server_address, file_model, key, str(path), worker_id=tracker.worker_id)

    # Keep the worker directory available if the result submission fails.
    response = retry_connect(requests.put, fill_url, json=data)
    if not 200 <= response.status_code < 300:
        raise requests.HTTPError(
            f"Result upload to {fill_url} returned HTTP {response.status_code}: {response.text}", response=response,
        )

    # Report cleanup errors separately because the server already accepted the results.
    if delete_local:
        try:
            rmtree(directory)
        except OSError as ex:
            warn(f"Could not delete job run directory {directory}: {ex}")
        else:
            print(f"Deleted job run directory: {directory}")
    return response
