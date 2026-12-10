"""Run the H2 Hirshfeld workflow against an isolated QCP API server."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import argparse
from contextlib import contextmanager
import io
import json
import math
import os
from pathlib import Path
from shlex import join, quote
import socket
import sqlite3
import sys
import tarfile
from tempfile import mkdtemp

import pytest
import requests
import yaml
from qcp_objects.convention.multipolar_ordering import CartesianComponentOrder
from qcp_global_utils.shell_processes.execution import run_shell_command

from orm_import.database_declaration import ElectrostaticPartitioning
from orm_import.qcAPI_database import RecordStatus
from server_external.launch_server import start_server
from util.config import load_worker_config


ROOT = Path(__file__).resolve().parents[1]
H2_INPUT = ROOT / "tests" / "supplementary_files" / "conformations" / "h2.yaml"
H2_INCHIKEY = "UFHFLCQGNIYNRP-UHFFFAOYSA-N"
MOLPOL_INPUT = ROOT / "tests" / "supplementary_files" / "molpol" / "molpol_ff.yaml"


def run_cli(config, command, table, *args):
    # Run the checkout's CLI with the same Python as the test.
    source_paths = [str(ROOT / "src")]
    if pythonpath := os.environ.get("PYTHONPATH"):
        source_paths.append(pythonpath)
    argv = [
        "env", f"PYTHONPATH={os.pathsep.join(source_paths)}",
        sys.executable, str(ROOT / "bin" / "qcp_server.py"), command,
        "--config", str(config), "-p", table, *args,
    ]
    cmd = f"cd -- {quote(str(config.parent))} && {join(argv)}"
    result = run_shell_command(cmd, stdout_file=None, stderr_file=None, uncritical=True)
    print(result["stdout"], end="")
    print(result["stderr"], end="", file=sys.stderr)

    # Report intact output so CI annotations can show the worker's actual error.
    if result["returncode"] != 0:
        stdout_tail = "\n".join(result["stdout"].splitlines()[-25:])
        stderr_tail = "\n".join(result["stderr"].splitlines()[-40:])
        pytest.fail(
            f"{command} {table} failed with exit code {result['returncode']}\n"
            f"STDOUT:\n{stdout_tail}\nSTDERR:\n{stderr_tail}",
            pytrace=False,
        )
    return result["stdout"]


def get_record(address, table, record_id="all", **filters):
    params = {"ids": record_id, "filters": [f"{key}--{json.dumps(value)}" for key, value in filters.items()]}
    response = requests.get(f"{address}/get/{table}", params=params, timeout=10)
    response.raise_for_status()
    records = json.loads(response.json()["json"])["record"]
    assert len(records) == 1, f"Expected one {table} record for {record_id}, got {records}"
    return records[0]


def check_completed_run(config, table):
    # Probe the completed job and confirm its worker directory was removed.
    output = run_cli(config, "probe_server", table, "--refresh", "0")
    assert "[100.00%]" in output and "(r,f,w = 0,0," in output
    assert not list((config.parent / "scratch").glob(f"{table}_*_wid-*"))


@contextmanager
def open_run_archive(address, table, record_id, grid_hash=None):
    # Download the archive and check the enclosing directory is named for the job key.
    params = {"ids": record_id, "grid_hash": grid_hash}
    response = requests.get(f"{address}/get_file/{table}_Run_Files", params=params, timeout=10)
    response.raise_for_status()
    job_key = record_id if grid_hash is None else f"{record_id}_{grid_hash}"
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:xz") as bundle:
        storage_dir, = {name.split("/", 1)[0] for name in bundle.getnames()}
        assert storage_dir.startswith(f"{table}_{job_key}_WID-")
        assert storage_dir.endswith("_STORAGE")
        assert bundle.getmember(storage_dir).isdir()
        yield bundle, storage_dir


def populate_geometry(address, config):
    # Seed the known compound through the API to keep the XYZ test independent of PubChem.
    compound = {
        "inchikey": H2_INCHIKEY,
        "elements": ["H", "H"],
        "bonds": [{"aid1": 1, "aid2": 2, "order": 1}],
        "charge": 0,
        "multiplicity": 1,
    }
    response = requests.post(
        f"{address}/populate/Compound", json={"records": [compound]}, timeout=10
    )
    response.raise_for_status()
    run_cli(config, "populate", "Conformation", "--files", str(H2_INPUT))

    conformation = get_record(address, "Conformation")
    assert conformation["compound_id"] == H2_INCHIKEY
    assert conformation["elements"].split() == ["H", "H"]
    coordinates = [float(value) for value in conformation["coordinates"].split()]
    assert len(coordinates) == 6
    assert math.isclose(math.dist(coordinates[:3], coordinates[3:]), 1.3983973, rel_tol=1e-6)
    return conformation["id"]


def populate_wave_function(address, config, conformation_id, basis="sto-3g"):
    levels = config.parent / "levels.yaml"
    levels.write_text(
        yaml.safe_dump([{"method": "hf", "basis": basis, "protocol": {"type": "pk"}}])
    )
    run_cli(config, "populate", "Wave_Function", "--files", str(levels))
    wave_function = get_record(address, "Wave_Function")
    assert wave_function["conformation_id"] == conformation_id
    assert wave_function["method"] == "hf"
    assert wave_function["basis"] == basis
    assert wave_function["status"] == RecordStatus.pending
    return wave_function["id"]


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
    run_cli(config, "client", property_tag, "--method", "MBIS", "--target_dir", scratch, "--test")
    result = get_record(address, table, partitioning["id"])
    assert result["status"] == RecordStatus.succeeded, result
    if "KLD" in ElectrostaticPartitioning.model_fields:
        assert result["KLD"] is not None and math.isfinite(result["KLD"]), result

    # Check that the partitioning archive contains the fitted weights and run output.
    check_completed_run(config, table)
    with open_run_archive(address, table, result["id"]) as (bundle, storage_dir):
        for filename in ("results_for_database.json", "solution.json", "horton.out", "horton.err"):
            assert bundle.getmember(f"{storage_dir}/{filename}").isfile()

    if checkpoint is not None:
        # Read the finished KLD result and its summary through the API.
        kld_table = "KLD_calculation"
        check_completed_run(config, kld_table)
        stored = get_record(address, kld_table, partitioning_id=result["id"])
        assert stored["status"] == RecordStatus.succeeded
        run_summary = get_record(address, f"{kld_table}_Run_Summary", stored["id"])
        assert run_summary["id"] == stored["id"]

        # Keep generated files and omit the downloaded checkpoint.
        with open_run_archive(address, kld_table, stored["id"]) as (bundle, storage_dir):
            expected_files = {
                "results_for_database.json", "RESULTS_KLD.yaml", "KLD.yaml",
                "solution.json", "kld.out", "kld.err",
            }
            assert all(bundle.getmember(f"{storage_dir}/{name}").isfile() for name in expected_files)
            run_config = yaml.safe_load(bundle.extractfile(f"{storage_dir}/KLD.yaml"))
            checkpoint_name = run_config["wave_function"]
            checkpoint_files = {checkpoint_name, f"{checkpoint_name}.gz", f"{checkpoint_name}.xz"}
            assert not {f"{storage_dir}/{name}" for name in checkpoint_files}.intersection(bundle.getnames())
            kld = yaml.safe_load(bundle.extractfile(f"{storage_dir}/RESULTS_KLD.yaml"))
            summary = json.load(bundle.extractfile(f"{storage_dir}/results_for_database.json"))

        # Compare the numerical result and timings with the worker's archived output.
        assert len(kld["kld_locals"]) == len(kld["kld_anisotropic"]) == 2
        assert math.isclose(kld["kld_global"], sum(kld["kld_locals"]), rel_tol=1e-9)
        assert math.isclose(kld["kld_global"], 0.016701534, rel_tol=1e-5)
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
            assert {"run_psi4", "qcp_run_horton", "qcp_dens_exe"} <= codes.keys()
            tag, version = codes["qcp_dens_exe"]
            assert stored["code_tag"] == tag
            payload = {"code": "qcp_dens_exe", "tag": tag, "reported_version": version}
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
        assert second["code_tag"] == stored["code_tag"]
        assert get_record(address, f"{kld_table}_Run_Summary", second["id"])["timing_list"]
        with open_run_archive(address, kld_table, second["id"]) as (bundle, directory):
            assert bundle.getmember(f"{directory}/RESULTS_KLD.yaml").isfile()
    else:
        response = requests.get(f"{address}/get/KLD_calculation", params={"ids": "all"}, timeout=10)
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
        FCHK_File, ISA_Weights, KLD_calculation, grid_setup,
    )

    engine = create_engine(f"sqlite:///{config.parent / 'hirshfeld.db'}")
    # Register the partitioning producer used by the queue fixture.
    response = requests.post(f"{address}/populate/Code", json={"code": "fixture", "reported_version": "v1"}, timeout=10)
    response.raise_for_status()
    tag = response.json()["tag"]

    def snapshot():
        with Session(engine) as session:
            return {(row.partitioning_id, row.grid_id): row.model_dump()
                    for row in session.exec(select(KLD_calculation))}

    with Session(engine) as session:
        parts = [ElectrostaticPartitioning(method=method, settings={"basis": basis} if basis else {}, wave_function_id=wave_function_id, code_tag=tag)
                 for method, basis in [("MBIS", None), ("LISA", "gbasis0"), ("LISA", "set2-11-ravqz")]]
        session.add_all(parts)
        session.add(ElectrostaticPartitioning(method="GDMA", wave_function_id=wave_function_id, code_tag=tag))
        session.flush()
        part_ids = [part.id for part in parts]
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
        completed = session.exec(select(KLD_calculation).filter_by(partitioning_id=part_ids[0], grid_id=hashes[0])).one()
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
    output = run_cli(config, "probe_server", "KLD_calculation", "--refresh", "0")
    assert f" 1/{len(after)} " in output

    # Fetch the completed grid for a partitioning that has several KLD records.
    completed = get_record(address, "KLD_calculation", partitioning_id=part_ids[0], grid_id=hashes[0])
    assert completed["grid_id"] == hashes[0]
    assert completed["status"] == RecordStatus.succeeded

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
        session.add_all([*weights, fchk])
        session.commit()

    # Two simultaneous requests target the same pending ID while other jobs remain queued.
    target = after[part_ids[-1], hashes[-1]]["id"]
    url = f"{address}/get_next/KLD_calculation"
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
    assert job["record_type"] == "KLD_calculation"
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
    registry = ChainRegistry(address, config.parent / "scratch")
    with Session(engine) as session:
        part = session.get(ElectrostaticPartitioning, part_ids[0])
        completed_grid = session.get(grid_setup, hashes[0])
    assert claim_followup_kld(registry, str(config), part, completed_grid) is None
    before = snapshot()
    assert before[part_ids[0], hashes[0]]["id"] == completed["id"]

    # A pending job for another producer is omitted until population is explicitly forced.
    variant_grid = grid_setup(radial_points=150)
    for table, record in (("grid_setup", variant_grid.model_dump()),
                          ("KLD_calculation", {"partitioning_id": part.id, "grid_id": variant_grid.grid_hash,
                                               "code_tag": tag})):
        response = requests.post(f"{address}/populate/{table}", json={"records": [record]}, timeout=10)
        response.raise_for_status()
    before = snapshot()
    assert claim_followup_kld(registry, str(config), part, variant_grid) is None
    assert snapshot() == before


def version_only_worker(directory, worker):
    # Queue-only tests identify a producer without installing its scientific backend.
    script = directory / "fixture_producer.py"
    script.write_text("print('1.0')\n")
    return {worker: {"python_env": Path(sys.prefix).name, "script": str(script)}}


@contextmanager
def workflow_server(work_dir, environment=None):
    # Give each run its own database, storage, and loopback address.
    database = work_dir / "hirshfeld.db"
    (work_dir / "scratch").mkdir()
    (work_dir / "storage").mkdir()
    host = "127.0.0.1"
    with socket.socket() as listener:
        listener.bind((host, 0))
        port = listener.getsockname()[1]
    address = f"http://{host}:{port}"
    config = work_dir / "hirshfeld.yaml"
    config.write_text(yaml.safe_dump({
        "host": host,
        "port": port,
        "database_file": str(database),
        "storage_info": {"storage_root_directory": str(work_dir / "storage")},
        "environment": environment or {},
    }))

    print(f"Workflow database: {database}", flush=True)
    with start_server(str(config)):
        yield address, config


def test_h2_populates_missing_kld_jobs(tmp_path):
    # Exercise the CLI and database without running a scientific worker.
    with workflow_server(tmp_path, version_only_worker(tmp_path, "qcp_dens")) as (address, config):
        conformation_id = populate_geometry(address, config)
        wave_function_id = populate_wave_function(address, config, conformation_id)
        check_kld_population(address, config, wave_function_id)


@pytest.fixture
def worker_environment():
    # External scientific workers are optional for local pytest runs.
    worker_config_path = os.environ.get("QCPAPI_WORKER_CONFIG")
    if not worker_config_path:
        pytest.skip("Set QCPAPI_WORKER_CONFIG to run the scientific workers")
    return load_worker_config(str(Path(worker_config_path).resolve())).model_dump()["environment"]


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


def test_standalone_wave_function_summary(tmp_path, worker_environment):
    # Run a single point independently of any downstream partitioning jobs.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        geometry_id = populate_geometry(address, config)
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


def test_h2_surface_and_potential_maps(tmp_path, worker_environment):
    from qcp_orm.linked_tables import linked_tables as models
    from server_external.client.util import get_python_exc_and_script
    from util.code_version import populate_code_tag
    import numpy as np

    if not {"qcp_dens", "horton", "run_psi4"} <= worker_environment.keys():
        pytest.skip("Configure qcp_dens, horton and run_psi4 for the surface workflow")
    with workflow_server(tmp_path, worker_environment) as (address, config):
        # Produce both checkpoint and MOM file through independent client jobs.
        geometry_id = populate_geometry(address, config)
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

        def download(table, key):
            response = requests.get(f"{address}/get_file/{table}", params={"ids": key}, timeout=10)
            response.raise_for_status()
            return response.json()

        # Use a coarse mesh to exercise every vertex without a long scientific run.
        setup = models.Isosurface_Setup(spacing=0.6)
        populate("Isosurface_Setup", setup.model_dump(mode="json"))
        surf = run("IsoDens_Surface", "iso_density_surface", wave_function_id=wfn, setup_id=setup.setup_id)
        mesh = download("IsoDens_Surf_File", surf["id"])
        assert len(mesh["vertices"]) == surf["num_vertices"] > 0
        assert len(mesh["faces"]) == surf["num_faces"] > 0
        assert surf["achieved_spacing"] == pytest.approx(setup.spacing)

        # Evaluate both potentials on this mesh and compare the signed difference.
        grid = models.grid_setup()
        populate("grid_setup", grid.model_dump(mode="json"))
        rho = run("RHO_ESP_Map", "density_esp", wave_function_id=wfn, grid_id=grid.grid_hash, surface_id=surf["id"])
        dmp = run("DMP_ESP_Map", "multipolar_esp", partitioning_id=part["id"], rank_mask=7, surface_id=surf["id"])
        diff = run("DMP_vs_RHO_ESP_Map", "esp_comparison", dmp_map_id=dmp["id"], rho_map_id=rho["id"], surface_id=surf["id"])
        values = []
        for row, file_table, stats_table in (
            (rho, "RHO_MAP_File", "RHO_ESP_MAP_Stats"),
            (dmp, "DMP_MAP_File", "DMP_ESP_MAP_Stats"),
            (diff, "DMP_vs_RHO_MAP_File", "DMP_vs_RHO_MAP_Stats"),
        ):
            data = download(file_table, row["id"])
            np.testing.assert_allclose(data["vertices"], mesh["vertices"], atol=1e-8, rtol=0)
            scalar = np.asarray(data.get("scalars", data.get("surface_values")))
            assert scalar.shape == (surf["num_vertices"],) and np.isfinite(scalar).all()
            stats = get_record(address, stats_table, row["id"])
            assert [stats[k] for k in ("min", "avr", "max")] == pytest.approx([scalar.min(), scalar.mean(), scalar.max()])
            values.append(scalar)
        np.testing.assert_allclose(values[2], values[1] - values[0], atol=1e-8, rtol=1e-6)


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
        for child in ("ISA_Weights", "KLD_calculation"):
            response = requests.get(f"{address}/get/{child}", params={"ids": "all"}, timeout=10)
            response.raise_for_status()
            assert json.loads(response.json()["json"])["record"] == []


def test_keep_workdir_retains_partitioning_and_kld_inputs(tmp_path, worker_environment):
    import lzma

    with workflow_server(tmp_path, worker_environment) as (address, config):
        # Queue a two-job chain from an independently uploaded checkpoint.
        geometry_id = populate_geometry(address, config)
        wfn_id = populate_wave_function(address, config, geometry_id)
        checkpoint = lzma.decompress(compute_wave_function(address, config, wfn_id))
        table = ElectrostaticPartitioning.__name__
        run_cli(config, "populate", table, "--method", "MBIS")
        scratch = config.parent / "scratch"
        run_cli(config, "client", "part", "--method", "MBIS", "--target_dir", str(scratch),
                "--test", "--keep-workdir")

        # Each job retains its checkpoint, inputs, and generated results after upload.
        part_dir, = scratch.glob(f"{table}_*_wid-*")
        kld_dir, = scratch.glob("KLD_calculation_*_wid-*")
        part_input, = part_dir.glob("*.fchk")
        kld_input = yaml.safe_load((kld_dir / "KLD.yaml").read_text())["wave_function"]
        assert part_input.read_bytes() == (kld_dir / kld_input).read_bytes() == checkpoint

        # Compare the retained results with their independently downloadable archives.
        for model, directory, result_file, excluded in (
            (table, part_dir, "solution.json", part_input.name),
            ("KLD_calculation", kld_dir, "RESULTS_KLD.yaml", kld_input),
        ):
            row = get_record(address, model)
            assert row["status"] == RecordStatus.succeeded
            with open_run_archive(address, model, row["id"]) as (archive, prefix):
                assert archive.extractfile(f"{prefix}/{result_file}").read() == (directory / result_file).read_bytes()
                assert f"{prefix}/{excluded}" not in archive.getnames()


def test_failed_wave_function_stores_run_files(tmp_path, worker_environment):
    # An invalid basis makes the worker fail after preparing its input files.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        geometry_id = populate_geometry(address, config)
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
def test_h2_computes_partitioning(tmp_path, worker_environment, with_kld):
    # A Psi4-only worker configuration can run molecular polarizability.
    if "horton" not in worker_environment:
        pytest.skip("The worker configuration does not include Horton")

    # Compute a checkpoint, then verify the selected partitioning workflow.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        conformation_id = populate_geometry(address, config)
        wave_function_id = populate_wave_function(address, config, conformation_id)
        checkpoint = compute_wave_function(address, config, wave_function_id)
        compute_partitioning(address, config, wave_function_id, checkpoint if with_kld else None)


def test_h2_computes_molecular_polarizability(tmp_path, worker_environment):
    # Populate a finite-field job for the small H2/STO-3G input.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        conformation_id = populate_geometry(address, config)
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
        conformation_id = populate_geometry(address, config)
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
