"""Claim queued calculations together and commit each uploaded result independently."""

import json
import logging
import os
import sqlite3
import time
import tarfile
from pathlib import Path
from fastapi.responses import StreamingResponse
from uuid import UUID

from fastapi import HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from orm_import.database_declaration import (
    Code, FCHK_File, MOM_File, ISD_SRF_File, DNS_ESP_SRF_File, DMP_ESP_SRF_File, MOL_ESP_SRF_File,
    Wave_Function, Molecular_Polarizability, ElectrostaticPartitioning, Distributed_Multipoles, KLD,
    ISD_SRF, DNS_ESP_SRF, DMP_ESP_SRF, MOL_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF,
)
from orm_import.qcAPI_database import RecordStatus, Worker
from orm_import.utils import get_object_for_tag
from server_internal.fill.fill import wrapper_gen_fill
from server_internal.fill.uploads import write_upload
from server_internal.get.get_ext import create_worker, make_production_data, queued_jobs, return_data
from server_internal.timing import upload_contention
from server_internal.writers import write_access
from util.trackers import track_http_request
from util.sql_util import normalize_filter
from util.sqlite_connections import BUSY_TIMEOUT_SECONDS


SURFACES = (
    ISD_SRF, DNS_ESP_SRF, DMP_ESP_SRF, MOL_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF,
)
STAGES = {model.__name__: model for model in (
    *SURFACES, Wave_Function, Molecular_Polarizability, ElectrostaticPartitioning, Distributed_Multipoles, KLD,
)}

# Keep a continuously blocked upload near 30 seconds, including the first attempt.
UPLOAD_LOCK_RETRIES = max(0, 30 // BUSY_TIMEOUT_SECONDS - 1)
log = logging.getLogger(__name__)


def begin_upload(session, retries_left, item, remaining):
    """Wait for the writer before publishing files or modifying any records."""
    started = time.monotonic()
    for attempt in range(retries_left + 1):
        try:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError as error:
            # Only a busy BEGIN is safe to retry. Never replay a fill or a commit.
            if getattr(error.orig, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                raise
            session.rollback()
            if attempt == retries_left:
                upload_contention(retries=attempt, deferred=remaining)
                log.warning("SQLite writer still busy for %.80r row %.120r after %.2fs and %d retries. "
                            "Leaving %d batch entries queued.", item["model"], item["id"],
                            time.monotonic() - started, attempt, remaining)
                return None
            if attempt == 0:
                log.warning("SQLite writer busy for %.80r row %.120r after %.2fs. Retrying with %d attempts left.",
                            item["model"], item["id"], time.monotonic() - started, retries_left)
            continue

        # A recovered lock does not imply the result has passed validation yet.
        if attempt:
            upload_contention(retries=attempt)
            log.warning("SQLite writer acquired for %.80r row %.120r after %.2fs and %d retries.",
                        item["model"], item["id"], time.monotonic() - started, attempt)
        return retries_left - attempt


def claim_jobs(session, model, ids, surfaces, code_tag, method, limit, host, filters=None):
    # Lock before selection so two clients cannot claim the same pending row.
    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    query = select(model)
    # Repeated values are alternatives within one column. Different columns must all match.
    if filters is not None and not isinstance(filters, dict):
        raise HTTPException(422, "Expected a mapping of filter fields to values")
    for name, values in (filters or {}).items():
        if (name not in model.__table__.columns or not isinstance(values, list) or not values
                or not all(isinstance(value, str) and value for value in values)):
            raise HTTPException(422, f"Invalid {model.__name__} filter {name}")
        column = model.__table__.columns[name]
        query = query.where(column.in_(normalize_filter(model, name, values)))
    if ids is not None:
        query = query.where(model.id.in_(ids))
    if surfaces is not None:
        surface = model.id if model is ISD_SRF else model.surface_id
        query = query.where(surface.in_(surfaces)).order_by(surface)
    if code_tag:
        query = query.where(model.code_tag == code_tag)
    if method:
        query = query.where(model.method == normalize_filter(model, "method", method))

    # One transaction reserves the block. Each row has its own worker ID.
    return reserve_jobs(session, queued_jobs(session, query, model, limit), host)


def reserve_jobs(session, rows, host):
    # Keep the same ownership, metadata and recovery rules for mixed batches.
    jobs = []
    for row in rows:
        model = type(row)
        name = model.__name__
        worker = create_worker(session, host, row)
        data = return_data(worker_id=str(worker), record=row, record_type=name)
        make_production_data(data)
        # Supply related objects with the claim, including sources used by potential maps.
        if row.code_tag:
            data.sub_entries["Code"] = session.get(Code, row.code_tag)
        if isinstance(row, (ISD_SRF, DNS_ESP_SRF)):
            checkpoint = session.get(FCHK_File, row.wave_function_id)
            if checkpoint:
                data.sub_entries["FCHK_File"] = checkpoint
        jobs.append(data.model_dump())
    session.commit()
    return jobs


def submit_staged(session, staged, version, item, retries_left, remaining):
    # Each item gets one turn, sharing the external lock retry budget across the batch.
    retries_left = begin_upload(session, retries_left, item, remaining)
    if retries_left is not None:
        submit_one(session, version, item, staged)
    return retries_left


def submit_one(session, version, item, files):
    # Validate ownership under the caller's write lock before touching any stored outputs.
    name, key = item["model"], item["id"]
    model = STAGES[name]
    row = session.get(model, key)
    worker = session.get(Worker, UUID(item["worker_id"]))
    data = item.get("data")
    if item.get("discard") and data is None and worker is None:
        # The result may already be committed or the claim reassigned. Leave it untouched.
        session.rollback()
        return
    if row is None:
        raise ValueError(f"Unknown {name} row {key}")
    if worker is None and (row.status == (data["main_record"]["status"] if data else RecordStatus.pending)):
        # A previous request may have committed before its response reached the client.
        session.rollback()
        return
    if (worker is None or not worker.hostname.endswith(f"/{name}/{key}")
            or row.status != RecordStatus.running or row.timestamp != item["timestamp"]):
        raise ValueError(f"Expired claim for {name} row {key}")

    # Return unstarted jobs after interruption. Never release a different worker's claim.
    if data is None:
        row.status = RecordStatus.pending
        session.delete(worker)
        session.commit()
        return

    # Verify the job identity and restrict each producer to its own output types.
    entry, children = data["main_record"], data["sub_entries"]
    success = entry["status"] == RecordStatus.succeeded
    summary = name + "_Run_Summary"
    if (entry["id"] != key or entry["status"] not in (RecordStatus.failed, RecordStatus.succeeded)
            or children[summary]["id"] != key):
        raise ValueError(f"Invalid result for {name} row {key}")
    stored = row.model_dump(mode="json")
    identity = {Wave_Function: ("method", "basis", "conformation_id", "protocol_hash", "code_tag"),
                Molecular_Polarizability: ("wfn_id", "approach", "specs_hash", "code_tag")}
    fields = identity[model] if model in identity else model.job_key()
    for field in fields:
        if entry[field] != stored[field]:
            raise ValueError(f"Changed job field {field}")

    # The checkpoint from a response calculation belongs to the wave function.
    output_id = key
    allowed = {summary}
    output = None
    if model in SURFACES and success:
        output = name + "_File"
        # A mesh and its reference potential are required. Trial and difference arrays are optional.
        if model not in (ISD_SRF, DNS_ESP_SRF) and data.get("stats_only") is True:
            if name + "_Stats" not in children:
                raise ValueError("Missing surface statistics")
            output = None
        if model is not ISD_SRF:
            allowed.add(name + "_Stats")
            if model is DNS_ESP_SRF and children[name + "_Stats"]["id"] != key:
                raise ValueError("Invalid surface statistics")
    elif model is ElectrostaticPartitioning:
        allowed.update(("Distributed_Multipoles", "ISA_Weights"))
        if success:
            output = "MOM_File"
    elif model in (Wave_Function, Molecular_Polarizability):
        allowed.add("Molecular_Multipoles")
        if model is Molecular_Polarizability:
            allowed.update(("Wave_Function", "Molecular_Polarizability"))
            output_id = row.wfn_id
        if success:
            allowed.add("WFN_DATA")
            if len(files) == 2:
                output = "FCHK_File"
    if set(children) - allowed or len(files) != 1 + int(output is not None):
        raise ValueError(f"Unexpected outputs for {name} row {key}")

    # Files and the standard result handler share the same transaction.
    session.merge(files[0].publish(get_object_for_tag(name + "_Run_Files"), key))
    if output:
        session.merge(files[1].publish(get_object_for_tag(output), output_id))
    wrapper_gen_fill(entry, session, item["worker_id"], name, track_http_request(), version, sub_entries=children,
                     stats_only=data.get("stats_only") is True)


def stream_inputs(paths):
    # Stream regular files in request order. No client path is used on the server.
    for index, path in enumerate(paths):
        with path.open("rb") as source:
            info = tarfile.TarInfo(str(index) + "".join(path.suffixes))
            info.size = os.fstat(source.fileno()).st_size
            yield info.tobuf()
            while chunk := source.read(1024 * 1024):
                yield chunk
            # Tar members end on block boundaries. Two empty blocks end the stream.
            yield bytes(-info.size % tarfile.BLOCKSIZE)
    yield bytes(2 * tarfile.BLOCKSIZE)


def add_job_batches(app, SessionDep, storage):
    @app.post("/job_batch/inputs")
    def inputs(session: SessionDep, keys: list[tuple[str, str | int]]):
        # A comparison consumes at most three files per job.
        models = {cls.__name__: cls for cls in (FCHK_File, MOM_File, ISD_SRF_File, DNS_ESP_SRF_File,
                                               DMP_ESP_SRF_File, MOL_ESP_SRF_File)}
        if not 1 <= len(keys) <= 300 or any(name not in models for name, _ in keys):
            raise HTTPException(422, "Invalid input selection")
        paths = []
        for name, key in keys:
            row = session.get(models[name], key)
            if row is None:
                raise HTTPException(404, f"Missing {name} row {key}")
            paths.append(Path(row.get_realpath(check=True)))
        # Release the database connection before the network transfer.
        session.close()
        return StreamingResponse(stream_inputs(paths), media_type="application/x-tar")

    @app.get("/job_batch/surfaces")
    def surfaces(session: SessionDep, after: int = 0, limit: int = Query(10, ge=1, le=100),
                 ids: list[int] | None = Query(None), pending: bool = False):
        # Keyset pagination stays bounded even when every surface is already complete.
        status = RecordStatus.pending if pending else RecordStatus.succeeded
        query = select(ISD_SRF.id).where(ISD_SRF.status == status, ISD_SRF.id > after)
        if ids:
            query = query.where(ISD_SRF.id.in_(ids))
        return session.exec(query.order_by(ISD_SRF.id).limit(limit)).all()

    @app.post("/job_batch/density_eval", dependencies=[write_access])
    def density_eval(session: SessionDep, request: Request, limit: int = Query(1, ge=1, le=100),
                     keys: list[tuple[str, str]] | None = None, wave_ids: list[str] | None = None,
                     include_esp: bool = False):
        from .density_jobs import next_density_jobs

        # No competing client may claim a sibling while the selection is being reserved.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        # Older clients cannot dispatch ESP work. New clients advertise support on each claim.
        rows = next_density_jobs(session, limit, keys, wave_ids, include_esp=include_esp)
        return reserve_jobs(session, rows, request.client.host)

    @app.post("/job_batch/claim/{name}", dependencies=[write_access])
    def claim(name: str, selection: dict, session: SessionDep, request: Request,
              code_tag: str | None = None, method: str | None = None, limit: int = Query(10, ge=1, le=100)):
        model = STAGES.get(name)
        ids, surfaces = selection.get("ids"), selection.get("surfaces")
        if (model is None or set(selection) - {"ids", "surfaces", "filters"}
                or (surfaces is not None and model not in SURFACES)
                or (method and model is not ElectrostaticPartitioning)
                or any(group is not None and (not isinstance(group, list) or not 1 <= len(group) <= 100)
                       for group in (ids, surfaces))):
            raise HTTPException(422, "Invalid batch selection")
        return claim_jobs(session, model, ids, surfaces, code_tag, method, limit, request.client.host,
                          selection.get("filters"))

    @app.post("/job_batch/heartbeat", dependencies=[write_access])
    def heartbeat(session: SessionDep, ids: list[UUID]):
        # A queued job is still owned while its siblings occupy the subprocesses.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        workers = session.exec(select(Worker).where(Worker.id.in_(ids))).all()
        for worker in workers:
            worker.timestamp = time.time()
        session.commit()
        return len(workers)

    @app.post("/job_batch/submit")
    async def submit(session: SessionDep, request: Request, manifest: UploadFile, files: list[UploadFile] = None):
        # Parse one multipart request, then acknowledge each job independently.
        items = await run_in_threadpool(json.load, manifest.file)
        files = files or []
        if not 1 <= len(items) <= 100 or sum(item["count"] for item in items) != len(files):
            raise HTTPException(422, "Invalid batch size")

        # Each manifest entry consumes its files even if its database write fails.
        errors = {}
        retries_left = UPLOAD_LOCK_RETRIES
        for index, item in enumerate(items):
            count = item["count"]
            if count not in (0, 1, 2):
                raise HTTPException(422, "Invalid file count")
            try:
                # Files stay private until the claim is rechecked under the writer lock.
                retries_left = await write_upload(request, session, storage, files[:count], submit_staged,
                                                  request.app.state.version_key, item, retries_left, len(items) - index)
                if retries_left is None:
                    # Do not spend another timeout on every remaining row during a long write.
                    for pending in items[index:]:
                        errors[pending["worker_id"]] = (
                            f"SQLite writer still busy. Retry the saved upload for "
                            f"{pending['model']} row {pending['id']}."
                        )
                    break
            except Exception as exc:
                errors[item["worker_id"]] = str(exc)
            files = files[count:]
        return {"errors": errors}
