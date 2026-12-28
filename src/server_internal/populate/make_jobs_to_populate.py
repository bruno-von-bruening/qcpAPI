"""Generate jobs from eligible inputs and store missing jobs and settings."""

from collections import Counter

from util.producers import CAMCASP_METHODS, HORTON_METHODS, PartitionFamily, PartitionMethod, partition_method
from orm_import.qcAPI_database import RecordStatus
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



def default_evaluation_grid_id(session, *, horton=False):
    # Register the shared density grid once per database.
    from util.evaluation_grid import lisa_default_grid

    grid = grid_setup.from_horton_grid() if horton else lisa_default_grid()
    if session.get(grid_setup, grid.grid_hash) is None:
        session.add(grid)
        session.flush()
    return grid.grid_hash


def inherited_grid_id(session, part):
    # CamCASP uses a separate grid. Horton can leave its reference grid implicit.
    if part.method == PartitionMethod.BSISA:
        return default_evaluation_grid_id(session)
    return part.grid_id or default_evaluation_grid_id(session, horton=True)


def dmp_parents(session, records):
    # Fetch only eligibility and identity fields. ISA weights and checkpoints can be large.
    part = ElectrostaticPartitioning
    keys = {row["partitioning_id"] for row, _ in records}
    fits = select(part.id, part.method, part.grid_id, part.wave_function_id, Wave_Function.conformation_id).join(
        ISA_Weights, ISA_Weights.id == part.id
    ).join(Wave_Function, Wave_Function.id == part.wave_function_id).where(
        part.id.in_(keys), part.status == RecordStatus.succeeded, part.family == PartitionFamily.STOCKHOLDER)
    parents = {fit.id: fit for fit in session.exec(fits)}

    # An explicit density can come from another calculation on the same geometry.
    ids = {fit.wave_function_id for fit in parents.values()}
    ids.update(row["wave_function_id"] for row, _ in records if "wave_function_id" in row)
    checkpoints = select(Wave_Function.id, Wave_Function.conformation_id).join(FCHK_File).where(
        Wave_Function.id.in_(ids), Wave_Function.status == RecordStatus.succeeded)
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
            raise ValueError("DMP requires a completed partitioning with ISA weights")
        wfn = record.get("wave_function_id", fit.wave_function_id)
        if checkpoints.get(wfn) != fit.conformation_id:
            raise ValueError("DMP requires a completed checkpoint on the same conformation")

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


def tag_change(field, existing, requested):
    return f"existing {field}={existing}, requested {field}={requested}"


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
            exact[source, rank, tag] = key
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
        identity = source, rank, tag
        if identity in exact:
            omitted.append(exact[identity])
        elif not force and (source, rank) in prior:
            previous = prior[source, rank]
            omitted.append(exact[source, rank, previous])
            variants[tag_change("code_tag", previous, tag)] += 1
        else:
            part, wfn, grid = source
            additions[identity] = model(partitioning_id=part, wave_function_id=wfn, grid_id=grid,
                                        max_rank=rank, code_tag=tag).model_dump(exclude={"id"})
            exact[identity] = identity
            prior.setdefault((source, rank), tag)

    # Only validated, pending, independent evaluations use this bulk insert.
    created = {}
    if additions:
        table = model.__table__
        statement = table.insert().returning(table.c.id, table.c.partitioning_id, table.c.wave_function_id,
                                             table.c.grid_id, table.c.max_rank, table.c.code_tag)
        for key, part, wfn, grid, rank, tag in session.connection().execute(statement, list(additions.values())):
            created[(part, wfn, grid), rank, tag] = key
    return [created[key] for key in additions], [created.get(key, key) for key in omitted], variants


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
        # Treat explicit and implicit quadprog requests as the same GISA fit.
        if method == PartitionMethod.GISA:
            if settings.get("solver") not in (None, "quadprog"):
                raise ValueError("GISA requires the quadprog solver")
            settings = {**settings, "solver": "quadprog"}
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
    if isinstance(source, Distributed_Multipoles) and source.status != RecordStatus.succeeded:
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


def esp_map_parents(session, model, code_tag, ids):
    # A surface ID fixes the mesh identity. The commit cascade determines readiness.
    surfaces = select(ISD_SRF.id, ISD_SRF.wave_function_id)
    if ids != "all":
        surfaces = surfaces.where(ISD_SRF.id.in_(ids))
    if model is DNS_ESP_SRF:
        meshes = session.exec(surfaces).all()
        return [dict(wave_function_id=wfn, surface_id=key, grid_id=grid.grid_hash, code_tag=code_tag)
                for grid in eligible_grids(session) for key, wfn in meshes]

    # Rank masks require recorded moments. A recomputation may use another checkpoint.
    mesh = surfaces.subquery()
    moments = Distributed_Multipoles
    pairs = select(mesh.c.id, moments.id, moments.partitioning_id).join(
        moments, moments.wave_function_id == mesh.c.wave_function_id
    ).where(moments.status == RecordStatus.succeeded)
    if model is DMP_ESP_SRF:
        return [dict(surface_id=surf, distributed_multipoles_id=key, partitioning_id=part, code_tag=code_tag)
                for surf, key, part in session.exec(pairs)]

    # Molecular maps also accept Psi4 moments. Match both source types by wave function.
    psi4 = select(mesh.c.id, Molecular_Multipoles.id).join(
        Molecular_Multipoles, Molecular_Multipoles.wfn_id == mesh.c.wave_function_id)
    jobs = [dict(surface_id=surf, molecular_multipoles_id=key, code_tag=code_tag)
            for surf, key in session.exec(psi4)]
    jobs.extend(dict(surface_id=surf, distributed_multipoles_id=key, code_tag=code_tag)
                for surf, key, _ in session.exec(pairs))
    return jobs


def crossing_parents(session, model, code_tag, *, ids="all", method=None, basis=None, density_map_id=None,
                     cross_grids=None):
    """Generate jobs from the eligible parents, inside the population transaction."""

    # Partitionings and surfaces use completed wave functions with a stored checkpoint.
    if model in (ElectrostaticPartitioning, ISD_SRF):
        query = select(Wave_Function.id).join(FCHK_File).where(Wave_Function.status == RecordStatus.succeeded)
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
        parents = select(ElectrostaticPartitioning.id, Wave_Function.id).join(
            Wave_Function, Wave_Function.id == ElectrostaticPartitioning.wave_function_id
        ).join(FCHK_File, FCHK_File.id == Wave_Function.id).join(
            ISA_Weights, ISA_Weights.id == ElectrostaticPartitioning.id
        ).where(ElectrostaticPartitioning.status == RecordStatus.succeeded, Wave_Function.status == RecordStatus.succeeded)
        if ids != "all":
            parents = parents.where(ElectrostaticPartitioning.id.in_(ids))
        rows = session.exec(parents).all()
        if cross_grids is False:
            return [dict(partitioning_id=part, wave_function_id=wfn, code_tag=code_tag)
                    for part, wfn in rows]
        return [dict(partitioning_id=part, wave_function_id=wfn, grid_id=grid.grid_hash, code_tag=code_tag)
                for grid in eligible_grids(session) for part, wfn in rows]

    # KLD needs a partitioning in the same family as the stockholder weights.
    if model is KLD:
        family = ISA_Weights.model_fields["family"].default
        eligible = select(ISA_Weights.id).join(ElectrostaticPartitioning).where(
            ElectrostaticPartitioning.family == family, ElectrostaticPartitioning.status == RecordStatus.succeeded)
        if method is not None:
            eligible = eligible.where(ElectrostaticPartitioning.method == partition_method(method))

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
        pairs = select(Wave_Function.id, ElectrostaticPartitioning.id).join(ElectrostaticPartitioning).where(
            Wave_Function.status == RecordStatus.succeeded, ElectrostaticPartitioning.status == RecordStatus.succeeded)
        return [{"wave_function_id": wfn, "partitioning_id": part} for wfn, part in session.exec(pairs)]

    if model in (DNS_ESP_SRF, DMP_ESP_SRF, MOL_ESP_SRF):
        return esp_map_parents(session, model, code_tag, ids)

    # Pair maps on the same mesh. Both map statuses participate in the cascade.
    if model in (DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF):
        trial, field = (DMP_ESP_SRF, "dmp_map_id") if model is DMP_vs_DNS_ESP_SRF else (MOL_ESP_SRF, "mol_map_id")
        pairs = select(trial.id, DNS_ESP_SRF.id, DNS_ESP_SRF.surface_id).join(
            DNS_ESP_SRF, DNS_ESP_SRF.surface_id == trial.surface_id
        )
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
        candidates = crossing_parents(session, model, options.get("code_tag"), method=options.get("method"),
                                      cross_grids=cross_grids)
        # The method selects KLD parents and is not part of the KLD job identity.
        if model is KLD:
            options.pop("method", None)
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
        return match, None

    # A producer or setup tag alone does not require another calculation.
    inputs = {k: v for k, v in identity.items() if k not in {"code_tag", "setup_tag"}}
    prior = session.exec(select(model).filter_by(**inputs).order_by(model.id)).first()
    if prior is None:
        return None, None

    # Count the reused job once even if both tags changed.
    changes = [tag_change(name, getattr(prior, name), identity[name])
               for name in ("code_tag", "setup_tag")
               if name in identity and getattr(prior, name) != identity[name]]
    return prior, ", ".join(changes)


def resolved_inputs(session, model, records):
    """Validate the inputs and expand any cumulative ESP requests."""
    for record, _ in records:
        if not isinstance(record, dict):
            raise ValueError("Each record must be an object")
        inputs = surface_job_inputs(session, model, record)

        # Expand a default ESP job once per available cumulative rank.
        if model not in (DMP_ESP_SRF, MOL_ESP_SRF) or record.keys() & {"rank_mask", "ranks"}:
            yield inputs
            continue

        available = inputs["rank_mask"]
        for rank in range(available.bit_length()):
            if available & (1 << rank):
                yield {**inputs, "rank_mask": available & ((1 << (rank + 1)) - 1)}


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


def populate_records(tracker, model, records, force=False, *, prepared_key=None, kld_code_tag=None, **defaults):
    # Acquire the SQLite write lock before checking for existing jobs.
    if not defaults and prepared_key is None and (not isinstance(records, list) or not records):
        raise HTTPException(422, "Provide a nonempty list of records")
    session = tracker.session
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
                match, variant = job_already_present(session, model, row, key, force)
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

            # Include reused fits so repeating population can backfill missing KLD rows.
            if model is ElectrostaticPartitioning and kld_code_tag and row.family == PartitionFamily.STOCKHOLDER:
                fit = match or row
                fits[fit.id] = fit

        # Queue at most one KLD per fit, including repeated inputs in this request.
        kld_created = queue_fit_klds(session, fits, kld_code_tag, force) if fits else 0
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
    if kld_code_tag:
        message += f" Queued {kld_created} KLD entries."
    if variants:
        message += f" Omitted {sum(variants.values())} new variants of the reused entries."
        for change, count in sorted(variants.items()):
            message += f"\n  {count} with {change}"
        message += "\nUse --force to create the requested variants."
    tracker.messanger.add_message(message)
    return tracker
