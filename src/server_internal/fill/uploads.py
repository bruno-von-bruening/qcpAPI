"""Stage worker outputs before opening the SQLite write transaction."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from fastapi.concurrency import contextmanager_in_threadpool, run_in_threadpool

from server_internal.timing import staging_finished
from server_internal.writers import writer_slot
from util.sql_util import get_primary_key_name


async def write_upload(request, session, storage, files, publish, *args):
    # Finish a failed transaction before allowing another writer into SQLite.
    def write(staged):
        try:
            return publish(session, staged, *args)
        except BaseException:
            session.rollback()
            raise

    # Keep disk copies and cleanup outside the queue and off the event loop.
    async with contextmanager_in_threadpool(stage_uploads(storage, files)) as staged:
        async with writer_slot(request):
            return await run_in_threadpool(write, staged)


@dataclass
class StagedUpload:
    root: Path
    path: Path
    extension: str
    published: Path | None = None

    def publish(self, model, key):
        # A previous archive may still be referenced by a side result or download.
        folder = Path("files") / model.__name__
        target = self.root / folder
        target.mkdir(parents=True, exist_ok=True)
        name = f"{model.__name__}_id-{key}"
        if Path(name).name != name:
            raise ValueError("Invalid file key")

        # The caller holds the writer lock. Publish a complete file by renaming it.
        destination = target / f"{name}.{self.extension}"
        if destination.exists():
            destination = target / f"{name}-{uuid4().hex}.{self.extension}"
        self.path.replace(destination)
        self.published = destination

        record = model(path_to_container=str(self.root), path_in_container=str(folder),
                       file_name=destination.name)
        setattr(record, get_primary_key_name(model), key)
        return record


@contextmanager
def stage_uploads(storage, files):
    # Releasing an interrupted claim has no files and needs no staging space.
    if not files:
        yield []
        return

    root = Path(storage.storage_root_directory)
    # Stage on the storage filesystem so publication does not copy the file again.
    folder = root / "files"
    folder.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=folder, prefix=".upload-") as directory:
        staged = []
        started = monotonic()
        try:
            for index, file in enumerate(files):
                extension = Path(file.filename).name.partition(".")[2]
                if not extension:
                    raise ValueError("Expected a file extension")
                path = Path(directory) / str(index)
                with path.open("xb") as target:
                    copyfileobj(file.file, target, length=1024 * 1024)
                staged.append(StagedUpload(root, path, extension))
        finally:
            staging_finished(monotonic() - started)

        # An expired claim or a failed database commit must leave prior files intact.
        try:
            yield staged
        except BaseException:
            for upload in staged:
                if upload.published is not None:
                    upload.published.unlink(missing_ok=True)
            raise
