from datetime import datetime
from http import HTTPStatus
import json

from fastapi import HTTPException
from pydantic import BaseModel, Field, FiniteFloat
from sqlalchemy import insert, select, true, update
from sqlalchemy.exc import IntegrityError

from orm_import.database_declaration import ElectrostaticPartitioning
from orm_import.qcAPI_database import RecordStatus


class KLDRunSummary(BaseModel):
    total_time: FiniteFloat
    num_threads: int | None
    memory: FiniteFloat | None
    messages: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    timings: dict[str, FiniteFloat]
    machine: str | None = None


class KLDResult(BaseModel):
    KLD: FiniteFloat
    KLD_local: list[FiniteFloat]
    KLD_local_aniso: list[FiniteFloat]
    run_summary: KLDRunSummary | None = None


def populate_missing_kld(session):
    """Enqueue missing partitioning/grid pairs in the server's SQLite database."""
    from orm_import.database_declaration import KLD_calculation, grid_setup

    # If there is no existing grid then jsut add the default grid.
    no_existing_grid = session.execute(select(grid_setup.grid_hash).limit(1)).first() is None
    if no_existing_grid:
        session.add(grid_setup())
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            if session.execute(select(grid_setup.grid_hash).limit(1)).first() is None:
                raise

    pairs = (select(ElectrostaticPartitioning.id, grid_setup.grid_hash)
             .select_from(ElectrostaticPartitioning).join(grid_setup, true()))
    existing = select(KLD_calculation.part_id, KLD_calculation.grid_hash)
    missing = pairs.except_(existing).subquery()
    statement = insert(KLD_calculation.__table__).from_select(
        ["part_id", "grid_hash"], select(missing.c.id, missing.c.grid_hash)
    )
    result = session.execute(statement)
    count = result.rowcount
    session.commit()
    message = f"Populated {count} pending KLD jobs."
    if no_existing_grid:
        message = f"INFO: No grid setup found; using the default grid setup.\n{message}"
    return {"counts": {"populated": count}, "message": message}


def populate_kld(session, data):
    from orm_import.database_declaration import KLD_calculation, grid_setup

    part_id = data.get("part_id")
    if not isinstance(part_id, str) or not part_id:
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, "Expected a partitioning ID")
    try:
        grid = grid_setup.model_validate(data.get("grid", {}))
    except ValueError as ex:
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, str(ex)) from ex
    if session.get(ElectrostaticPartitioning, part_id) is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, "Partitioning record does not exist")

    key = (part_id, grid.grid_hash)
    # A concurrent chain can insert the shared grid or the same calculation.
    for attempt in range(2):
        record = session.get(KLD_calculation, key)
        if record is not None:
            return record.model_dump()
        try:
            if session.get(grid_setup, grid.grid_hash) is None:
                session.add(grid_setup(**grid.model_dump()))
                session.flush()
            record = KLD_calculation(part_id=part_id, grid_hash=grid.grid_hash,
                                     status=RecordStatus.pending)
            session.add(record)
            session.commit()
            session.refresh(record)
            return record.model_dump()
        except IntegrityError:
            session.rollback()
            if attempt:
                raise


def fill_kld(session, part_id, grid_hash, result: KLDResult):
    from orm_import.database_declaration import KLD_calculation

    if len(result.KLD_local) != len(result.KLD_local_aniso):
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, "KLD arrays have different lengths")

    updated = session.execute(
        update(KLD_calculation).where(
            KLD_calculation.part_id == part_id,
            KLD_calculation.grid_hash == grid_hash,
            KLD_calculation.status != RecordStatus.succeeded,
        ).values(**result.model_dump(exclude={"run_summary"}), status=RecordStatus.succeeded,
                 timestamp=datetime.now().timestamp())
    )
    record = session.get(KLD_calculation, (part_id, grid_hash))
    if record is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, "Populate the KLD calculation before filling it")
    if updated.rowcount and result.run_summary is not None:
        from orm_import.database_declaration import KLD_calculation_Run_Summary

        summary = result.run_summary.model_dump(exclude={"timings"})
        session.merge(KLD_calculation_Run_Summary(
            part_id=part_id, grid_hash=grid_hash,
            timing_list=json.dumps(result.run_summary.timings), **summary,
        ))
    session.commit()
    session.refresh(record)
    return record.model_dump()
