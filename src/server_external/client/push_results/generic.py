"""Pack, upload, and clean up run files for any calculation."""

from pathlib import Path
from shutil import copy2, copytree, rmtree
from tempfile import TemporaryDirectory, mkdtemp

import requests
from sqlmodel import SQLModel

from orm_import.qcAPI_database import RecordStatus
from orm_import.utils import get_object_for_tag
from receiver.get_request import upload_file
from util.logging import warn
from util.run_utils import Tracker
from util.sql_util import get_primary_key

from ..util import cd, pack_run_directory


def pack_results_files(
    tracker: Tracker, record: SQLModel, *, run_directory=None, filenames=None, exclude_files=(),
    upload: bool = True,
) -> Path | None:
    """Pack all or selected run entries, applying exclusions to either selection."""
    # Derive the archive name from the mapped record.
    model = type(record)
    key = get_primary_key(record)
    archive_id = "_".join(map(str, key)) if isinstance(key, tuple) else str(key)

    # Pack the files in a temporary workspace.
    directory = Path(run_directory if run_directory is not None else tracker.working_dir).resolve()
    with TemporaryDirectory(dir=directory.parent) as temporary:
        source = directory
        if filenames is not None or exclude_files:
            source = Path(temporary) / "run_files"
            source.mkdir()
            candidates = filenames if filenames is not None else (path.name for path in directory.iterdir())
            for filename in candidates:
                if filename in exclude_files:
                    continue
                entry = directory / filename
                if entry.is_dir() and not entry.is_symlink():
                    copytree(entry, source / filename, symlinks=True)
                else:
                    copy2(entry, source / filename, follow_symlinks=False)

        with cd(temporary):
            archive = Path(pack_run_directory(
                str(source), str(source), model, archive_id, tracker.worker_id,
            ))

        # Keep a local copy when the caller plans to upload it later.
        if not upload:
            output_directory = Path(mkdtemp(prefix="run-files-", dir=directory.parent))
            try:
                archive.replace(output_directory / archive.name)
            except OSError:
                output_directory.rmdir()
                raise
            return output_directory

        # Send the key components separately to the upload endpoint.
        record_id, grid_hash = key if isinstance(key, tuple) else (key, None)
        run_files_model = get_object_for_tag(f"{model.__name__}_Run_Files")
        upload_file(tracker.server_address, run_files_model, record_id, str(archive), grid_hash=grid_hash)
    return None


def push_results_generic(
    tracker: Tracker, record: SQLModel, fill_url: str, data: dict, *,
    run_directory=None, filenames=None, exclude_files=(), files_for_entries=None, delete_local: bool = True,
):
    """Upload a run archive, any separate files, and the result payload before cleanup."""
    # Upload files first so the database only marks the result complete after they are available.
    directory = Path(run_directory if run_directory is not None else tracker.working_dir).resolve()
    pack_results_files(tracker, record, run_directory=directory, filenames=filenames, exclude_files=exclude_files)
    if record.status == RecordStatus.succeeded and files_for_entries:
        for tag, file in files_for_entries.items():
            file_model = get_object_for_tag(tag) if isinstance(tag, str) else tag
            file_id = get_primary_key(record)
            if isinstance(file, SQLModel):
                file_id = get_primary_key(file)
                file = file.realpath
            upload_file(tracker.server_address, file_model, file_id, file)

    # Keep the worker directory available if the result submission fails.
    response = requests.put(fill_url, json=data)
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
