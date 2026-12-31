"""DMP calculation population and independent native and recomputed ESP sources."""
from orm_import.qcAPI_database import RecordStatus
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine

from orm_import.database_declaration import (
    Code, Compound, Conformation, DMP_ESP_SRF, Distributed_Multipoles,
    ElectrostaticPartitioning, FCHK_File, ISA_Weights, ISD_SRF, Wave_Function, grid_setup,
)
from server_external.launch_server import app_setup
from util.config import qcAPI_storage_info


def test_dmp_sources(tmp_path):
    path = tmp_path / "jobs.db"
    app = app_setup(path, qcAPI_storage_info(storage_root_directory=str(tmp_path)))
    with TestClient(app) as client, Session(create_engine(f"sqlite:///{path}")) as db:
        # Seed a native stockholder fit and an ineligible DMA job.
        code = Code(code="fixture", reported_version="1")
        compound = Compound(inchikey="helium", elements=["He"], bonds=[])
        geom = Conformation(compound_id=compound.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
        wfn = Wave_Function(method="hf", basis="cc-pvdz", conformation_id=geom.id, code_tag=code.tag, status=RecordStatus.succeeded)
        grid = grid_setup(radial_points=20, angular_scheme="fixed", angular_points=50)
        cam = grid_setup.from_camcasp_grid(radial_points=20, angular_points=50)
        db.add_all([code, compound, geom, wfn, grid, cam])
        db.flush()
        surface = ISD_SRF(wave_function_id=wfn.id, code_tag=code.tag, status=RecordStatus.succeeded)
        part = ElectrostaticPartitioning(wave_function_id=wfn.id, method="BSISA", code_tag=code.tag,
                                         grid_id=cam.grid_hash, status=RecordStatus.succeeded)
        dma = ElectrostaticPartitioning(wave_function_id=wfn.id, method="GDMA", code_tag=code.tag,
                                        grid_id=cam.grid_hash, status=RecordStatus.succeeded)
        db.add_all([part, dma, surface, FCHK_File(id=wfn.id, file_name="he.fchk", size=1, size_unit="KB")])
        db.flush()
        weights = ISA_Weights(id=part.id, coordinates_of_sites="0 0 0", types_of_sites="He",
                              functions_per_site="1", decay_factors="1", decay_orders="2",
                              normalizations="1", coefficients="1")
        sites = dict(site_types=["He"], site_coordinates=[[0, 0, 0]], representation="SPHERICAL",
                     ranks=[0], multipoles="[[0.0]]")
        db.add_all([weights, Distributed_Multipoles(id=part.id, **sites)])
        db.commit()

        # Only the density grid and stockholder parent are eligible.
        url = "/populate/Distributed_Multipoles"
        reply = client.post(url, json={"code_tag": code.tag})
        assert reply.is_success, reply.text
        key, = reply.json()["ids"]["succeeded"]
        job = db.get(Distributed_Multipoles, key)
        assert (job.partitioning_id, job.wave_function_id, job.grid_id, job.max_rank) == (
            part.id, wfn.id, grid.grid_hash, 5)
        inputs = dict(partitioning_id=part.id, grid_id=grid.grid_hash, code_tag=code.tag)
        assert client.post(url, json={"records": [inputs]}).json()["ids"]["omitted"] == [key]
        for changes in (dict(partitioning_id=dma.id), dict(grid_id=cam.grid_hash), dict(max_rank=6)):
            assert client.post(url, json={"records": [{**inputs, **changes}]}).status_code == 422

        # Each map uses exactly one source even when all other inputs coincide.
        request = client.post(url, json={"records": [dict(inputs, max_rank=0)]})
        owner, = request.json()["ids"]["succeeded"]
        result = db.get(Distributed_Multipoles, owner)
        result.sqlmodel_update(dict(sites, status=RecordStatus.succeeded, convention="Stone"))
        db.commit()
        assert result.id > 0 and result.id != part.distributed_multipoles.id
        assert len(part.moment_sets) == 3 and part.distributed_multipoles.grid_id == cam.grid_hash
        maps = client.post("/populate/DMP_ESP_SRF", json={"code_tag": code.tag})
        assert maps.is_success, maps.text
        ids = maps.json()["ids"]["succeeded"]
        # Automatic maps prefer the two completed spherical sources. Request the
        # pending Cartesian job explicitly to exercise all six future cutoffs.
        assert len(ids) == 2
        requested = dict(surface_id=surface.id, distributed_multipoles_id=key, code_tag=code.tag)
        queued = client.post("/populate/DMP_ESP_SRF", json={"records": [requested]})
        assert queued.is_success, queued.text
        ids.extend(queued.json()["ids"]["succeeded"])
        rows = [db.get(DMP_ESP_SRF, i) for i in ids]
        waiting = [row for row in rows if row.distributed_multipoles_id == key]
        assert len(rows) == 3
        assert len(waiting) == 1 and waiting[0].rank_masks == (1, 3, 7, 15, 31, 63)
        assert all(row.status == RecordStatus.waiting_for_parent for row in waiting)
        assert {row.distributed_multipoles_id for row in rows if row.status == RecordStatus.pending} == {None, result.id}

        # A preset and its explicit hash must resolve to the same job for either worker.
        lisa = grid_setup.from_horton_grid({"radial": {"scheme": "treutler-ahlrichs", "points": 300},
                                            "angular": {"scheme": "pruned", "preset": "insane"}, "rotate": 37})
        assert lisa.grid_hash == "6ab4789d491c1bc9"
        for model in ("Distributed_Multipoles", "KLD"):
            preset = dict(inputs, partitioning_id="inherit_all", grid_id="lisa_default")
            endpoint = f"/populate/{model}"
            reply = client.post(endpoint, json={"records": [preset]})
            saved, = reply.json()["ids"]["succeeded"]
            explicit = dict(inputs, grid_id=lisa.grid_hash)
            assert client.post(endpoint, json={"records": [explicit]}).json()["ids"]["omitted"] == [saved]

        # BS-ISA inherits the workflow's density preset even with another density grid present.
        for options in ({}, {"grid_id": "inherit"}):
            request = dict(partitioning_id=part.id, code_tag=code.tag, **options)
            reply = client.post(url, json={"records": [request]})
            previous, = reply.json()["ids"]["omitted"]
            assert db.get(Distributed_Multipoles, previous).grid_id == lisa.grid_hash

        # Each Horton fit should select just its own grid across scalar, list and automatic selectors.
        db.refresh(weights)
        fits = []
        for grid_id in (grid.grid_hash, lisa.grid_hash):
            fit = ElectrostaticPartitioning(wave_function_id=wfn.id, method="LISA", code_tag=code.tag,
                                             grid_id=grid_id, status=RecordStatus.succeeded)
            db.add(fit)
            db.flush()
            db.add(ISA_Weights(**{**weights.model_dump(), "id": fit.id}))
            fits.append(fit)
        db.commit()

        request = dict(partitioning_id=[fit.id for fit in fits], code_tag=code.tag, max_rank=5)
        reply = client.post(url, json={"records": [request]})
        created = reply.json()["ids"]["succeeded"]
        jobs = [db.get(Distributed_Multipoles, key) for key in created]
        assert len(jobs) == 2
        assert {(job.partitioning_id, job.grid_id) for job in jobs} == {(fit.id, fit.grid_id) for fit in fits}

        # Repeating with explicit inheritance must reuse all three jobs.
        automatic = dict(request, partitioning_id="inherit_all", grid_id="inherit")
        reply = client.post(url, json={"records": [automatic]})
        assert sorted(reply.json()["ids"]["omitted"]) == sorted([previous, *created])
        assert not reply.json()["ids"]["succeeded"]
