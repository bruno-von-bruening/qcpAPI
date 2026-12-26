"""Generate jobs from eligible inputs and store missing jobs and settings."""

from util.producers import CAMCASP_METHODS, HORTON_METHODS, PartitionMethod, partition_method
import json

import numpy as np
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import select, func

from orm_import.database_declaration import (
    Distributed_Multipoles, Distributed_Polarisabilities, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF,
    DNS_ESP_SRF, ElectrostaticPartitioning, FCHK_File, grid_setup, ISA_Weights, ISD_SRF,
    KLD, MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF, Molecular_Multipoles, Wave_Function,
)
from util.camcasp import camcasp_settings, check_dma_grid, default_camcasp_grid


def eligible_grids(session, camcasp=False, method=None):
    # Seed each worker's default independently, including mixed databases.
    condition = grid_setup.radial_transform == "euler_maclaurin"
    grids = session.exec(select(grid_setup).where(condition if camcasp else ~condition)).all()
    if not grids:
        grids = [default_camcasp_grid(method) if camcasp else grid_setup()]
        session.add(grids[0])
        session.flush()
    return grids


def camcasp_inputs(session, values, method):
    # Resolve smoothing before hashing, so omitted and explicit defaults coincide.
    values = values.copy()
    settings = camcasp_settings(method, values.get("settings", {}), values.pop("basis", None))
    if method == PartitionMethod.GDMA:
        if "grid_id" in values:
            check_dma_grid(settings, values["grid_id"])
        if settings["switch"] == 0:
            return dict(values, method=method, settings=settings, grid_id=None)

    # Only numerical calculations create or resolve a grid.
    if values.get("grid_id") is None:
        grid = default_camcasp_grid(method, becke_order=settings.get("becke_smoothing", 3))
        if session.get(grid_setup, grid.grid_hash) is None:
            session.add(grid)
            session.flush()
    else:
        grid = session.get(grid_setup, values["grid_id"])
        if grid is None or grid.radial_transform != "euler_maclaurin":
            raise ValueError("Select a CamCASP grid")
    if method == PartitionMethod.GDMA:
        if "becke_smoothing" in values.get("settings", {}) and settings["becke_smoothing"] != grid.becke_order:
            raise ValueError("Conflicting DMA and grid smoothing")
        settings["becke_smoothing"] = grid.becke_order
    return dict(values, method=method, settings=settings, grid_id=grid.grid_hash)



def dmp_inputs(session, values):
    # Inherit the density unless the caller selects another level on the same conformation.
    if "side_result_from" in values:
        raise ValueError("Only a partitioning can supply a native side result")
    part = session.get(ElectrostaticPartitioning, values["partitioning_id"])
    if part is None or part.status != 1 or part.isa_weights is None:
        raise ValueError("DMP requires a completed partitioning with ISA weights")
    wfn = session.get(Wave_Function, values.get("wave_function_id", part.wave_function_id))
    if (wfn is None or wfn.status != 1 or wfn.wave_function_file is None
            or wfn.conformation_id != part.wave_function.conformation_id):
        raise ValueError("DMP requires a completed checkpoint on the same conformation")

    # The numerical integration grid is independent from the original fitting grid.
    grid = session.get(grid_setup, values["grid_id"])
    if grid is None or grid.radial_transform == "euler_maclaurin":
        raise ValueError("Select a qcp_dens grid for DMP")
    rank = values.get("max_rank", 5)
    if type(rank) is not int or rank not in range(6):
        raise ValueError("DMP max_rank must be an integer from 0 to 5")
    return dict(values, wave_function_id=wfn.id, max_rank=rank)


def selected_rank_mask(values, available, model):
    # Normalize each supplied selector to the integer used by the map's unique key.
    masks = []
    if "rank_mask" in values:
        mask = values.pop("rank_mask")
        masks.append(available if mask == "max" else mask)
    if "ranks" in values:
        ranks = values.pop("ranks")
        if isinstance(ranks, str) and ranks in {f"max{r}" for r in range(6)}:
            ranks = range(int(ranks[-1]) + 1)
        masks.append(model.mask_for_ranks(ranks))

    # Reject missing ranks or conflicting spellings before storing any jobs.
    if any(type(mask) is not int or mask < 1 for mask in masks):
        raise ValueError("rank_mask must select at least one rank using a positive integer or max")
    if any(mask & ~available for mask in masks):
        raise ValueError(f"Requested ranks exceed the source's available rank mask {available}")
    if len(set(masks)) > 1:
        raise ValueError("Conflicting rank selectors")
    return masks[0] if masks else available


def surface_job_inputs(session, model, values):
    # Resolve the mesh and validate that a trial and its surface share a wave function.
    if model is Distributed_Multipoles:
        return dmp_inputs(session, values)
    if model is ElectrostaticPartitioning:
        method = partition_method(values.get("method", ""))
        if method in CAMCASP_METHODS:
            return camcasp_inputs(session, values, method)

    # Reject incompatible scalar selectors as well as filtering automatic crossings.
    if values.get("grid_id") and model in (ElectrostaticPartitioning, KLD, DNS_ESP_SRF):
        grid = session.get(grid_setup, values["grid_id"])
        if grid is not None and grid.radial_transform == "euler_maclaurin":
            raise ValueError("This worker cannot use a CamCASP grid")

    # Record Horton's requested lmax in the job identity before checking for duplicates.
    if model is ElectrostaticPartitioning and method in HORTON_METHODS:
        settings = values.get("settings", {})
        if isinstance(settings, str):
            settings = json.loads(settings)
        if not isinstance(settings, dict):
            raise ValueError("Horton settings must be an object")
        lmax = settings.get("lmax", 5)
        if type(lmax) is not int or lmax not in (4, 5):
            raise ValueError("Horton lmax must be 4 or 5")
        return {**values, "settings": {**settings, "lmax": lmax}}
    if model not in (DNS_ESP_SRF, DMP_ESP_SRF, MOL_ESP_SRF):
        return values
    surface = session.get(ISD_SRF, values["surface_id"])
    if surface is None:
        raise ValueError("Unknown surface_id")
    if model is DNS_ESP_SRF:
        if values.get("wave_function_id", surface.wave_function_id) != surface.wave_function_id:
            raise ValueError("Density and surface must use the same wave function")
        if values.get("eval_type", "grid") != "grid":
            raise ValueError("The density ESP worker supports grid evaluation")
        return {**values, "wave_function_id": surface.wave_function_id}

    # Select exactly one scientific source for a molecular expansion.
    if model is DMP_ESP_SRF:
        values = values.copy()
        key = values.get("distributed_multipoles_id")
        moments = session.get(Distributed_Multipoles, key) if key is not None else session.exec(
            select(Distributed_Multipoles).where(
                Distributed_Multipoles.partitioning_id == values["partitioning_id"],
                Distributed_Multipoles.side_result_from != "none",
            )
        ).one_or_none()
        if key is not None:
            if moments is None or values.setdefault("partitioning_id", moments.partitioning_id) != moments.partitioning_id:
                raise ValueError("Invalid distributed multipole source")
            if moments.side_result_from != "none":
                values.pop("distributed_multipoles_id")
        source = session.get(ElectrostaticPartitioning, values["partitioning_id"])
        if moments is not None:
            source = moments
    elif values.get("molecular_multipoles_id") is not None:
        if values.get("distributed_multipoles_id") is not None:
            raise ValueError("Choose one source of molecular moments")
        source = session.get(Molecular_Multipoles, values["molecular_multipoles_id"])
    elif values.get("distributed_multipoles_id") is not None:
        moments = session.get(Distributed_Multipoles, values["distributed_multipoles_id"])
        source = moments
    else:
        raise ValueError("Supply molecular_multipoles_id or distributed_multipoles_id")
    if isinstance(source, Distributed_Multipoles) and source.status != 1:
        raise ValueError("The distributed multipoles are incomplete")
    source_wfn = source.wfn_id if isinstance(source, Molecular_Multipoles) else getattr(source, "wave_function_id", None)
    if source_wfn != surface.wave_function_id:
        raise ValueError("Moments and surface must use the same wave function")

    # Resolve the default mask from the actual stored source, including older rank-four jobs.
    if isinstance(source, Molecular_Multipoles):
        ranks = source.validated().ranks
        first_missing = next((rank for rank in range(1, 6) if rank not in ranks), 6)
        available = (1 << first_missing) - 1
    elif moments is not None:
        available = DMP_ESP_SRF.mask_for_ranks([rank for rank in moments.ranks if rank <= 5])
    else:
        # A default series requires recorded moments. Explicit jobs can be scheduled in advance.
        if not (values.keys() & {"rank_mask", "ranks"}) or values.get("rank_mask") == "max":
            raise ValueError("Store distributed multipoles before requesting all rank truncations")

        recipe = json.loads(source.settings)
        highest = recipe.get("max_rank", recipe.get("lmax", 5 if source.method == PartitionMethod.GDMA else 4))
        available = (1 << (highest + 1)) - 1
    values = values.copy()
    values["rank_mask"] = selected_rank_mask(values, available, model)
    if model is DMP_ESP_SRF:
        return values

    # Resolve the default to bohr coordinates so an equivalent explicit centre reuses the job.
    axes = ("center_x", "center_y", "center_z")
    if any(axis in values for axis in axes):
        if "expansion_center" in values or not all(axis in values for axis in axes):
            raise ValueError("Provide one complete expansion centre in bohr")
        values["expansion_center"] = [values.pop(axis) for axis in axes]
    if "expansion_center" not in values:
        conf = surface.wave_function.conformation
        coords = conf.coordinates_from_string(conf.coordinates)
        values["expansion_center"] = np.average(coords, weights=conf.elements_from_string(conf.elements), axis=0).tolist()
    return values


def crossing_parents(session, model, code_tag, *, ids="all", method=None, basis=None, density_map_id=None,
                     cross_grids=True):
    """Generate jobs from the eligible parents, inside the population transaction."""

    # Partitionings and surfaces use completed wave functions with a stored checkpoint.
    if model in (ElectrostaticPartitioning, ISD_SRF):
        query = select(Wave_Function.id).join(FCHK_File).where(Wave_Function.status == 1)
        if ids != "all":
            query = query.where(Wave_Function.id.in_(ids))
        # Only BS-ISA needs an automatic atomic auxiliary basis.
        if model is ElectrostaticPartitioning and method and partition_method(method) == PartitionMethod.BSISA:
            query = query.where(Wave_Function.basis.in_((
                "cc-pvdz", "aug-cc-pvdz", "cc-pvtz", "aug-cc-pvtz", "d-aug-cc-pvtz", "aug-cc-pvqz",
            )))
        wfns = session.exec(query).all()
        if model is ElectrostaticPartitioning:
            if not method:
                raise ValueError("Provide a partitioning method")
            method = partition_method(method)
            if method in CAMCASP_METHODS and cross_grids:
                return [dict(wave_function_id=wfn, method=method, basis=basis,
                             grid_id=grid.grid_hash, code_tag=code_tag)
                        for grid in eligible_grids(session, camcasp=True, method=method) for wfn in wfns]
            return [{"wave_function_id": wfn, "method": method, "settings": {"basis": basis} if basis is not None else {}, "code_tag": code_tag}
                    for wfn in wfns]
        return [{"wave_function_id": wfn, "code_tag": code_tag}
                for wfn in wfns]

    if model is Distributed_Multipoles:
        # Automatic jobs use the checkpoint that produced the solution.
        parents = select(ElectrostaticPartitioning.id, Wave_Function.id).join(
            Wave_Function, Wave_Function.id == ElectrostaticPartitioning.wave_function_id
        ).join(FCHK_File, FCHK_File.id == Wave_Function.id).join(
            ISA_Weights, ISA_Weights.id == ElectrostaticPartitioning.id
        ).where(ElectrostaticPartitioning.status == 1, Wave_Function.status == 1)
        if ids != "all":
            parents = parents.where(ElectrostaticPartitioning.id.in_(ids))
        rows = session.exec(parents).all()
        return [dict(partitioning_id=part, wave_function_id=wfn, grid_id=grid.grid_hash, code_tag=code_tag)
                for grid in eligible_grids(session) for part, wfn in rows]

    # KLD needs a partitioning in the same family as the stockholder weights.
    if model is KLD:
        family = ISA_Weights.model_fields["family"].default
        if density_map_id is not None:
            # Restrict the joined calculation to the reference map's wave function and quadrature.
            reference = session.get(DNS_ESP_SRF, density_map_id)
            if reference is None or reference.status != 1 or reference.eval_type != "grid":
                raise ValueError("KLD requires a completed grid-based density ESP")
            eligible = select(ISA_Weights.id).join(ElectrostaticPartitioning).where(
                ElectrostaticPartitioning.wave_function_id == reference.wave_function_id,
                ElectrostaticPartitioning.family == family, ElectrostaticPartitioning.status == 1)
            return [{"partitioning_id": key, "grid_id": reference.grid_id, "code_tag": code_tag}
                    for key in session.exec(eligible)]
        partitions = session.exec(select(ISA_Weights.id).join(ElectrostaticPartitioning).where(
            ElectrostaticPartitioning.family == family, ElectrostaticPartitioning.status == 1)).all()
        return [{"partitioning_id": part, "grid_id": grid.grid_hash, "code_tag": code_tag}
                for grid in eligible_grids(session) for part in partitions]
    if model is DNS_ESP_SRF:
        query = select(ISD_SRF).where(ISD_SRF.status == 1)
        if ids != "all":
            query = query.where(ISD_SRF.id.in_(ids))
        surfaces = session.exec(query).all()
        return [{"wave_function_id": surf.wave_function_id, "surface_id": surf.id,
                 "grid_id": grid.grid_hash, "code_tag": code_tag} for grid in eligible_grids(session) for surf in surfaces]

    # DMP maps pair parents on the same wave function. Differences pair maps on the same mesh.
    if model is Distributed_Polarisabilities:
        pairs = select(Wave_Function.id, ElectrostaticPartitioning.id).join(ElectrostaticPartitioning).where(
            Wave_Function.status == 1, ElectrostaticPartitioning.status == 1)
        return [{"wave_function_id": wfn, "partitioning_id": part} for wfn, part in session.exec(pairs)]
    if model in (DMP_ESP_SRF, MOL_ESP_SRF):
        # A recomputed set can evaluate a different checkpoint of the same conformation.
        distributed = select(Distributed_Multipoles.id, Distributed_Multipoles.partitioning_id,
                             Distributed_Multipoles.wave_function_id.label("wfn")).where(
                                 Distributed_Multipoles.status == 1).subquery()
    if model is DMP_ESP_SRF:
        pairs = select(distributed.c.id, distributed.c.partitioning_id, ISD_SRF.id).join(
            ISD_SRF, ISD_SRF.wave_function_id == distributed.c.wfn).where(ISD_SRF.status == 1)
        if ids != "all":
            pairs = pairs.where(ISD_SRF.id.in_(ids))
        return [dict(partitioning_id=part, distributed_multipoles_id=key, surface_id=surf, code_tag=code_tag)
                for key, part, surf in session.exec(pairs)]
    if model is MOL_ESP_SRF:
        # Default molecular maps include every compatible Psi4 result and distributed multipole set.
        surfaces = select(ISD_SRF).where(ISD_SRF.status == 1)
        if ids != "all":
            surfaces = surfaces.where(ISD_SRF.id.in_(ids))
        jobs = []
        for surface in session.exec(surfaces):
            psi4 = select(Molecular_Multipoles.id).where(Molecular_Multipoles.wfn_id == surface.wave_function_id)
            sources = select(distributed.c.id).where(distributed.c.wfn == surface.wave_function_id)
            for field, parents in (("molecular_multipoles_id", psi4), ("distributed_multipoles_id", sources)):
                jobs.extend({field: parent, "surface_id": surface.id, "code_tag": code_tag}
                            for parent in session.exec(parents))
        return jobs

    # Compare only completed maps attached to the same mesh.
    if model in (DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF):
        trial, field = (DMP_ESP_SRF, "dmp_map_id") if model is DMP_vs_DNS_ESP_SRF else (MOL_ESP_SRF, "mol_map_id")
        pairs = select(trial.id, DNS_ESP_SRF.id, DNS_ESP_SRF.surface_id).join(
            DNS_ESP_SRF, DNS_ESP_SRF.surface_id == trial.surface_id
        ).where(trial.status == 1, DNS_ESP_SRF.status == 1)
        if ids != "all":
            pairs = pairs.where(DNS_ESP_SRF.surface_id.in_(ids))
        return [{field: trial_id, "rho_map_id": rho, "surface_id": surf, "code_tag": code_tag}
                for trial_id, rho, surf in session.exec(pairs)]
    raise ValueError(f"Provide explicit records for {model.__name__}")


def expand_parent_inputs(session, model, records, defaults):
    """Yield each compatible input and whether it was selected automatically."""
    if defaults:
        for record in crossing_parents(session, model, **defaults):
            yield record, True
        return

    # Prepared rows and setup tables have no parent selectors.
    if not hasattr(model, "job_key") and model is not Distributed_Polarisabilities:
        for record in records:
            yield record, False
        return

    parent_keys = {column.key for column in model.__table__.columns if column.foreign_keys} - {"code_tag", "algorithm"}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Each record must be an object")

        # Resolve the preset before crossing parent IDs so inherit_all sees this grid.
        if model in (Distributed_Multipoles, KLD) and record.get("grid_id") == "lisa_default":
            from util.evaluation_grid import lisa_default_grid

            grid = lisa_default_grid()
            if session.get(type(grid), grid.grid_hash) is None:
                session.add(grid)
                session.flush()
            record = dict(record, grid_id=grid.grid_hash)

        # Scalar parent IDs retain the explicit-job path, including advance scheduling.
        selectors = {key: record[key] for key in parent_keys & record.keys()}
        if not any(value == "inherit_all" or isinstance(value, list) for value in selectors.values()):
            yield record, False
            continue

        # Expand wave functions alone for DMA0 and for a method-specific default grid.
        cross_grids = True
        method = partition_method(record.get("method", "")) if model is ElectrostaticPartitioning else None
        if method in CAMCASP_METHODS:
            if method == PartitionMethod.GDMA and "grid_id" in record:
                check_dma_grid(camcasp_settings(method, record.get("settings", {})), record["grid_id"])
            cross_grids = record.get("grid_id") is not None
            if not cross_grids:
                selectors.pop("grid_id", None)

        # Intersect each selector independently with the compatible, completed parents.
        allowed = {}
        for key, value in selectors.items():
            if value == "inherit_all":
                allowed[key] = None
            else:
                values = value if isinstance(value, list) else [value]
                if not all(type(item) in (int, str) and item != "inherit_all" for item in values):
                    raise ValueError(f"{key} expects inherit_all or a list of parent IDs")
                allowed[key] = set(values)
        options = {key: value for key, value in record.items() if key not in selectors}
        candidates = crossing_parents(session, model, options.get("code_tag"), method=options.get("method"),
                                      cross_grids=cross_grids)
        if model is Distributed_Polarisabilities and options:
            raise ValueError(f"Unexpected distributed polarisability inputs: {sorted(options)}")
        for candidate in candidates:
            if all(key in candidate and (ids is None or candidate[key] in ids) for key, ids in allowed.items()):
                yield {**candidate, **options}, "inherit_all" in selectors.values()


def job_already_present(session, model, row, key, force):
    # Prefer the requested version even when a different version was stored first.
    identity = {name: getattr(row, name) for name in key}
    if getattr(row, "method", None) in CAMCASP_METHODS and "settings" in identity:
        del identity["settings"]
        identity["settings_hash"] = row.settings_hash
    match = session.exec(select(model).filter_by(**identity)).one_or_none()
    if match is not None or force:
        return match, False

    # A producer or setup tag alone does not require another calculation.
    inputs = {k: v for k, v in identity.items() if k not in {"code_tag", "setup_tag"}}
    prior = session.exec(select(model).filter_by(**inputs).order_by(model.id)).first()
    return prior, prior is not None


def native_moment_ids(session, model):
    # Index successful native results once without loading their tensors.
    rows = select(model.partitioning_id, model.wave_function_id, model.grid_id, model.max_rank,
                  model.id).where(model.side_result_from != "none", model.status == 1)
    return {(part, wfn, grid): (rank, key) for part, wfn, grid, rank, key in session.exec(rows)}


def resolved_inputs(session, model, records, force):
    """Pair each validated input with a reusable native result ID, if available."""
    native = None
    for record, inherited in records:
        if not isinstance(record, dict):
            raise ValueError("Each record must be an object")
        inputs = surface_job_inputs(session, model, record)

        # An omitted rank accepts the native rank, including older rank-four fits.
        if model is Distributed_Multipoles and inherited and not force:
            if native is None:
                native = native_moment_ids(session, model)
            source = inputs["partitioning_id"], inputs["wave_function_id"], inputs["grid_id"]
            if source in native:
                rank, result_id = native[source]
                if record.get("max_rank", rank) == rank:
                    yield inputs, result_id
                    continue

        # Expand a default ESP job once per available cumulative rank.
        if model not in (DMP_ESP_SRF, MOL_ESP_SRF) or record.keys() & {"rank_mask", "ranks"}:
            yield inputs, None
            continue

        available = inputs["rank_mask"]
        for rank in range(available.bit_length()):
            if available & (1 << rank):
                yield {**inputs, "rank_mask": available & ((1 << (rank + 1)) - 1)}, None


def populate_records(tracker, model, records, force=False, *, prepared_key=None, **defaults):
    # Acquire the SQLite write lock before checking for existing jobs.
    if not defaults and prepared_key is None and (not isinstance(records, list) or not records):
        raise HTTPException(422, "Provide a nonempty list of records")
    session = tracker.session
    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    created, existing = [], []
    omitted_versions = 0
    try:
        id_field, = model.__table__.primary_key.columns.keys()
        key = prepared_key or (model.job_key() if hasattr(model, "job_key") else None)

        # Validate scientific inputs and reuse matching records within this batch.
        requests = expand_parent_inputs(session, model, records, defaults)
        for values, native_id in resolved_inputs(session, model, requests, force):
            row = model(**values)
            if key:
                if prepared_key is None:
                    allowed = set(key)
                    if model is ISD_SRF:
                        allowed.update(("iso_density", "algorithm", "spacing", "relative_refinement_prc"))
                    if model is DNS_ESP_SRF:
                        allowed.update(("wave_function_id", "grid_id", "eval_type", "settings"))
                    if model in (DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF):
                        allowed.add("surface_id")
                    if extras := values.keys() - allowed:
                        raise ValueError(f"Unexpected job inputs: {sorted(extras)}")
                    if any(getattr(row, name) is None and not model.__table__.c[name].nullable for name in key):
                        raise ValueError(f"Missing job input for {model.__name__}: {key}")

                if native_id is not None:
                    existing.append(native_id)
                    continue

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
    except (ValueError, KeyError, TypeError, IntegrityError) as error:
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
