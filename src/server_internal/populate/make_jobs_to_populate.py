"""Generate jobs from eligible inputs and store missing jobs and settings."""

from collections import Counter

from util.producers import CAMCASP_METHODS, HORTON_METHODS, PartitionFamily, PartitionMethod, partition_method
from orm_import.qcAPI_database import RecordStatus
import json

from fastapi import HTTPException
from sqlalchemy import case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only, selectinload
from sqlmodel import select, func

from orm_import.database_declaration import (
    Distributed_Multipoles, Distributed_Polarisabilities, DMP_ESP_SRF, DMP_vs_DNS_ESP_SRF,
    DNS_ESP_SRF, ElectrostaticPartitioning, FCHK_File, grid_setup, ISD_SRF,
    KLD, MOL_ESP_SRF, MOL_vs_DNS_ESP_SRF, Molecular_Multipoles, Wave_Function,
)
from util.camcasp import camcasp_settings, check_dma_grid, default_camcasp_grid
from server_internal.summed_multipoles import store_sum
from .bulk import SERIES_MODELS, insert_jobs, populate_series, repair_rank_series, tag_change
from .util import population_summary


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



def default_evaluation_grid_id(session, *, horton=False):
    # Register the shared density grid once per database.
    from util.evaluation_grid import default_evaluation_grid

    grid = grid_setup.from_horton_grid() if horton else default_evaluation_grid()
    if session.get(grid_setup, grid.grid_hash) is None:
        session.add(grid)
        session.flush()
    return grid.grid_hash


def inherited_grid_id(session, part):
    # CamCASP uses a separate grid. Horton can leave its reference grid implicit.
    if part.method == PartitionMethod.BSISA:
        return default_evaluation_grid_id(session)
    return part.grid_id or default_evaluation_grid_id(session, horton=True)


def checkpoint_sources(*columns):
    # A scheduled calculation can still publish its checkpoint. Skip placeholders
    # and completed imports that do not provide a checkpoint for this workflow.
    wave = Wave_Function
    stored = select(FCHK_File.id).where(FCHK_File.id == wave.id).exists()
    return select(*columns).where(wave.status != RecordStatus.no_run_intended,
                                  (wave.status <= RecordStatus.failed) | stored)


def stockholder_fits(*columns, ids="all", method=None):
    # Eligibility depends on the recipe. The dependency cascade handles readiness.
    part = ElectrostaticPartitioning
    query = select(*columns).where(part.family == PartitionFamily.STOCKHOLDER)
    if ids != "all":
        query = query.where(part.id.in_(ids))
    if method is not None:
        query = query.where(part.method == partition_method(method))
    return query


def dmp_parents(session, records):
    # Fetch only eligibility and identity fields. ISA weights and checkpoints can be large.
    part = ElectrostaticPartitioning
    keys = {row["partitioning_id"] for row, _ in records}
    fits = stockholder_fits(part.id, part.method, part.grid_id, part.wave_function_id,
                            Wave_Function.conformation_id, ids=keys).join(
        Wave_Function, Wave_Function.id == part.wave_function_id)
    parents = {fit.id: fit for fit in session.exec(fits)}

    # An explicit density can come from another calculation on the same geometry.
    ids = {fit.wave_function_id for fit in parents.values()}
    ids.update(row["wave_function_id"] for row, _ in records if "wave_function_id" in row)
    checkpoints = checkpoint_sources(Wave_Function.id, Wave_Function.conformation_id).where(Wave_Function.id.in_(ids))
    return parents, dict(session.exec(checkpoints).all())


def dmp_rows(session, records):
    # Resolve inherited grids once per set of inputs.
    parents, checkpoints = dmp_parents(session, records)
    grids = set(session.exec(select(grid_setup.grid_hash).where(grid_setup.radial_transform != "euler_maclaurin")))
    defaults = {}
    allowed = set(Distributed_Multipoles.job_key()) - {"side_result_from"}
    for record, inherited in records:
        if extras := record.keys() - allowed:
            raise ValueError(f"Unexpected DMP inputs: {sorted(extras)}")
        fit = parents.get(record["partitioning_id"])
        if fit is None:
            raise ValueError("DMP requires a stockholder partitioning")
        wfn = record.get("wave_function_id", fit.wave_function_id)
        if checkpoints.get(wfn) != fit.conformation_id:
            raise ValueError("DMP requires a wave function on the same conformation")

        # A CamCASP fit uses the LISA density preset for independent evaluation.
        grid = record.get("grid_id", "inherit")
        if grid == "inherit":
            key = fit.method, fit.grid_id
            if key not in defaults:
                defaults[key] = inherited_grid_id(session, fit)
                if fit.method == PartitionMethod.BSISA or fit.grid_id is None:
                    grids.add(defaults[key])
            grid = defaults[key]
        if grid not in grids:
            raise ValueError("Select a qcp_dens grid for DMP")
        rank = record.get("max_rank", 5)
        if type(rank) is not int or rank not in range(6):
            raise ValueError("DMP max_rank must be an integer from 0 to 5")
        if not record.get("code_tag"):
            raise ValueError("Provide a DMP code_tag")
        yield (fit.id, wfn, grid), rank, record["code_tag"], inherited, "max_rank" in record


def populate_dmp(session, requests, force):
    # Read job keys in one query, without loading the multipole tensors.
    model = Distributed_Multipoles
    records = list(requests)
    keys = {row["partitioning_id"] for row, _ in records}
    rows = select(model.partitioning_id, model.wave_function_id, model.grid_id, model.max_rank,
                  model.code_tag, model.side_result_from, model.status, model.id).where(
                      model.partitioning_id.in_(keys)).order_by(model.id)
    native, exact, prior = {}, {}, {}
    for part, wfn, grid, rank, tag, origin, status, key in session.exec(rows):
        source = part, wfn, grid
        if origin == "none":
            exact[(*source, rank, tag)] = key
            prior.setdefault((source, rank), tag)
        elif status == RecordStatus.succeeded:
            native[source] = rank, key

    # Deduplicate within this request as well as against earlier producer versions.
    additions, omitted, variants = {}, [], Counter()
    for source, rank, tag, inherited, explicit in dmp_rows(session, records):
        if inherited and not force and source in native:
            highest, key = native[source]
            if not explicit or rank == highest:
                omitted.append(key)
                continue
        identity = (*source, rank, tag)
        if identity in exact:
            omitted.append(exact[identity])
        elif not force and (source, rank) in prior:
            previous = prior[source, rank]
            omitted.append(exact[(*source, rank, previous)])
            variants[tag_change("code_tag", previous, tag)] += 1
        else:
            part, wfn, grid = source
            additions[identity] = model(partitioning_id=part, wave_function_id=wfn, grid_id=grid,
                                        max_rank=rank, code_tag=tag).model_dump(exclude={"id"})
            exact[identity] = identity
            prior.setdefault((source, rank), tag)

    fields = ("partitioning_id", "wave_function_id", "grid_id", "max_rank", "code_tag")
    created, reused = insert_jobs(session, model, fields, additions, omitted)
    return created, reused, variants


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


def molecular_map_inputs(session, surface, values):
    """Resolve both explicit molecular IDs and the distributed source shortcut."""
    values = values.copy()
    molecular_id = values.get("molecular_multipoles_id")
    distributed_id = values.pop("distributed_multipoles_id", None)
    if (molecular_id is None) == (distributed_id is None):
        raise ValueError("Supply either molecular_multipoles_id or distributed_multipoles_id")

    # Use a selected sum's own center unless the caller explicitly requests another.
    axes = ("center_x", "center_y", "center_z")
    if any(axis in values for axis in axes):
        if "expansion_center" in values or not all(axis in values for axis in axes):
            raise ValueError("Provide one complete expansion centre in bohr")
        values["expansion_center"] = [values.pop(axis) for axis in axes]
    center = values.get("expansion_center")
    if molecular_id is not None:
        source = session.get(Molecular_Multipoles, molecular_id)
        if source is None or source.wfn_id != surface.wave_function_id:
            raise ValueError("Moments and surface must use the same wave function")
        distributed_id = source.distributed_multipoles_id
        if distributed_id is not None and center is None:
            center = source.expansion_center
    if center is None:
        center = surface.wave_function.conformation.center_of_nuclear_charge()

    # Each distributed source contributes only one tensor per requested center.
    if distributed_id is not None:
        sites = session.get(Distributed_Multipoles, distributed_id)
        if sites is None or sites.wave_function_id != surface.wave_function_id:
            raise ValueError("Moments and surface must use the same wave function")
        source = store_sum(session, sites, center)
    values.update(molecular_multipoles_id=source.id, expansion_center=center)

    # Psi4 omits rank zero. Its charge is supplied by the compound.
    ranks = source.validated().ranks
    first_missing = next((rank for rank in range(1, 6) if rank not in ranks), 6)
    values["rank_mask"] = selected_rank_mask(values, (1 << first_missing) - 1, MOL_ESP_SRF)
    return values


def distributed_rank_mask(moments):
    # Pending integrations have a requested rank. Completed tensors may stop at rank four.
    if moments.status <= RecordStatus.failed:
        return (1 << (moments.max_rank + 1)) - 1
    return DMP_ESP_SRF.mask_for_ranks([rank for rank in moments.ranks if rank <= 5])


def surface_job_inputs(session, model, values):
    # Resolve the mesh and validate that a trial and its surface share a wave function.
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
        # Plain ISA fits tabulated radial densities directly on the selected grid.
        if method == PartitionMethod.ISA:
            if values.get("basis") is not None or any(settings.get(k) is not None for k in ("basis", "solver")):
                raise ValueError("Plain ISA takes no basis or solver")
            settings = {k: v for k, v in settings.items() if k not in ("basis", "solver")}

        # Treat explicit and implicit quadprog requests as the same GISA fit.
        if method == PartitionMethod.GISA:
            if settings.get("solver") not in (None, "quadprog"):
                raise ValueError("GISA requires the quadprog solver")
            settings = {**settings, "solver": "quadprog"}
        lmax = settings.get("lmax", 5)
        if lmax is not None and (type(lmax) is not int or lmax not in (4, 5)):
            raise ValueError("Horton lmax must be 4, 5 or null")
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

    if model is MOL_ESP_SRF:
        return molecular_map_inputs(session, surface, values)

    # A distributed map uses either native site moments or a separate integration.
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
    source = moments if moments is not None else session.get(ElectrostaticPartitioning, values["partitioning_id"])
    source_wfn = getattr(source, "wave_function_id", None)
    if source_wfn != surface.wave_function_id:
        raise ValueError("Moments and surface must use the same wave function")

    # Resolve the default mask from the actual stored source, including older rank-four jobs.
    if moments is not None:
        available = distributed_rank_mask(moments)
    else:
        # A default series requires recorded moments. Explicit jobs can be scheduled in advance.
        if not (values.keys() & {"rank_mask", "ranks"}) or values.get("rank_mask") == "max":
            raise ValueError("Store distributed multipoles before requesting all rank truncations")

        recipe = json.loads(source.settings)
        highest = recipe.get("max_rank", recipe.get("lmax", 5 if source.method == PartitionMethod.GDMA else 4))
        if highest is None:
            raise ValueError("This fit has no native moments. Supply a separate distributed_multipoles_id")
        available = (1 << (highest + 1)) - 1
    values = values.copy()
    values["rank_mask"] = selected_rank_mask(values, available, model)
    return values


def redundant_esp_sources():
    """Find alternate representations of the same fit and wave function."""
    # Prefer stored Cartesian tensors, then stored spherical moments. Queued
    # integrations can still supply future maps when no result exists yet.
    source = Distributed_Multipoles
    cartesian = func.upper(source.representation) == "CARTESIAN"
    ready = source.status == RecordStatus.succeeded
    priority = case((ready & cartesian, 2), (ready, 1), else_=0)
    preferred = func.max(priority).over(partition_by=(source.partitioning_id, source.wave_function_id))
    sources = select(source.id, source.partitioning_id, source.side_result_from,
                     cartesian.label("cartesian"), preferred.label("preferred")).subquery()

    # Keep distinct grids of the chosen representation.
    return select(sources).where(
        (sources.c.preferred > 0) & (sources.c.cartesian != (sources.c.preferred == 2))
    ).subquery()


def esp_map_parents(session, model, code_tag, ids, *, molecular_ids=None, explicit_source=False):
    # A surface ID fixes the mesh identity. The commit cascade determines readiness.
    surfaces = select(ISD_SRF.id, ISD_SRF.wave_function_id)
    if ids != "all":
        surfaces = surfaces.where(ISD_SRF.id.in_(ids))
    if model is DNS_ESP_SRF:
        meshes = session.exec(surfaces).all()
        return [dict(wave_function_id=wfn, surface_id=key, grid_id=grid.grid_hash, code_tag=code_tag)
                for grid in eligible_grids(session) for key, wfn in meshes]

    # Explicit molecular IDs can also select previously summed custom centers.
    mesh = surfaces.subquery()
    if model is MOL_ESP_SRF:
        molecular = Molecular_Multipoles
        query = select(mesh.c.id, molecular.id).join(molecular, molecular.wfn_id == mesh.c.wave_function_id)
        if molecular_ids is not None:
            query = query.where(molecular.id.in_(molecular_ids))
        else:
            query = query.where(molecular.distributed_multipoles_id.is_(None))
        jobs = [dict(surface_id=surf, molecular_multipoles_id=key, code_tag=code_tag)
                for surf, key in session.exec(query)]
        # The default distributed evaluation already includes its nuclear-center sum.
        return jobs

    # An explicit source ID can still request the native spherical evaluation.
    moments = Distributed_Multipoles
    pairs = select(mesh.c.id, moments.id, moments.partitioning_id).join(
        moments, moments.wave_function_id == mesh.c.wave_function_id
    )
    if not explicit_source:
        pairs = pairs.where(moments.id.not_in(select(redundant_esp_sources().c.id)))
    return [dict(surface_id=surf, distributed_multipoles_id=key, partitioning_id=part, code_tag=code_tag)
            for surf, key, part in session.exec(pairs)]


def crossing_parents(session, model, code_tag, *, ids="all", method=None, basis=None, density_map_id=None,
                     cross_grids=None, series_only=False, explicit_source=False):
    """Generate jobs from the eligible parents, inside the population transaction."""

    # Placeholder wave functions are never scheduled for checkpoint production.
    if model in (ElectrostaticPartitioning, ISD_SRF):
        query = checkpoint_sources(Wave_Function.id)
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
            if method in CAMCASP_METHODS and cross_grids is not False:
                return [dict(wave_function_id=wfn, method=method, basis=basis,
                             grid_id=grid.grid_hash, code_tag=code_tag)
                        for grid in eligible_grids(session, camcasp=True, method=method) for wfn in wfns]

            # Preserve Horton's implicit grid unless the record selects registered grids.
            settings = {"basis": basis} if basis is not None else {}
            fits = [dict(wave_function_id=wfn, method=method, settings=settings, code_tag=code_tag) for wfn in wfns]
            if method in HORTON_METHODS and cross_grids:
                return [dict(fit, grid_id=grid.grid_hash) for grid in eligible_grids(session) for fit in fits]
            return fits
        return [{"wave_function_id": wfn, "code_tag": code_tag}
                for wfn in wfns]

    if model is Distributed_Multipoles:
        # Automatic jobs use the checkpoint that produced the solution.
        part = ElectrostaticPartitioning
        parents = stockholder_fits(part.id, part.wave_function_id, ids=ids, method=method)
        rows = session.exec(parents.where(part.wave_function_id.in_(checkpoint_sources(Wave_Function.id)))).all()
        if cross_grids is False:
            return [dict(partitioning_id=part, wave_function_id=wfn, code_tag=code_tag)
                    for part, wfn in rows]
        return [dict(partitioning_id=part, wave_function_id=wfn, grid_id=grid.grid_hash, code_tag=code_tag)
                for grid in eligible_grids(session) for part, wfn in rows]

    # KLD needs a partitioning in the same family as the stockholder weights.
    if model is KLD:
        eligible = stockholder_fits(ElectrostaticPartitioning.id, ids=ids, method=method)
        if density_map_id is not None:
            # Restrict the joined calculation to the reference map's wave function and quadrature.
            reference = session.get(DNS_ESP_SRF, density_map_id)
            if reference is None or reference.status != RecordStatus.succeeded or reference.eval_type != "grid":
                raise ValueError("KLD requires a completed grid-based density ESP")
            eligible = eligible.where(ElectrostaticPartitioning.wave_function_id == reference.wave_function_id)
            return [{"partitioning_id": key, "grid_id": reference.grid_id, "code_tag": code_tag}
                    for key in session.exec(eligible)]
        partitions = session.exec(eligible).all()
        return [{"partitioning_id": part, "grid_id": grid.grid_hash, "code_tag": code_tag}
                for grid in eligible_grids(session) for part in partitions]
    if model is Distributed_Polarisabilities:
        pairs = select(ElectrostaticPartitioning.wave_function_id, ElectrostaticPartitioning.id)
        return [{"wave_function_id": wfn, "partitioning_id": part} for wfn, part in session.exec(pairs)]

    if model in (DNS_ESP_SRF, DMP_ESP_SRF, MOL_ESP_SRF):
        return esp_map_parents(session, model, code_tag, ids, explicit_source=explicit_source)

    # Pair maps on the same mesh. Both map statuses participate in the cascade.
    if model in (DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF):
        trial, field = (DMP_ESP_SRF, "dmp_map_id") if model is DMP_vs_DNS_ESP_SRF else (MOL_ESP_SRF, "mol_map_id")
        pairs = select(trial.id, DNS_ESP_SRF.id, DNS_ESP_SRF.surface_id).join(
            DNS_ESP_SRF, DNS_ESP_SRF.surface_id == trial.surface_id
        )
        # Historical native maps use a null source ID and refer to their fit.
        if trial is DMP_ESP_SRF and not explicit_source:
            skipped = redundant_esp_sources()
            native = select(skipped.c.partitioning_id).where(skipped.c.side_result_from != "none")
            key = trial.distributed_multipoles_id
            pairs = pairs.where(case((key.is_(None), trial.partitioning_id.not_in(native)),
                                     else_=key.not_in(select(skipped.c.id))))
        if series_only:
            pairs = pairs.where(trial.series.is_(True))
        if ids != "all":
            pairs = pairs.where(DNS_ESP_SRF.surface_id.in_(ids))
        return [{field: trial_id, "rho_map_id": rho, "surface_id": surf, "code_tag": code_tag}
                for trial_id, rho, surf in session.exec(pairs)]
    raise ValueError(f"Provide explicit records for {model.__name__}")


def expand_parent_inputs(session, model, records, defaults):
    """Yield each compatible input and whether it was selected automatically."""
    if defaults:
        # A grouped workflow must not create one extra comparison per historical cutoff.
        if model in (DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF):
            defaults = dict(defaults, series_only=True)
        for record in crossing_parents(session, model, **defaults):
            yield record, True
        return

    # Prepared rows and setup tables have no parent selectors.
    if not hasattr(model, "job_key") and model is not Distributed_Polarisabilities:
        for record in records:
            yield record, False
        return

    parent_keys = {column.key for column in model.__table__.columns if column.foreign_keys} - {"code_tag", "algorithm"}
    if model is MOL_ESP_SRF:
        parent_keys.add("distributed_multipoles_id")
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Each record must be an object")

        if model is ElectrostaticPartitioning:
            # Merge split YAML before expanding parent IDs so defaults preserve explicit nulls.
            from qcp_orm.util.partitioning_settings import combine_settings
            record = combine_settings(record)

        # Resolve the preset before crossing parent IDs so inherit_all sees this grid.
        if model in (Distributed_Multipoles, KLD) and record.get("grid_id") == "lisa_default":
            record = dict(record, grid_id=default_evaluation_grid_id(session))

        # Resolve inheritance per fit after expanding parent IDs, without crossing all grids.
        inherit_grid = model is Distributed_Multipoles and record.get("grid_id", "inherit") == "inherit"
        if inherit_grid:
            record = {key: value for key, value in record.items() if key != "grid_id"}

        # Scalar parent IDs retain the explicit-job path, including advance scheduling.
        selectors = {key: record[key] for key in parent_keys & record.keys()}
        if not any(value == "inherit_all" or isinstance(value, list) for value in selectors.values()):
            yield record, False
            continue

        # Expand wave functions alone for DMA0 and for a method-specific default grid.
        cross_grids = "grid_id" in selectors if model is ElectrostaticPartitioning else not inherit_grid
        method = partition_method(record.get("method", "")) if model is ElectrostaticPartitioning else None
        if method in CAMCASP_METHODS:
            if method == PartitionMethod.GDMA and "grid_id" in record:
                check_dma_grid(camcasp_settings(method, record.get("settings", {})), record["grid_id"])
            cross_grids = record.get("grid_id") is not None
            if not cross_grids:
                selectors.pop("grid_id", None)

        # Intersect each selector independently with the compatible parents.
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
        explicit_source = any(allowed.get(key) is not None for key in ("distributed_multipoles_id", "dmp_map_id"))
        if model is MOL_ESP_SRF:
            if {"molecular_multipoles_id", "distributed_multipoles_id"} <= selectors.keys():
                raise ValueError("Choose one source of molecular moments")
            surfaces = allowed.get("surface_id") or "all"
            if "distributed_multipoles_id" in selectors:
                # An explicit center can be requested before its sum exists.
                candidates = esp_map_parents(session, DMP_ESP_SRF, options.get("code_tag"), surfaces,
                                             explicit_source=explicit_source)
                for candidate in candidates:
                    candidate.pop("partitioning_id")
            else:
                candidates = esp_map_parents(session, model, options.get("code_tag"), surfaces,
                                             molecular_ids=allowed.pop("molecular_multipoles_id", None))
        else:
            candidates = crossing_parents(session, model, options.get("code_tag"), method=options.get("method"),
                                          cross_grids=cross_grids, explicit_source=explicit_source)
        # A method filter selects fits without changing the identity of the evaluation.
        if model in (KLD, Distributed_Multipoles):
            options.pop("method", None)
        if model is Distributed_Polarisabilities and options:
            raise ValueError(f"Unexpected distributed polarisability inputs: {sorted(options)}")
        for candidate in candidates:
            if all(key in candidate and (ids is None or candidate[key] in ids) for key, ids in allowed.items()):
                yield {**candidate, **options}, "inherit_all" in selectors.values()


def job_already_present(session, model, row, key, force, *, force_code=False, force_settings=False):
    # Prefer the requested version even when a different version was stored first.
    identity = {name: getattr(row, name) for name in key}
    if getattr(row, "method", None) in CAMCASP_METHODS and "settings" in identity:
        del identity["settings"]
        identity["settings_hash"] = row.settings_hash
    horton = model is ElectrostaticPartitioning and row.method in HORTON_METHODS
    if horton:
        del identity["settings"]
        identity.update(method_settings_hash=row.method_settings_hash, extra_settings_hash=row.extra_settings_hash)
    query = select(model)
    if model is MOL_ESP_SRF:
        # Older JSON centers can use integer literals or signed zero for the same point.
        for axis, value in enumerate(identity.pop("expansion_center")):
            query = query.where(func.json_extract(model.expansion_center, f"$[{axis}]") == value)
    match = session.exec(query.filter_by(**identity)).one_or_none()
    if match is not None or force:
        return match, None

    # Relax only those dimensions that the caller did not force.
    inputs = identity.copy()
    if not force_code:
        inputs.pop("code_tag", None)
        inputs.pop("setup_tag", None)
    if horton and not force_settings:
        inputs.pop("extra_settings_hash")
    if inputs == identity:
        return None, None
    prior = session.exec(query.filter_by(**inputs).order_by(model.id)).first()
    if prior is None:
        return None, None

    # Count the reused job once even if both tags changed.
    changes = [tag_change(name, getattr(prior, name), identity[name])
               for name in ("code_tag", "setup_tag")
               if name in identity and getattr(prior, name) != identity[name]]
    if horton and prior.extra_settings_hash != row.extra_settings_hash:
        changes.append(tag_change("extra_settings", json.dumps(prior.extra_settings), json.dumps(row.extra_settings)))
    return prior, ", ".join(changes)


def resolved_inputs(session, model, records):
    """Keep cumulative cutoffs together. Explicit rank masks still select a single map."""
    for record, _ in records:
        if not isinstance(record, dict):
            raise ValueError("Each record must be an object")
        inputs = surface_job_inputs(session, model, record)

        if model in (DMP_ESP_SRF, MOL_ESP_SRF):
            # A cumulative series must never silently fill in a caller's omitted ranks.
            explicit = bool(record.keys() & {"rank_mask", "ranks"})
            if inputs.setdefault("series", not explicit) and explicit:
                raise ValueError("Omit ranks and rank_mask to request a cumulative ESP series")
            if inputs["series"] and model is DMP_ESP_SRF:
                parent = session.get(ElectrostaticPartitioning, inputs["partitioning_id"])
                key = inputs.get("distributed_multipoles_id")
                source = session.get(Distributed_Multipoles, key) if key else parent.distributed_multipoles
                if source is None:
                    raise ValueError("Grouped ESP requires a registered distributed source")
                store_sum(session, source, source.wave_function.conformation.center_of_nuclear_charge())
        yield inputs


def distributed_series_inputs(session, records):
    # Read each source once across all meshes. Load full site tensors only
    # when store_sum needs to backfill a missing molecular expansion.
    source = Distributed_Multipoles
    ids = {record["distributed_multipoles_id"] for record in records}
    query = select(source).where(source.id.in_(ids)).options(
        load_only(source.id, source.status, source.side_result_from, source.ranks, source.max_rank,
                  source.wave_function_id),
        selectinload(source.wave_function).selectinload(Wave_Function.conformation),
        selectinload(source.molecular_multipoles).load_only(Molecular_Multipoles.expansion_center),
    )
    ranks = {}
    for moments in session.exec(query):
        center = moments.wave_function.conformation.center_of_nuclear_charge()
        store_sum(session, moments, center)
        ranks[moments.id] = distributed_rank_mask(moments), moments.side_result_from != "none"

    # Native moments are identified by their partitioning alone.
    for record in records:
        mask, native = ranks[record["distributed_multipoles_id"]]
        if native:
            record.pop("distributed_multipoles_id")
        yield dict(record, rank_mask=mask, series=True)


def automatic_series_inputs(session, model, requests):
    # Automatic crossings already join compatible wave functions or shared meshes.
    if model is DMP_ESP_SRF:
        yield from distributed_series_inputs(session, [record for record, _ in requests])
        return

    # Resolve each standalone molecular source once, regardless of mesh count.
    resolved = {}
    for record, _ in requests:
        if model is not MOL_ESP_SRF:
            yield record
            continue
        key = record["molecular_multipoles_id"]
        if key not in resolved:
            resolved[key] = dict(surface_job_inputs(session, model, record), series=True)
        yield dict(resolved[key], surface_id=record["surface_id"])


def queue_fit_klds(session, fits, tag, force):
    # Resolve each shared evaluation grid once, including the BS-ISA default.
    grids = {}
    for part in fits.values():
        key = part.method, part.grid_id
        if key not in grids:
            grids[key] = inherited_grid_id(session, part)

    # Look up the whole batch under the population write lock.
    query = select(KLD.partitioning_id, KLD.grid_id).where(KLD.partitioning_id.in_(list(fits)))
    if force:
        query = query.where(KLD.code_tag == tag)
    existing = set(session.exec(query).all())

    # Keep ORM inserts so the dependency cascade sees newly queued jobs.
    jobs = []
    for part in fits.values():
        grid_id = grids[part.method, part.grid_id]
        if (part.id, grid_id) not in existing:
            jobs.append(KLD(partitioning_id=part.id, grid_id=grid_id, code_tag=tag))
    session.add_all(jobs)
    return len(jobs)


def populate_records(tracker, model, records, force=False, *, prepared_key=None, kld_code_tag=None,
                     force_code=False, force_settings=False, **defaults):
    # Acquire the SQLite write lock before checking for existing jobs.
    if not defaults and prepared_key is None and (not isinstance(records, list) or not records):
        raise HTTPException(422, "Provide a nonempty list of records")
    session = tracker.session
    if not session.info.get("population_preview"):
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    created, existing = [], []
    variants = Counter()
    fits = {}
    try:
        id_field, = model.__table__.primary_key.columns.keys()
        key = prepared_key or (model.job_key() if hasattr(model, "job_key") else None)

        # Validate scientific inputs and reuse matching records within this batch.
        requests = expand_parent_inputs(session, model, records, defaults)
        if model is Distributed_Multipoles:
            created, existing, variants = populate_dmp(session, requests, force)
            requests = ()
        elif defaults and model in SERIES_MODELS:
            inputs = automatic_series_inputs(session, model, requests)
            created, existing, variants = populate_series(session, model, inputs, force,
                                                          ids=defaults.get("ids", "all"), code_tag=defaults["code_tag"])
            requests = ()
        for values in resolved_inputs(session, model, requests):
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

                # With --force, reuse only an exact job key match, including code_tag.
                match, variant = job_already_present(session, model, row, key, force,
                                                     force_code=force_code, force_settings=force_settings)
                if variant:
                    variants[variant] += 1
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
                repair_rank_series(model, match, values.get("code_tag"))

            # Include reused fits so repeating population can backfill missing KLD rows.
            if model is ElectrostaticPartitioning and kld_code_tag and row.family == PartitionFamily.STOCKHOLDER:
                fit = match or row
                fits[fit.id] = fit

        # Queue at most one KLD per fit, including repeated inputs in this request.
        kld_created = queue_fit_klds(session, fits, kld_code_tag, force or force_code) if fits else 0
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

    # Keep automatic follow-ups separate from the requested model's totals.
    extra = {"queued_kld": kld_created} if kld_code_tag else {}
    tracker.messanger.add_message(population_summary(model, len(created), len(existing), variants=variants, **extra))
    return tracker
