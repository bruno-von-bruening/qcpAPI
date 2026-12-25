"""On-disk queue for completed jobs awaiting acknowledgement."""

from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import mkdtemp
from uuid import UUID

import requests
from sqlmodel import SQLModel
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
    def create(cls, target, jobs):
        # Record all reservations so a restart can release work without a ready result.
        queue = cls(mkdtemp(prefix="job-uploads-", dir=target))
        claims = [dict(model=j.record_type, worker_id=j.worker_id, id=j.record.id,
                       timestamp=j.record.timestamp) for j in jobs]
        write_json(queue.path / "claims.json", claims)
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

    def submit(self, address):
        # Missing ready markers represent interrupted jobs, which go back to pending.
        claims = json.loads((self.path / "claims.json").read_text())
        files = []
        with ExitStack() as stack:
            for item in claims:
                directory = self.path / str(UUID(item["worker_id"]))
                ready = directory / "ready.json"
                item["count"] = 0
                if not ready.exists():
                    continue
                payload = json.loads(ready.read_text())
                item.update(data=payload["data"], count=len(payload["files"]))
                for name in payload["files"]:
                    path = directory / Path(name).name
                    files.append(("files", (path.name, stack.enter_context(path.open("rb")))))

            # A failed request leaves the whole queue available for an idempotent retry.
            files.append(("manifest", ("batch.json", json.dumps(claims), "application/json")))
            response = requests.post(f"{address}/job_batch/submit", files=files, timeout=300)
            response.raise_for_status()
            return response.json()["errors"]

    def flush(self, address):
        # Keep every pending result until a complete server response has arrived.
        try:
            errors = self.submit(address)
        except Exception as exc:
            raise RuntimeError(f"Retry with --resume-batch {self.path}: {exc}") from exc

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
        if not any(self.path.iterdir()):
            self.path.rmdir()
