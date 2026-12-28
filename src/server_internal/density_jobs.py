"""Select one ready density consumer per wave function and quadrature."""

from sqlalchemy import case, func, literal, tuple_, union_all
from sqlmodel import select

from orm_import.database_declaration import (
    Distributed_Multipoles, DNS_ESP_SRF, ElectrostaticPartitioning, FCHK_File, ISD_SRF, ISD_SRF_File, KLD, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus
from server_internal.get.get_ext import ready_jobs
from util.producers import HORTON_METHODS


STAGES = (ElectrostaticPartitioning, Distributed_Multipoles, KLD, DNS_ESP_SRF)


def candidates(stage, model):
    # KLD takes its wave function from the fit. DMP may use a different checkpoint.
    fit = ElectrostaticPartitioning
    wave = fit.wave_function_id if model is KLD else model.wave_function_id
    grid = model.grid_id
    if model is fit:
        grid = func.coalesce(grid, grid_setup.from_horton_grid().grid_hash)

    # Exclude native moments and CamCASP jobs. They do not sample the Horton grid.
    query = select(literal(stage).label("stage"), model.id, model.status, model.timestamp,
                   wave.label("wave"), grid.label("grid")).select_from(model)
    if model is fit:
        query = query.where(fit.method.in_(HORTON_METHODS))
    elif model is Distributed_Multipoles:
        query = query.where(model.side_result_from == "none", grid.is_not(None))
    elif model is DNS_ESP_SRF:
        # Only grid ESPs with a completed mesh and known kernel can use shared samples.
        query = query.join(ISD_SRF, ISD_SRF.id == model.surface_id).join(
            ISD_SRF_File, ISD_SRF_File.id == model.surface_id
        ).join(FCHK_File, FCHK_File.id == wave).where(
            ISD_SRF.status == RecordStatus.succeeded, model.eval_type == "grid",
            grid.is_not(None), model.settings.is_not(None))
    return ready_jobs(query, model).where(model.status.in_(
        (RecordStatus.pending, RecordStatus.worker_lost, RecordStatus.running)))


def next_density_jobs(session, limit, keys=None, wave_ids=None, *, include_esp=True):
    """Call inside the same write transaction that creates the claims."""
    jobs = union_all(*(candidates(i, model) for i, model in enumerate(STAGES))).subquery()
    row = jobs.c

    # A running calculation occupies its key. Otherwise prefer pending work, then retries.
    priority = case((row.status == RecordStatus.running, 0), (row.status == RecordStatus.pending, 1), else_=2)
    position = func.row_number().over(partition_by=(row.wave, row.grid),
                                      order_by=(priority, row.stage, row.timestamp, row.id))
    ranked = select(jobs, position.label("position"))
    if keys is not None:
        ranked = ranked.where(tuple_(row.wave, row.grid).in_(keys))
    if wave_ids is not None:
        ranked = ranked.where(row.wave.in_(wave_ids))

    # Fetch full ORM records only for the winning jobs in this batch.
    selected = ranked.subquery().c
    query = select(selected.stage, selected.id).where(
        selected.position == 1, selected.status != RecordStatus.running
    ).order_by(selected.status.desc(), selected.timestamp, selected.stage, selected.id).limit(limit)
    # Running ESPs still reserve their pair when a legacy client requests work.
    if not include_esp:
        query = query.where(selected.stage != STAGES.index(DNS_ESP_SRF))
    return [session.get(STAGES[stage], key) for stage, key in session.exec(query).all()]
