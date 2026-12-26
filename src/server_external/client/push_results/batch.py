"""On-disk queue for completed jobs awaiting acknowledgement."""

from contextlib import ExitStack
import argparse
import json
from time import sleep
from pathlib import Path
from tempfile import mkdtemp
from uuid import UUID

import httpx
from sqlmodel import SQLModel
from util.http_util import retry_connect
from orm_import.qcAPI_database import RecordStatus

from . import finalize_diagnostics
from .generic import pack_results_files
from .standard import prepare_standard_results


def write_json(path, value):
    # Publish a manifest only after its complete contents have been written.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, allow_nan=False))
    temporary.replace(path)


class UploadQueue:
    def __init__(self, path):
        self.path = Path(path)

    @classmethod
    def create(cls, target, jobs, address):
        # Record all reservations so a restart can release work without a ready result.
        queue = cls(mkdtemp(prefix="job-uploads-", dir=target))
        claims = [dict(model=j.record_type, worker_id=j.worker_id, id=j.record.id,
                       timestamp=j.record.timestamp) for j in jobs]
        write_json(queue.path / "claims.json", claims)
        # Save a portable entry point alongside the manifest, before starting any jobs.
        script = queue.path / "recover.py"
        script.write_text(
            "from pathlib import Path\n"
            "from server_external.client.push_results.batch import recover\n\n"
            f"recover(Path(__file__).resolve().parent, {str(address)!r})\n"
        )
        print(f"Job upload queue: {queue.path}", flush=True)
        return queue

    def stage(self, tracker, result, warnings):
        # Each subprocess writes only its own job's files.
        finalize_diagnostics(tracker, result, warnings)
        data = prepare_standard_results(tracker, result)
        directory = self.path / tracker.worker_id
        directory.mkdir()
        packed = pack_results_files(tracker, result.record, exclude_files=tracker.archive_exclusions, upload=False)
        archive, = packed.iterdir()
        archive = archive.replace(directory / archive.name)
        packed.rmdir()

        # Keep an independent link even after the surface registry is closed.
        names = [archive.name]
        for output in result.files_for_entries.values():
            if result.record.status != RecordStatus.succeeded:
                break
            path = Path(output.realpath if isinstance(output, SQLModel) else output)
            (directory / path.name).hardlink_to(path)
            names.append(path.name)
        write_json(directory / "ready.json", dict(data=data, files=names))

    def submit(self, address, *, discard=False):
        # Missing ready markers represent interrupted jobs, which go back to pending.
        claims = json.loads((self.path / "claims.json").read_text())
        files = []
        with ExitStack() as stack:
            for item in claims:
                directory = self.path / str(UUID(item["worker_id"]))
                ready = directory / "ready.json"
                item["count"] = 0
                if discard:
                    item["discard"] = True
                    continue
                if not ready.exists():
                    continue
                payload = json.loads(ready.read_text())
                item.update(data=payload["data"], count=len(payload["files"]))
                for name in payload["files"]:
                    path = directory / Path(name).name
                    files.append(("files", (path.name, stack.enter_context(path.open("rb")))))

            # HTTPX streams the open files without assembling a batch-sized request body.
            # A failed request leaves the whole queue available for an idempotent retry.
            files.append(("manifest", ("batch.json", json.dumps(claims), "application/json")))
            response = httpx.post(f"{address}/job_batch/submit", files=files, timeout=300)
            response.raise_for_status()
            return response.json()["errors"]

    def flush(self, address, *, discard=False):
        # Keep every pending result until a complete server response has arrived.
        try:
            errors = retry_connect(self.submit, address, discard=discard)
        except Exception as exc:
            raise RuntimeError(f"Recovery script {self.path / 'recover.py'} (--resume-batch {self.path}): {exc}") from exc
        self.acknowledge(errors)

    def acknowledge(self, errors):
        # A retry may point at a user-selected path. Only remove acknowledged queue files.
        manifest = self.path / "claims.json"
        claims = json.loads(manifest.read_text())
        pending = [item for item in claims if item["worker_id"] in errors]
        if pending:
            write_json(manifest, pending)
        for item in claims:
            if item in pending:
                continue
            directory = self.path / str(UUID(item["worker_id"]))
            ready = directory / "ready.json"
            if directory.is_symlink() or not ready.exists():
                continue
            for name in json.loads(ready.read_text())["files"]:
                (directory / Path(name).name).unlink(missing_ok=True)
            ready.unlink()
            if not any(directory.iterdir()):
                directory.rmdir()
        if pending:
            raise RuntimeError(f"Retry with --resume-batch {self.path}: {errors}")
        manifest.unlink()
        (self.path / "recover.py").unlink(missing_ok=True)
        if not any(self.path.iterdir()):
            self.path.rmdir()

def recover(path, address):
    """Run from an interrupted queue with the qcpAPI environment active."""
    parser = argparse.ArgumentParser(description="Recover a stopped client’s upload queue")
    action = parser.add_subparsers(dest="action", required=True)
    retry = action.add_parser("retry", help="Submit completed jobs and release unfinished claims")
    retry.add_argument("--wait", action="store_true", help="Retry connection failures every 30 seconds")
    discard = action.add_parser("discard", help="Release claims and delete the queued copies without uploading")
    discard.add_argument("--offline", action="store_true", help="Only delete local copies, leaving claims to expire")
    args = parser.parse_args()
    queue = UploadQueue(path)

    # Discard never sends calculation results or changes another worker's claim.
    if args.action == "discard":
        if args.offline:
            print("Removing local upload files only. Server claims may remain active until expiry.")
            return queue.acknowledge({})
        return queue.flush(address, discard=True)

    # Wait only for transport failures. Invalid data or expired claims need inspection.
    while True:
        try:
            return queue.flush(address)
        except RuntimeError as error:
            if not args.wait or not isinstance(error.__cause__, httpx.TransportError):
                raise
            print("Server unavailable. Retrying in 30 seconds.", flush=True)
            sleep(30)
