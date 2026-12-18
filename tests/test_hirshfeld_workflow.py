"""Run the H2 Hirshfeld workflow against an isolated QCP API server."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import argparse
import json
import math
from pathlib import Path
import sqlite3
from tempfile import mkdtemp

import pytest
import requests
import yaml
import numpy as np
from qcp_objects.convention.multipolar_ordering import CartesianComponentOrder
from qcp_objects.objects.isa import Stockholder_Partitioning
from orm_import.database_declaration import ElectrostaticPartitioning
from orm_import.qcAPI_database import RecordStatus
from run_routines.part.run_partitioning import HORTON_MANIFESTS
from server_external.client.util import get_python_exc_and_script
from util.code_version import executable_version
from util.config import load_worker_config
from workflow_utils import (
    ROOT, H2_MBIS_KLD, MOLPOL_INPUT, check_completed_run, get_record, open_run_archive, require_workers,
    populate_h2_geometry, populate_water_geometry, populate_wave_function, run_cli, version_only_worker, worker_environment, workflow_server,
)


def compute_wave_function(address, config, wave_function_id):
    scratch = str(config.parent / "scratch")
    run_cli(config, "client", "Wave_Function", "--target_dir", scratch, "--test")

    wave_function = get_record(address, "Wave_Function", wave_function_id)
    assert wave_function["status"] == RecordStatus.succeeded, wave_function
    assert wave_function["energy"] is not None and math.isfinite(wave_function["energy"])
    fchk = requests.get(
        f"{address}/get_file/FCHK_File", params={"ids": wave_function_id}, timeout=10
    )
    fchk.raise_for_status()
    assert fchk.content, f"Missing FCHK contents for {wave_function_id}"

    # Verify the completed run archive includes the checkpoint and Psi4 output.
    check_completed_run(config, "Wave_Function")
    with open_run_archive(address, "Wave_Function", wave_function_id) as (bundle, storage_dir):
        assert bundle.getmember(f"{storage_dir}/results_for_database.json").isfile()
        assert any(member.isfile() and member.name.endswith(".psi4out") for member in bundle)
        checkpoint, = (member for member in bundle if member.isfile() and member.name.endswith(".fchk.xz"))
        assert bundle.extractfile(checkpoint).read() == fchk.content
    return fchk.content


def compute_partitioning(address, config, wave_function_id, checkpoint=None):
    table = ElectrostaticPartitioning.__name__
    run_cli(config, "populate", table, "--method", "MBIS")
    partitioning = get_record(address, table)
    assert partitioning["wave_function_id"] == wave_function_id
    assert partitioning["method"] == "MBIS"

    scratch = str(config.parent / "scratch")
    property_tag = "part" if checkpoint is not None else "part_nokld"
    retained = ("--keep-workdir",) if checkpoint is not None else ()
    run_cli(config, "client", property_tag, "--method", "MBIS", "--target_dir", scratch, "--test", *retained)
    result = get_record(address, table, partitioning["id"])
    assert result["status"] == RecordStatus.succeeded, result
    if "KLD" in ElectrostaticPartitioning.model_fields:
        assert result["KLD"] is not None and math.isfinite(result["KLD"]), result

    # Check that the partitioning archive contains the fitted weights and run output.
    check_completed_run(config, table, keep_workdir=bool(retained))
    with open_run_archive(address, table, result["id"]) as (bundle, storage_dir):
        manifest = next(f"{storage_dir}/{name}" for name in HORTON_MANIFESTS
                        if f"{storage_dir}/{name}" in bundle.getnames())
        files = yaml.safe_load(bundle.extractfile(manifest))["files"]
        solution = files["solution"]
        for filename in ("results_for_database.json", solution, "horton.out", "horton.err"):
            assert bundle.getmember(f"{storage_dir}/{filename}").isfile()
        assert all("tmp.files" not in Path(member.name).parts for member in bundle)
        if checkpoint is not None:
            density_name = Path(files["density"]).name

    if checkpoint is not None:
        # Read the finished KLD result and its summary through the API.
        kld_table = "KLD"
        check_completed_run(config, kld_table, keep_workdir=True)
        stored = get_record(address, kld_table, partitioning_id=result["id"])
        assert stored["status"] == RecordStatus.succeeded
        run_summary = get_record(address, f"{kld_table}_Run_Summary", stored["id"])
        assert run_summary["id"] == stored["id"]
        assert "KLD reused the density checkpoint prepared by Horton." in run_summary["warnings"]

        # Keep generated files and omit the downloaded checkpoint.
        with open_run_archive(address, kld_table, stored["id"]) as (bundle, storage_dir):
            expected_files = {
                "results_for_database.json", "RESULTS_KLD.yaml", "KLD.yaml",
                "solution.json", "kld.out", "kld.err",
            }
            assert all(bundle.getmember(f"{storage_dir}/{name}").isfile() for name in expected_files)
            run_config = yaml.safe_load(bundle.extractfile(f"{storage_dir}/KLD.yaml"))
            checkpoint_name = run_config["wave_function"]
            assert Path(run_config["density_file"]).name == density_name
            fit = Stockholder_Partitioning(**json.load(bundle.extractfile(f"{storage_dir}/solution.json")))
            checkpoint_files = {checkpoint_name, f"{checkpoint_name}.gz", f"{checkpoint_name}.xz"}
            assert not {f"{storage_dir}/{name}" for name in checkpoint_files}.intersection(bundle.getnames())
            kld = yaml.safe_load(bundle.extractfile(f"{storage_dir}/RESULTS_KLD.yaml"))
            summary = json.load(bundle.extractfile(f"{storage_dir}/results_for_database.json"))

        # Compare the numerical result and timings with the worker's archived output.
        assert len(kld["kld_locals"]) == len(kld["kld_anisotropic"]) == 2
        assert math.isclose(kld["kld_global"], sum(kld["kld_locals"]), rel_tol=1e-9)
        assert "load_density_checkpoint" in kld["timings"] and "evaluate_density" not in kld["timings"]
        part_dir, = Path(scratch).glob(f"{table}_*_wid-*")
        kld_dir, = Path(scratch).glob("KLD_*_wid-*")
        assert not list((part_dir / "tmp.files").glob(f"{Path(density_name).stem}.*"))
        with np.load(kld_dir / run_config["density_file"], allow_pickle=False) as samples:
            active = samples["density"] > 0
            density = samples["density"][active]
            trial = fit.promolecule(samples["points"][active])
            expected = np.dot(samples["weights"][active], density * (np.log(density) - np.log(trial)))
        assert kld["kld_global"] == pytest.approx(expected, abs=1e-12)
        assert stored["KLD"] == summary["record"]["KLD"] == kld["kld_global"]
        assert stored["KLD_local"] == kld["kld_locals"]
        assert stored["KLD_local_aniso"] == kld["kld_anisotropic"]
        archived_summary = summary["sub_entries"][f"{kld_table}_Run_Summary"]
        assert archived_summary["id"] == stored["id"]
        assert archived_summary["timing_list"] == run_summary["timing_list"]
        assert json.loads(run_summary["timing_list"]) == kld["timings"]

        # Verify scientific code registration and reject conflicting metadata.
        with sqlite3.connect(config.parent / "hirshfeld.db") as database:
            rows = database.execute("SELECT code, tag, reported_version FROM code").fetchall()
            codes = {name: (tag, version) for name, tag, version in rows}
            horton, reported_version = executable_version(get_python_exc_and_script(str(config), "horton"))
            assert codes[horton] == (result["code_tag"], reported_version)
            density, version = executable_version(get_python_exc_and_script(str(config), "qcp_dens"))
            assert "run_psi4" in codes
            tag = stored["code_tag"]
            assert codes[density] == (tag, version)
            payload = {"code": density, "tag": tag, "reported_version": version}
            repeat = requests.post(f"{address}/populate/Code", json=payload, timeout=10)
            repeat.raise_for_status()
            assert repeat.json()["tag"] == tag
            conflict = requests.post(f"{address}/populate/Code",
                                     json={**payload, "reported_version": "different"}, timeout=10)
            assert conflict.status_code == 409

        # Reuse the same partitioning for a standalone run on a different grid.
        from orm_import.database_declaration import grid_setup
        grid = grid_setup(radial_points=grid_setup().radial_points + 1)
        response = requests.post(f"{address}/populate/grid_setup", json={"records": [grid.model_dump()]}, timeout=10)
        response.raise_for_status()
        run_cli(config, "populate", "kld")
        second = get_record(address, kld_table, partitioning_id=result["id"], grid_id=grid.grid_hash)
        assert second["id"] != stored["id"] and second["status"] == RecordStatus.pending
        run_cli(config, "client", "kld", "--record-id", str(second["id"]), "--target_dir", scratch)
        second = get_record(address, kld_table, second["id"])
        assert second["status"] == RecordStatus.succeeded
        assert second["KLD"] == pytest.approx(sum(second["KLD_local"]))
        # This independent dense grid resolves the continuous prolate-spheroidal reference.
        assert math.isclose(second["KLD"], H2_MBIS_KLD, rel_tol=1e-5)
        assert second["code_tag"] == stored["code_tag"]
        assert get_record(address, f"{kld_table}_Run_Summary", second["id"])["timing_list"]
        with open_run_archive(address, kld_table, second["id"]) as (bundle, directory):
            assert bundle.getmember(f"{directory}/RESULTS_KLD.yaml").isfile()
    else:
        response = requests.get(f"{address}/get/KLD", params={"ids": "all"}, timeout=10)
        response.raise_for_status()
        assert json.loads(response.json()["json"])["record"] == []
    weights = get_record(address, "ISA_Weights", result["id"])
    assert weights["types_of_sites"].split() == ["H", "H"]

    # Match each stored site to its hydrogen nucleus in the wave function's coordinate frame.
    moments = get_record(address, "Distributed_Multipoles", result["id"])
    wfn = get_record(address, "Wave_Function", wave_function_id)
    conformation = get_record(address, "Conformation", wfn["conformation_id"])
    coordinates = [float(value) for value in conformation["coordinates"].split()]
    assert moments["site_types"] == ["H", "H"]
    assert moments["site_length_units"] == moments["length_units"] == "BOHR"
    assert len(moments["site_coordinates"]) == 2
    for i, site in enumerate(moments["site_coordinates"]):
        assert site == pytest.approx(coordinates[3*i:3*i+3], abs=1e-7, rel=0)

    # Each spherical rank l contributes 2l+1 coefficients per site.
    assert moments["representation"] == "SPHERICAL"
    assert moments["convention"] == "Stone" and moments["traceless"]
    width = sum(2 * rank + 1 for rank in moments["ranks"])
    assert [len(site) for site in json.loads(moments["multipoles"])] == [width, width]

    moment_file = requests.get(
        f"{address}/get_file/MOM_File", params={"ids": result["id"]}, timeout=10
    )
    moment_file.raise_for_status()
    assert moment_file.content, f"Missing moment file contents for {result['id']}"


def check_kld_population(address, config, wave_function_id):
    from sqlmodel import Session, create_engine, select
    from orm_import.database_declaration import (
        FCHK_File, ISA_Weights, KLD, grid_setup,
    )

    engine = create_engine(f"sqlite:///{config.parent / 'hirshfeld.db'}")
    # Register the partitioning producer used by the queue fixture.
    response = requests.post(f"{address}/populate/Code", json={"code": "fixture", "reported_version": "v1"}, timeout=10)
    response.raise_for_status()
    tag = response.json()["tag"]

    def snapshot():
        with Session(engine) as session:
            return {(row.partitioning_id, row.grid_id): row.model_dump()
                    for row in session.exec(select(KLD))}

    with Session(engine) as session:
        parts = [ElectrostaticPartitioning(method=method, settings={"basis": basis} if basis else {}, wave_function_id=wave_function_id, code_tag=tag)
                 for method, basis in [("MBIS", None), ("LISA", "gbasis0"), ("LISA", "set2-11-ravqz")]]
        session.add_all(parts)
        session.add(ElectrostaticPartitioning(method="GDMA", wave_function_id=wave_function_id, code_tag=tag))
        session.flush()
        part_ids = [part.id for part in parts]
        session.commit()

    # Automatic selection skips pending jobs. Once completed with weights, each becomes eligible.
    run_cli(config, "populate", "kld")
    assert not snapshot()
    weights = [
        ISA_Weights(
            id=part_id,
            coordinates_of_sites="0 0 0 0 0 0",
            types_of_sites="H H",
            functions_per_site="1 1",
            decay_factors="1 1",
            decay_orders="1 1",
            normalizations="1 1",
            coefficients="1 1",
            initial_coefficients=None,
        )
        for part_id in part_ids
    ]
    fchk = FCHK_File(
        id=wave_function_id,
        hostname="test",
        path_to_container="/tmp",
        path_in_container="/tmp/test.fchk",
        file_name="test.fchk",
    )
    with Session(engine) as session:
        for key in part_ids:
            session.get(ElectrostaticPartitioning, key).status = RecordStatus.succeeded
        session.add_all([*weights, fchk])
        session.commit()

    run_cli(config, "populate", "kld")
    default_grid = grid_setup()
    initial = snapshot()
    assert set(initial) == {(part_id, default_grid.grid_hash) for part_id in part_ids}
    assert all(row["status"] == RecordStatus.pending for row in initial.values())
    with Session(engine) as session:
        assert session.get(grid_setup, default_grid.grid_hash) is not None

    grids = [grid_setup(radial_points=n) for n in (100, 200, 300)]
    hashes = [grid.grid_hash for grid in grids]
    with Session(engine) as session:
        session.add_all(grids[:2])
        session.commit()
    run_cli(config, "populate", "kld")
    first = snapshot()
    expected_grids = [default_grid.grid_hash, *hashes[:2]]
    assert set(first) == {(part_id, grid_hash)
                          for part_id in part_ids for grid_hash in expected_grids}
    assert all(row["status"] == RecordStatus.pending
               for key, row in first.items() if key[1] in hashes[:2])

    with Session(engine) as session:
        completed = session.exec(select(KLD).filter_by(partitioning_id=part_ids[0], grid_id=hashes[0])).one()
        completed.status = RecordStatus.succeeded
        completed.KLD = 0.25
        session.commit()
    before = snapshot()
    run_cli(config, "populate", "kld")
    assert snapshot() == before
    with Session(engine) as session:
        session.add(grids[2])
        session.commit()
    run_cli(config, "populate", "kld")
    after = snapshot()
    assert {key: after[key] for key in before} == before
    assert after.keys() - before.keys() == {(p, hashes[2]) for p in part_ids}
    assert all(after[p, hashes[2]]["status"] == RecordStatus.pending for p in part_ids)

    # Probe once. Three partitioning records on four grids give 12 jobs.
    # One job succeeded, so the probe should report 1/12 processed.
    output = run_cli(config, "probe_server", "KLD", "--refresh", "0")
    assert f" 1/{len(after)} " in output

    # Fetch the completed grid for a partitioning that has several KLD records.
    completed = get_record(address, "KLD", partitioning_id=part_ids[0], grid_id=hashes[0])
    assert completed["grid_id"] == hashes[0]
    assert completed["status"] == RecordStatus.succeeded

    # Two simultaneous requests target the same pending ID while other jobs remain queued.
    target = after[part_ids[-1], hashes[-1]]["id"]
    url = f"{address}/get_next/KLD"
    params = {"for_production": True, "record_id": target}
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=10)
        return requests.get(url, params=params, timeout=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim) for _ in range(2)]
        responses = [future.result() for future in futures]
    assert sorted(response.status_code for response in responses) == [200, 204]
    job = next(response.json() for response in responses if response.status_code == 200)
    assert job["record"]["id"] == target
    assert requests.get(url, params=params, timeout=10).status_code == 204
    assert [row["id"] for row in snapshot().values() if row["status"] == RecordStatus.running] == [target]
    assert job["record_type"] == "KLD"
    sub_entries = job["sub_entries"]
    assert {
        ElectrostaticPartitioning.__name__, "ISA_Weights", "Wave_Function", "FCHK_File", "grid_setup",
    } <= sub_entries.keys()
    assert sub_entries[ElectrostaticPartitioning.__name__]["id"] == job["record"]["partitioning_id"]
    assert sub_entries["ISA_Weights"]["id"] == job["record"]["partitioning_id"]
    assert sub_entries["Wave_Function"]["id"] == wave_function_id
    assert sub_entries["FCHK_File"]["id"] == wave_function_id
    assert sub_entries["grid_setup"]["grid_hash"] == job["record"]["grid_id"]

    # An exact retry cannot claim the completed job or consume another pending one.
    from server_external.client.main import claim_followup_kld
    from server_external.client.registry import ChainRegistry
    command = get_python_exc_and_script(str(config), "qcp_dens")
    registry = ChainRegistry(address, config.parent / "scratch", commands={"qcp_dens": command})
    with Session(engine) as session:
        part = session.get(ElectrostaticPartitioning, part_ids[0])
        completed_grid = session.get(grid_setup, hashes[0])
    assert claim_followup_kld(registry, part, completed_grid) is None
    before = snapshot()
    assert before[part_ids[0], hashes[0]]["id"] == completed["id"]

    # A pending job for another producer is omitted until population is explicitly forced.
    variant_grid = grid_setup(radial_points=150)
    for table, record in (("grid_setup", variant_grid.model_dump()),
                          ("KLD", {"partitioning_id": part.id, "grid_id": variant_grid.grid_hash,
                                               "code_tag": tag})):
        response = requests.post(f"{address}/populate/{table}", json={"records": [record]}, timeout=10)
        response.raise_for_status()
    before = snapshot()
    assert claim_followup_kld(registry, part, variant_grid) is None
    assert snapshot() == before


def test_populate_geometry_in_shared_database(tmp_path):
    # Check that a second molecule resolves to its own row in the same database.
    with workflow_server(tmp_path) as (address, config):
        h2_id = populate_h2_geometry(address, config)
        record = populate_water_geometry(address, config)
        assert record["id"] != h2_id
        assert record["elements"].split() == ["O", "H", "H"]


def test_h2_populates_missing_kld_jobs(tmp_path):
    # Exercise the CLI and database without running a scientific worker.
    with workflow_server(tmp_path, version_only_worker(tmp_path, "qcp_dens")) as (address, config):
        conformation_id = populate_h2_geometry(address, config)
        wave_function_id = populate_wave_function(address, config, conformation_id)
        check_kld_population(address, config, wave_function_id)


def check_psi4_summary(address, table, record_id):
    # Compare stored measurements and warnings against the producing worker's archive.
    summary = get_record(address, f"{table}_Run_Summary", record_id)
    with open_run_archive(address, table, record_id) as (bundle, directory):
        storage, = (item for item in bundle if item.name.startswith(f"{directory}/STORAGE_")
                    and item.name.endswith(".yaml"))
        report = yaml.safe_load(bundle.extractfile(storage))
        usage = report["about_the_run"]["resource_usage"]
        payload = json.load(bundle.extractfile(f"{directory}/results_for_database.json"))
    assert summary["production_time"] == pytest.approx(usage["real_time"])
    for mode in ("idle", "serial", "parallel"):
        assert summary[f"frac_{mode}"] == pytest.approx(usage["time_ratios"][mode])
    assert (summary["warnings"] or "") == "\n".join(payload["run_info"]["warnings"])
    return report


@pytest.mark.extended
def test_standalone_wave_function_summary(tmp_path, worker_environment):
    # Run a single point independently of any downstream partitioning jobs.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        geometry_id = populate_h2_geometry(address, config)
        job_id = populate_wave_function(address, config, geometry_id)
        compute_wave_function(address, config, job_id)
        report = check_psi4_summary(address, "Wave_Function", job_id)

        # Read back the density moments and verify their provenance and origin.
        row = get_record(address, "Molecular_Multipoles", wfn_id=job_id, evaluated_through="density")
        assert row["side_result_from"] == f"Wave_Function%{job_id}"
        assert row["expansion_center_type"] == "CONC"
        assert row["traceless"] is False
        results = report["results"]
        assert row["expansion_center"] == pytest.approx(results["properties"]["expansion_center"])

        # Compare each stored Cartesian component with its label in the worker report.
        components = results["MolMoms_from_dens"]
        assert row["ranks"] == sorted({len(label) for label in components})
        assert 1 in row["ranks"]
        order = CartesianComponentOrder.LOWER_TRIANGULAR
        expected = [components[label] for rank in row["ranks"] for label in order.labels(rank)]
        assert row["multipoles"] == pytest.approx(expected)


@pytest.mark.extended
def test_h2_surface_and_potential_maps(tmp_path, worker_environment):
    from qcp_orm.linked_tables import linked_tables as models
    from util.code_version import populate_code_tag
    import numpy as np

    if not {"qcp_dens", "horton", "run_psi4"} <= worker_environment.keys():
        pytest.skip("Configure qcp_dens, horton and run_psi4 for the surface workflow")
    with workflow_server(tmp_path, worker_environment) as (address, config):
        # Produce both checkpoint and MOM file through independent client jobs.
        geometry_id = populate_h2_geometry(address, config)
        wfn = populate_wave_function(address, config, geometry_id)
        compute_wave_function(address, config, wfn)
        compute_partitioning(address, config, wfn)
        part = get_record(address, ElectrostaticPartitioning.__name__)

        def populate(table, fields):
            response = requests.post(f"{address}/populate/{table}", json={"records": [fields]}, timeout=10)
            response.raise_for_status()
            return response.json()

        def run(table, worker, **fields):
            command = get_python_exc_and_script(str(config), worker)
            fields["code_tag"] = populate_code_tag(address, command)
            job_id, = populate(table, fields)["ids"]["succeeded"]
            run_cli(config, "client", table, "--record-id", str(job_id),
                    "--target_dir", str(tmp_path / "scratch"), "--test")
            row = get_record(address, table, job_id)
            assert row["status"] == RecordStatus.succeeded and row["code_tag"] == fields["code_tag"]
            with open_run_archive(address, table, job_id) as (archive, directory):
                assert archive.getmember(f"{directory}/results_for_database.json").isfile()
            return row

        from workflow_utils import download as download_file

        def download(table, key):
            return json.loads(download_file(address, table, key))

        # Store the contour settings directly on the surface and distinguish refinements.
        assert get_record(address, "Surface_Method")["name"] == "marching_cubes"
        fields = dict(wave_function_id=wfn, spacing=0.6, relative_refinement_prc=1.0)
        surf = run("ISD_SRF", "iso_density_surface", **fields)
        assert surf["dens_eval"] == "analytic" and surf["grid_id"] is None
        with open_run_archive(address, "ISD_SRF", surf["id"]) as (archive, directory):
            config_file, = [name for name in archive.getnames() if name.endswith(("ISODENS_SURF.yaml", "ISODENS_SURF.yml"))]
            inputs = yaml.safe_load(archive.extractfile(config_file))
        assert inputs["job_targets"]["refinement_tol_perc"] == surf["relative_refinement_prc"] == 1.0
        fields["code_tag"] = surf["code_tag"]
        assert populate("ISD_SRF", fields)["ids"]["omitted"] == [surf["id"]]
        other, = populate("ISD_SRF", {**fields, "relative_refinement_prc": 0.5})["ids"]["succeeded"]
        assert other != surf["id"]
        requests.post(f"{address}/clean_double/ISD_SRF", params={"force": True}, timeout=10).raise_for_status()
        assert get_record(address, "ISD_SRF", other)["setup_id"] != surf["setup_id"]
        mesh = download("ISD_SRF_File", surf["id"])
        assert len(mesh["vertices"]) == surf["num_vertices"] > 0
        assert len(mesh["faces"]) == surf["num_faces"] > 0
        assert surf["spacing"] == pytest.approx(0.6)

        # Evaluate both potentials on this mesh and compare the signed difference.
        grid = models.grid_setup(radial_points=399)
        populate("grid_setup", grid.model_dump(mode="json"))
        rho = run("DNS_ESP_SRF", "density_esp", wave_function_id=wfn, grid_id=grid.grid_hash, surface_id=surf["id"])
        dmp = run("DMP_ESP_SRF", "multipolar_esp", partitioning_id=part["id"], rank_mask=7, surface_id=surf["id"])
        diff = run("DMP_vs_DNS_ESP_SRF", "esp_comparison", dmp_map_id=dmp["id"], rho_map_id=rho["id"], surface_id=surf["id"])
        values = []
        for row, file_table, stats_table in (
            (rho, "DNS_ESP_SRF_File", "DNS_ESP_SRF_Stats"),
            (dmp, "DMP_ESP_SRF_File", "DMP_ESP_SRF_Stats"),
            (diff, "DMP_vs_DNS_ESP_SRF_File", "DMP_vs_DNS_ESP_SRF_Stats"),
        ):
            data = download(file_table, row["id"])
            assert data["grid_points_sha256"] == mesh["grid_points_sha256"]
            assert data["triangles_sha256"] == mesh["triangles_sha256"]
            scalar = np.asarray(data.get("scalars", data.get("surface_values")))
            assert scalar.shape == (surf["num_vertices"],) and np.isfinite(scalar).all()
            stats = get_record(address, stats_table, row["id"])
            assert [stats[k] for k in ("min", "mean", "max")] == pytest.approx([scalar.min(), np.average(scalar, weights=mesh["_weights"][mesh["weight_type"]]), scalar.max()])
            values.append(scalar)
        np.testing.assert_allclose(values[2], values[1] - values[0], atol=1e-8, rtol=1e-6)


        # Exercise both molecular sources at the nuclear centre and an explicitly displaced centre.
        from workflow_utils import map_values
        psi4 = get_record(address, "Molecular_Multipoles", wfn_id=wfn, evaluated_through="density")
        expected = [("DNS_ESP_SRF", rho["id"], values[0]), ("DMP_ESP_SRF", dmp["id"], values[1]),
                    ("DMP_vs_DNS_ESP_SRF", diff["id"], values[2])]
        for source in ({"molecular_multipoles_id": psi4["id"]}, {"distributed_multipoles_id": part["id"]}):
            for center in ({}, {"center_x": 0.4, "center_y": 0., "center_z": 0.}):
                fields = dict(surface_id=surf["id"], rank_mask=7, **source, **center)
                mol = run("MOL_ESP_SRF", "molecular_esp", **fields)
                explicit = {"expansion_center": mol["expansion_center"]}
                repeat = populate("MOL_ESP_SRF", {**source, "surface_id": surf["id"], "rank_mask": 7, **explicit, "code_tag": mol["code_tag"]})
                assert repeat["ids"]["omitted"] == [mol["id"]]
                comparison = run("MOL_vs_DNS_ESP_SRF", "esp_comparison", mol_map_id=mol["id"],
                                 rho_map_id=rho["id"], surface_id=surf["id"])
                potential = map_values(address, "MOL_ESP_SRF_File", mol["id"], mesh)
                error = map_values(address, "MOL_vs_DNS_ESP_SRF_File", comparison["id"], mesh)
                np.testing.assert_allclose(error, potential - values[0], atol=1e-8)
                expected.extend([("MOL_ESP_SRF", mol["id"], potential),
                                 ("MOL_vs_DNS_ESP_SRF", comparison["id"], error)])

        # Rerun these exact jobs together in the isolated database and compare the persisted outputs.
        stages = ["DNS_ESP_SRF", "DMP_ESP_SRF", "MOL_ESP_SRF", "DMP_vs_DNS_ESP_SRF", "MOL_vs_DNS_ESP_SRF"]
        for stage in stages:
            requests.post(f"{address}/reset/{stage}", params={"force": True}, timeout=10).raise_for_status()
        run_cli(config, "client", *stages, "kld", "--record-id", str(rho["id"]), "--target_dir", str(tmp_path / "scratch"),
                "--test", "--delay", "0.2")
        # KLD must replay the same nondefault quadrature and density sampled by this ESP.
        kld = get_record(address, "KLD", partitioning_id=part["id"], grid_id=grid.grid_hash)
        assert kld["status"] == RecordStatus.succeeded and np.isfinite(kld["KLD"])
        with open_run_archive(address, "KLD", kld["id"]) as (archive, directory):
            report = yaml.safe_load(archive.extractfile(f"{directory}/RESULTS_KLD.yaml"))
        assert "load_density_checkpoint" in report["timings"]

        # A second invocation against the completed lead must reuse the same maps.
        run_cli(config, "client", *stages, "kld", "--record-id", str(rho["id"]), "--target_dir", str(tmp_path / "scratch"),
                "--test", "--delay", "0.2")
        for table, key, reference in expected:
            assert get_record(address, table, key)["status"] == RecordStatus.succeeded
            result = map_values(address, table + "_File", key, mesh)
            np.testing.assert_allclose(result, reference, atol=1e-8)

        # Submit each example's parent selectors through HTTP and verify repeat population.
        from server_external.populate.examples import population_example
        from workflow_utils import get_records
        for model in (models.ISD_SRF, models.ElectrostaticPartitioning, models.KLD,
                      models.DNS_ESP_SRF, models.DMP_ESP_SRF, models.MOL_ESP_SRF,
                      models.DMP_vs_DNS_ESP_SRF, models.MOL_vs_DNS_ESP_SRF, models.Distributed_Polarisabilities):
            fields, = yaml.safe_load(population_example(model))["records"]
            if model is not models.Distributed_Polarisabilities:
                fields["code_tag"] = surf["code_tag"]
            if model is models.DMP_ESP_SRF:
                fields.update(surface_id=[surf["id"], other], partitioning_id=[part["id"]])
            first = populate(model.__name__, fields)["ids"]
            again = populate(model.__name__, fields)["ids"]
            assert first["succeeded"] or first["omitted"]
            assert not again["succeeded"]
            if model is models.DMP_ESP_SRF:
                assert all(row["surface_id"] == surf["id"] for row in get_records(address, model.__name__))
                assert not any(populate(model.__name__, {**fields, "partitioning_id": []})["ids"].values())

        # Add the remaining table families to the same database before verifying cascades.
        from workflow_utils import complete_cascade_fixture
        complete_cascade_fixture(address, config, wfn)
        # Exercise each public delete route independently before deleting one selected surface.
        from workflow_utils import verify_table_cascades
        verify_table_cascades(tmp_path / "cascade-cases", tmp_path / "hirshfeld.db")

        # Preview deletion on every public table, then cascade only the selected surface.
        from orm_import.utils import object_mapper
        # Outputs and schema-owned rows have their own producers. Direct population reports this explicitly.
        input_tables = {models.Code, models.Group, models.Compound, models.Conformation, models.Wave_Function,
                        models.Molecular_Polarizability, models.Distributed_Polarisabilities,
                        models.grid_setup}
        for model in set(object_mapper.values()):
            if not hasattr(model, "job_key") and model not in input_tables:
                response = requests.post(f"{address}/populate/{model.__name__}", json={"records": [{}]}, timeout=10)
                assert response.status_code == 422, (model.__name__, response.text)
            preview = requests.post(f"{address}/delete/{model.__name__}", timeout=10)
            assert preview.ok, (model.__name__, preview.text)
        delete = requests.post(f"{address}/delete/ISD_SRF",
                               params={"force": True, "filters": f"id--{surf['id']}"}, timeout=10)
        delete.raise_for_status()
        for table, key, _ in expected:
            assert get_records(address, table, key) == []
        assert get_record(address, "ISD_SRF", other)["id"] == other
        assert get_record(address, "KLD", kld["id"])["status"] == RecordStatus.succeeded


@pytest.mark.extended
def test_water_gdma_from_stored_checkpoint(tmp_path, worker_environment):
    from qcp_objects.objects.properties import DistributedMultipoleMoments, geometry
    import lzma

    if "camcasp" not in worker_environment:
        pytest.skip("Configure camcasp to run GDMA")
    table = ElectrostaticPartitioning.__name__
    with workflow_server(tmp_path, worker_environment) as (address, config):
        # Seed water locally and run Psi4 independently to produce the stored checkpoint.
        water = {"inchikey": "XLYOFNOQVPJJNP-UHFFFAOYSA-N", "elements": ["O", "H", "H"],
                 "bonds": [{"aid1": 1, "aid2": i, "order": 1} for i in (2, 3)],
                 "charge": 0, "multiplicity": 1}
        requests.post(f"{address}/populate/Compound", json={"records": [water]}, timeout=10).raise_for_status()
        inputs = ROOT / "tests/supplementary_files/conformations/h2o.yaml"
        run_cli(config, "populate", "Conformation", "--files", str(inputs))
        wfn_id = populate_wave_function(address, config, get_record(address, "Conformation")["id"])
        checkpoint = tmp_path / "water.fchk"
        checkpoint.write_bytes(lzma.decompress(compute_wave_function(address, config, wfn_id)))

        # Request the partitioning/KLD chain to verify that GDMA ends after partitioning.
        run_cli(config, "populate", table, "--method", "GDMA")
        job = get_record(address, table)
        run_cli(config, "client", "part", "--record-id", str(job["id"]),
                "--target_dir", str(tmp_path / "scratch"), "--test")
        result = get_record(address, table, job["id"])
        assert result["status"] == RecordStatus.succeeded and result["family"] == "DMA"
        assert result["wave_function_id"] == wfn_id
        assert get_record(address, "Code", result["code_tag"])["code"] == "camcasp"

        # Compare the full rank-five distribution with the saved switch-3 punch file.
        response = requests.get(f"{address}/get_file/MOM_File", params={"ids": job["id"]}, timeout=10)
        response.raise_for_status()
        punch = tmp_path / "water.mom"
        punch.write_bytes(response.content)
        original = DistributedMultipoleMoments(str(punch))
        stored = get_record(address, "Distributed_Multipoles", job["id"])
        assert stored["representation"] == "SPHERICAL" and stored["convention"] == "Stone"
        assert stored["ranks"] == [0, 1, 2, 3, 4, 5]
        for site, packed in zip(original.spherical_moments, json.loads(stored["multipoles"]), strict=True):
            expected = [x for rank in stored["ranks"] for x in site[original.tag_to_rank[rank]]]
            assert len(packed) == 36
            assert packed == expected

        # Site types are supplied by the FCHK in the same coordinate frame as the MOM file.
        geom = geometry(str(checkpoint))
        geom.units.LENGTH = stored["site_length_units"]
        assert stored["site_types"] == geom.atom_types == ["O", "H", "H"]
        for coords, atom, site in zip(stored["site_coordinates"], geom.coordinates, original.atom_coordinates, strict=True):
            assert coords == pytest.approx(atom, abs=1e-7)
            assert coords == pytest.approx(site, abs=1e-7)

        # The archive retains the original MOM file and the summary reports no truncation.
        with open_run_archive(address, table, job["id"]) as (bundle, directory):
            assert bundle.extractfile(f"{directory}/dma/OUT/DMA_Z3_L5.mom").read() == punch.read_bytes()
        summary = get_record(address, f"{table}_Run_Summary", job["id"])
        assert "Distributed_Multipoles stores ranks 0–4" not in (summary["warnings"] or "")
        for child in ("ISA_Weights", "KLD"):
            response = requests.get(f"{address}/get/{child}", params={"ids": "all"}, timeout=10)
            response.raise_for_status()
            assert json.loads(response.json()["json"])["record"] == []


@pytest.mark.extended
def test_keep_workdir_retains_partitioning_and_kld_inputs(tmp_path, worker_environment):
    import lzma

    # This archive check runs the entire Psi4, Horton and KLD chain.
    require_workers(worker_environment, "run_psi4", "horton", "qcp_dens")
    with workflow_server(tmp_path, worker_environment) as (address, config):
        # Queue a two-job chain from an independently uploaded checkpoint.
        geometry_id = populate_h2_geometry(address, config)
        wfn_id = populate_wave_function(address, config, geometry_id)
        checkpoint = lzma.decompress(compute_wave_function(address, config, wfn_id))
        table = ElectrostaticPartitioning.__name__
        run_cli(config, "populate", table, "--method", "MBIS")
        scratch = config.parent / "scratch"
        run_cli(config, "client", "part", "--method", "MBIS", "--target_dir", str(scratch),
                "--test", "--keep-workdir")

        # Each job retains its checkpoint, inputs, and generated results after upload.
        part_dir, = scratch.glob(f"{table}_*_wid-*")
        kld_dir, = scratch.glob("KLD_*_wid-*")
        part_input, = part_dir.glob("*.fchk")
        kld_input = yaml.safe_load((kld_dir / "KLD.yaml").read_text())["wave_function"]
        assert part_input.read_bytes() == (kld_dir / kld_input).read_bytes() == checkpoint

        # Compare the retained results with their independently downloadable archives.
        manifest = next(part_dir / name for name in HORTON_MANIFESTS if (part_dir / name).is_file())
        solution = yaml.safe_load(manifest.read_text())["files"]["solution"]
        for model, directory, result_file, excluded in (
            (table, part_dir, solution, part_input.name),
            ("KLD", kld_dir, "RESULTS_KLD.yaml", kld_input),
        ):
            row = get_record(address, model)
            assert row["status"] == RecordStatus.succeeded
            with open_run_archive(address, model, row["id"]) as (archive, prefix):
                assert archive.extractfile(f"{prefix}/{result_file}").read() == (directory / result_file).read_bytes()
                assert f"{prefix}/{excluded}" not in archive.getnames()


@pytest.mark.extended
def test_failed_wave_function_stores_run_files(tmp_path, worker_environment):
    # An invalid basis makes the worker fail after preparing its input files.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        geometry_id = populate_h2_geometry(address, config)
        job_id = populate_wave_function(address, config, geometry_id, basis="nonexistent-basis")
        with pytest.raises(pytest.fail.Exception, match="client Wave_Function failed with exit code"):
            run_cli(config, "client", "Wave_Function", "--target_dir", str(tmp_path / "scratch"), "--test")

        # The client reports the failure after the server stores the diagnostic archive.
        record = get_record(address, "Wave_Function", job_id)
        assert record["status"] == RecordStatus.failed
        with open_run_archive(address, "Wave_Function", job_id) as (archive, directory):
            result = json.load(archive.extractfile(f"{directory}/results_for_database.json"))
            assert result["run_info"]["status_code"] == 0
        summary = get_record(address, "Wave_Function_Run_Summary", job_id)
        assert summary["errors"]
        assert (summary["warnings"] or "") == "\n".join(result["run_info"]["warnings"])


@pytest.mark.parametrize("with_kld", [False, True], ids=["partitioning-only", "with-kld"])
@pytest.mark.extended
def test_h2_computes_partitioning(tmp_path, worker_environment, with_kld):
    # A Psi4-only worker configuration can run molecular polarizability.
    if "horton" not in worker_environment:
        pytest.skip("The worker configuration does not include Horton")

    # Compute a checkpoint, then verify the selected partitioning workflow.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        conformation_id = populate_h2_geometry(address, config)
        wave_function_id = populate_wave_function(address, config, conformation_id)
        checkpoint = compute_wave_function(address, config, wave_function_id)
        compute_partitioning(address, config, wave_function_id, checkpoint if with_kld else None)


@pytest.mark.extended
def test_h2_computes_molecular_polarizability(tmp_path, worker_environment):
    # Populate a finite-field job for the small H2/STO-3G input.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        conformation_id = populate_h2_geometry(address, config)
        wave_function_id = populate_wave_function(address, config, conformation_id)
        table = "Molecular_Polarizability"
        run_cli(config, "populate", table, "--files", str(MOLPOL_INPUT))
        pending = get_record(address, table)
        assert pending["wfn_id"] == wave_function_id
        assert pending["status"] == RecordStatus.pending

        # Verify that the worker stores the expected H2 finite-field response.
        run_cli(config, "client", table, "--target_dir", str(tmp_path / "scratch"), "--test")
        result = get_record(address, table, pending["id"])
        assert result["status"] == RecordStatus.succeeded, result
        elements = json.loads(result["tensor_elements"])
        assert all(math.isfinite(value) for value in elements)
        assert max(elements) == pytest.approx(3.0663, rel=1e-3)

        # Check the completed run's files and retrieve its summary through the API.
        check_completed_run(config, table)
        with open_run_archive(address, table, result["id"]) as (bundle, storage_dir):
            assert bundle.getmember(f"{storage_dir}/results_for_database.json").isfile()
            assert any(member.isfile() and member.name.endswith(".psi4out") for member in bundle)
        summary = get_record(address, f"{table}_Run_Summary", result["id"])
        assert summary["id"] == result["id"]
        assert summary["total_time"] > 0
        check_psi4_summary(address, table, result["id"])

        # The checkpoint produced as a side result exposes the same physical archive.
        producer = get_record(address, f"{table}_Run_Files", result["id"])
        side = get_record(address, "Wave_Function_Run_Files", wave_function_id)
        for field in ("hostname", "path_to_container", "path_in_container", "file_name"):
            assert side[field] == producer[field]


def main():
    # Keep the standalone command for inspecting individual workflow stages.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Optional YAML with worker environments")
    parser.add_argument(
        "--through",
        choices=("geometry", "wave-function-record", "wave-function", "partitioning", "kld", "kld-population"),
        default="partitioning",
    )
    args = parser.parse_args()

    # Keep standalone output available for inspection after the server stops.
    scratch_root = ROOT / "tests" / "scratch"
    scratch_root.mkdir(exist_ok=True)
    work_dir = Path(mkdtemp(prefix="hirshfeld-run-", dir=scratch_root))

    # Load worker settings for the requested standalone run.
    environment = None
    if args.config is not None:
        environment = load_worker_config(str(args.config.resolve())).model_dump()["environment"]
    with workflow_server(work_dir, environment) as (address, config):
        conformation_id = populate_h2_geometry(address, config)
        if args.through == "geometry":
            return
        wave_function_id = populate_wave_function(address, config, conformation_id)
        if args.through == "wave-function-record":
            return
        if args.through == "kld-population":
            check_kld_population(address, config, wave_function_id)
            return
        checkpoint = compute_wave_function(address, config, wave_function_id)
        if args.through in {"partitioning", "kld"}:
            compute_partitioning(address, config, wave_function_id, checkpoint if args.through == "kld" else None)


if __name__ == "__main__":
    main()
