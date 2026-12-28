"""Bulk population of automatically generated ESP jobs and distributed moments."""
from collections import Counter

from sqlalchemy.orm import joinedload
from sqlmodel import func, select

from orm_import.database_declaration import DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF
from orm_import.qcAPI_database import RecordStatus
from server_internal.dependencies import track_insertions
from util.esp_series import selections, trial_for


def tag_change(field, existing, requested):
    return f"different {field}: {existing} -> {requested}"


def insert_jobs(session, model, fields, additions, omitted):
    # SQLAlchemy batches the inserts. Restore request order by key because
    # SQLite does not guarantee RETURNING order. Cascade once at commit.
    created = {}
    if additions:
        table = model.__table__
        statement = table.insert().returning(table.c.id, *(table.c[name] for name in fields))
        for key, *identity in session.connection().execute(statement, list(additions.values())):
            created[tuple(identity)] = key
        track_insertions(session, table, created.values())
    return [created[key] for key in additions], [created.get(key, key) for key in omitted]


SERIES_MODELS = (DMP_ESP_SRF, MOL_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF)


def repair_rank_series(model, row, tag, count=None):
    # A reset or manual deletion can leave a completed series without all of its statistics.
    if model not in SERIES_MODELS:
        return
    if row.status != RecordStatus.succeeded or row.code_tag != tag:
        return
    trial = trial_for(row)
    if not trial.series:
        return
    if count is None:
        count = len(row.statistics)
    if count != len(selections(trial)):
        row.status = RecordStatus.pending


def existing_series(session, model, ids, tag, force):
    # Count statistics in the covering index without loading every rank's results.
    stats = model.statistics.property.mapper.class_
    count = select(func.count()).where(stats.evaluation_id == model.id).scalar_subquery()
    query = select(model, count).order_by(model.id)
    if ids != "all":
        query = query.where(model.surface_id.in_(ids))
    if force:
        query = query.where(model.code_tag == tag)

    # Repair checks need the trial's rank mask even for comparison rows.
    if model is DMP_vs_DNS_ESP_SRF:
        query = query.options(joinedload(model.dmp_map))
    elif model is MOL_vs_DNS_ESP_SRF:
        query = query.options(joinedload(model.mol_map))
    else:
        query = query.where(model.series.is_(True))
    return session.exec(query)


def populate_series(session, model, inputs, force, *, ids, code_tag):
    # Automatic population requests one producer. Prefer an exact tag, otherwise
    # retain the oldest compatible result just as in an explicit request.
    fields = [name for name in model.job_key() if name != "code_tag"]
    matches = {}
    for row, count in existing_series(session, model, ids, code_tag, force):
        key = tuple(getattr(row, name) for name in fields)
        if key not in matches or row.code_tag == code_tag:
            matches[key] = row, count

    additions, omitted, variants = {}, [], Counter()
    for values in inputs:
        row = model(**values)
        key = tuple(getattr(row, name) for name in fields)
        if key not in matches:
            if key in additions:
                omitted.append(key)
            else:
                additions[key] = row.model_dump(exclude={"id"})
            continue
        match, count = matches[key]
        if match.surface_id != row.surface_id:
            raise ValueError("Comparison maps must use the requested surface")
        omitted.append(match.id)
        if match.code_tag != code_tag:
            variants[tag_change("code_tag", match.code_tag, code_tag)] += 1
        repair_rank_series(model, match, code_tag, count)

    created, reused = insert_jobs(session, model, fields, additions, omitted)
    return created, reused, variants
