"""Generate jobs from eligible inputs and store missing jobs and settings."""

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import select


def crossing_parents(session, model, code_tag, *, ids="all", method=None, basis=None):
    """Generate jobs from the eligible parents, inside the population transaction."""
    from orm_import.database_declaration import (
        DMP_ESP_Map, DMP_vs_RHO_ESP_Map, FCHK_File, IsoDens_Surface, Isosurface_Setup,
        KLD_calculation, ElectrostaticPartitioning, ISA_Weights, RHO_ESP_Map, Wave_Function, grid_setup,
    )

    def settings(model):
        rows = session.exec(select(model)).all()
        if not rows:
            rows = [model()]
            session.add(rows[0])
            session.flush()
        return rows

    # Partitionings and surfaces use completed wave functions with a stored checkpoint.
    if model in (ElectrostaticPartitioning, IsoDens_Surface):
        query = select(Wave_Function.id).join(FCHK_File).where(Wave_Function.status == 1)
        if ids != "all":
            query = query.where(Wave_Function.id.in_(ids))
        wfns = session.exec(query).all()
        if model is ElectrostaticPartitioning:
            if not method:
                raise ValueError("Provide a partitioning method")
            return [{"wave_function_id": wfn, "method": method, "settings": {"basis": basis} if basis is not None else {}, "code_tag": code_tag}
                    for wfn in wfns]
        return [{"wave_function_id": wfn, "setup_id": setup.setup_id, "code_tag": code_tag}
                for setup in settings(Isosurface_Setup) for wfn in wfns]

    # KLD needs a partitioning in the same family as the stockholder weights.
    if model is KLD_calculation:
        family = ISA_Weights.model_fields["family"].default
        partitions = session.exec(select(ElectrostaticPartitioning.id).where(ElectrostaticPartitioning.family == family)).all()
        return [{"partitioning_id": part, "grid_id": grid.grid_hash, "code_tag": code_tag}
                for grid in settings(grid_setup) for part in partitions]
    if model is RHO_ESP_Map:
        surfaces = session.exec(select(IsoDens_Surface).where(IsoDens_Surface.status == 1)).all()
        return [{"wave_function_id": surf.wave_function_id, "surface_id": surf.id,
                 "grid_id": grid.grid_hash, "code_tag": code_tag} for grid in settings(grid_setup) for surf in surfaces]

    # DMP maps pair parents on the same wave function. Differences pair maps on the same mesh.
    if model is DMP_ESP_Map:
        pairs = select(ElectrostaticPartitioning.id, IsoDens_Surface.id).join(
            IsoDens_Surface, IsoDens_Surface.wave_function_id == ElectrostaticPartitioning.wave_function_id
        ).where(ElectrostaticPartitioning.status == 1, IsoDens_Surface.status == 1)
        return [{"partitioning_id": part, "surface_id": surf, "code_tag": code_tag}
                for part, surf in session.exec(pairs)]
    if model is DMP_vs_RHO_ESP_Map:
        pairs = select(DMP_ESP_Map.id, RHO_ESP_Map.id, RHO_ESP_Map.surface_id).join(
            RHO_ESP_Map, RHO_ESP_Map.surface_id == DMP_ESP_Map.surface_id
        ).where(DMP_ESP_Map.status == 1, RHO_ESP_Map.status == 1)
        return [{"dmp_map_id": dmp, "rho_map_id": rho, "surface_id": surf, "code_tag": code_tag}
                for dmp, rho, surf in session.exec(pairs)]
    raise ValueError(f"Provide explicit records for {model.__name__}")


def job_already_present(session, model, row, key, force):
    # Prefer the requested version even when a different version was stored first.
    identity = {name: getattr(row, name) for name in key}
    match = session.exec(select(model).filter_by(**identity)).one_or_none()
    if match is not None or force:
        return match, False

    # A producer or setup tag alone does not require another calculation.
    inputs = {k: v for k, v in identity.items() if k not in {"code_tag", "setup_tag"}}
    prior = session.exec(select(model).filter_by(**inputs).order_by(model.id)).first()
    return prior, prior is not None


def populate_records(tracker, model, records, force=False, *, prepared_key=None, **defaults):
    # Acquire the SQLite write lock before checking for existing jobs.
    if not defaults and prepared_key is None and (not isinstance(records, list) or not records):
        raise HTTPException(422, "Provide a nonempty list of records")
    session = tracker.session
    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    created, existing = [], []
    omitted_versions = 0
    try:
        if defaults:
            records = crossing_parents(session, model, **defaults)
        id_field, = model.__table__.primary_key.columns.keys()
        key = prepared_key or (model.job_key() if hasattr(model, "job_key") else None)

        # Validate scientific inputs and reuse matching records within this batch.
        for values in records:
            if not isinstance(values, dict):
                raise ValueError("Each record must be an object")
            row = model(**values)
            if key:
                if prepared_key is None:
                    allowed = set(key)
                    if model.__name__ == "DMP_vs_RHO_ESP_Map":
                        allowed.add("surface_id")
                    if extras := values.keys() - allowed:
                        raise ValueError(f"Unexpected job inputs: {sorted(extras)}")
                    if any(getattr(row, name) is None and not model.__table__.c[name].nullable for name in key):
                        raise ValueError(f"Missing job input for {model.__name__}: {key}")

                # With --force, reuse only an exact job key match, including code_tag.
                match, variant = job_already_present(session, model, row, key, force)
                omitted_versions += variant
                if match is not None and "surface_id" in values and match.surface_id != row.surface_id:
                    raise ValueError("Comparison maps must use the requested surface")
            else:
                # Setup records carry their own content-derived IDs.
                match = session.get(model, getattr(row, id_field))

            if match is None:
                session.add(row)
                session.flush()
                created.append(getattr(row, id_field))
            else:
                existing.append(getattr(match, id_field))
        session.commit()
    except (ValueError, TypeError, IntegrityError) as error:
        session.rollback()
        raise HTTPException(422, str(error)) from error
    except Exception:
        session.rollback()
        raise

    # Publish the batch to the request tracker only after the transaction commits.
    tracker.id_tracker.succeeded.extend(created)
    tracker.id_tracker.omitted.extend(existing)
    tracker.counter.populated += len(created)
    tracker.counter.already_there += len(existing)

    # Report how many requested variants would be added with --force.
    message = f"Populated {len(created)} {model.__name__} entries. Reused {len(existing)} existing entries."
    if omitted_versions:
        message += f" Omitted {omitted_versions} with different tags. Use --force to create them."
    tracker.messanger.add_message(message)
    return tracker
