"""Run the H2 Hirshfeld workflow against an isolated QCP API server."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier

import argparse
import json
import math
from pathlib import Path
from shutil import copy2, copytree
import sqlite3
from tempfile import mkdtemp

import pytest
import requests
import yaml
import numpy as np
from qcp_objects.objects.isa import Stockholder_Partitioning
from orm_import.database_declaration import ElectrostaticPartitioning
from orm_import.qcAPI_database import RecordStatus
from run_routines.part.run_partitioning import HORTON_MANIFESTS
from server_external.client.util import get_python_exc_and_script
from util.code_version import executable_version
from util.config import load_worker_config
from workflow_runs import quadrature_id
from workflow_utils import (
    native_moments,
    ROOT, check_completed_run, get_record, open_run_archive,
    populate_h2_geometry, populate_water_geometry, populate_wave_function, run_cli, run_grand_cli, version_only_worker, worker_environment, workflow_server,
)


def compute_wave_function(address, config, wave_function_id):
    scratch = str(config.parent / "scratch")
    run_cli(config, "client", "Wave_Function", "--scratch-dir", scratch, "--test")

    wave_function = get_record(address, "Wave_Function", wave_function_id)
    assert wave_function["status"] == RecordStatus.succeeded, wave_function
    assert wave_function["energy"] is not None and math.isfinite(wave_function["energy"])
    fchk = requests.get(
        f"{address}/get_file/FCHK_File", params={"ids": wave_function_id}, timeout=10
    )
    fchk.raise_for_status()
    assert fchk.content, f"Missing FCHK contents for {wave_function_id}"

    # The archive identifies the separately stored checkpoint without duplicating it.
    check_completed_run(config, "Wave_Function")
    with open_run_archive(address, "Wave_Function", wave_function_id) as (bundle, storage_dir):
        assert bundle.getmember(f"{storage_dir}/results_for_database.json").isfile()
        assert any(member.isfile() and member.name.endswith(".psi4out") for member in bundle)
        manifest = json.load(bundle.extractfile(f"{storage_dir}/results_for_database.json"))
        checkpoint = manifest["files_for_entries"]["FCHK_File"]
        assert checkpoint["id"] == wave_function_id
        assert checkpoint["size_unit"] == "B" and checkpoint["size"] == len(fchk.content)
        assert not any(member.name.endswith(".fchk.xz") for member in bundle)
    return fchk.content


def compute_partitioning(address, config, wave_function_id, checkpoint=None):
    table = ElectrostaticPartitioning.__name__
    # Exercise partitioning and joined KLD on the common lightweight grid.
    inputs = config.parent / "mbis.yaml"
    inputs.write_text(yaml.safe_dump({"records": [{"method": "MBIS", "wave_function_id": wave_function_id,
                                                  "grid_id": quadrature_id(address)}]}))
    run_cli(config, "populate", table, "--files", str(inputs))
    partitioning = get_record(address, table)
    assert partitioning["wave_function_id"] == wave_function_id
    assert partitioning["method"] == "mbis"

    scratch = str(config.parent / "scratch")
    property_tag = "part" if checkpoint is not None else "part_nokld"
    retained = ("--keep-workdir",) if checkpoint is not None else ()
    run_cli(config, "client", property_tag, "--method", "MBIS", "--scratch-dir", scratch, "--test", *retained)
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
            checkpoint_name = run_config["density_evaluation"]["wave_function"]
            assert Path(run_config["density_evaluation"]["density_file"]).name == density_name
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
        with np.load(kld_dir / run_config["density_evaluation"]["density_file"], allow_pickle=False) as samples:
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

        check_retained_inputs(address, Path(scratch), checkpoint)
    else:
        response = requests.get(f"{address}/get/KLD", params={"ids": "all"}, timeout=10)
        response.raise_for_status()
        # A fit-only client leaves the prepopulated evaluation available for a later worker.
        queued, = json.loads(response.json()["json"])["record"]
        assert queued["status"] == RecordStatus.pending and queued["partitioning_id"] == result["id"]
    weights = get_record(address, "ISA_Weights", result["id"])
    assert weights["types_of_sites"].split() == ["H", "H"]

    # Match each stored site to its hydrogen nucleus in the wave function's coordinate frame.
    moments = native_moments(address, result["id"])
    wfn = get_record(address, "Wave_Function", wave_function_id)
    conformation = get_record(address, "Conformation", wfn["conformation_id"])
    coordinates = [float(value) for value in conformation["coordinates"].split()]
    assert moments["site_types"] == ["H", "H"]
    assert moments["site_length_units"] == moments["length_units"] == "BOHR"
    assert len(moments["site_coordinates"]) == 2
    for i, site in enumerate(moments["site_coordinates"]):
        assert site == pytest.approx(coordinates[3*i:3*i+3], abs=1e-7, rel=0)

    # Preserve all symmetric Cartesian components, including their traces.
    assert moments["representation"] == "CARTESIAN"
    assert moments["convention"] == "lower_triangular" and not moments["traceless"]
    width = sum(math.comb(rank + 2, 2) for rank in moments["ranks"])
    assert [len(site) for site in json.loads(moments["multipoles"])] == [width, width]

    moment_file = requests.get(
        f"{address}/get_file/MOM_File", params={"ids": result["id"]}, timeout=10
    )
    moment_file.raise_for_status()
    assert moment_file.content, f"Missing moment file contents for {result['id']}"


def check_kld_population(address, config, wave_function_id):
    from sqlalchemy import event
    from sqlmodel import Session, create_engine, select
    from server_internal.dependencies import refresh_before_commit, track_changes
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

    # Population queues compatible parents before their weights are available.
    run_grand_cli(config, "populate", "kld")
    default_grid = grid_setup()
    waiting = snapshot()
    assert set(waiting) == {(part_id, default_grid.grid_hash) for part_id in part_ids}
    assert all(row["status"] == RecordStatus.waiting_for_parent for row in waiting.values())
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
        # Apply the same dependency cascade as a server-side upload.
        event.listen(session, "after_flush", track_changes)
        event.listen(session, "before_commit", refresh_before_commit)
        for key in part_ids:
            session.get(ElectrostaticPartitioning, key).status = RecordStatus.succeeded
        session.add_all([*weights, fchk])
        session.commit()

    run_grand_cli(config, "populate", "kld")
    initial = snapshot()
    assert {key: row["id"] for key, row in initial.items()} == {key: row["id"] for key, row in waiting.items()}
    assert all(row["status"] == RecordStatus.pending for row in initial.values())
    with Session(engine) as session:
        assert session.get(grid_setup, default_grid.grid_hash) is not None

    grids = [grid_setup(radial_points=n) for n in (100, 200, 300)]
    hashes = [grid.grid_hash for grid in grids]
    with Session(engine) as session:
        session.add_all(grids[:2])
        session.commit()
    run_grand_cli(config, "populate", "kld")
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
    run_grand_cli(config, "populate", "kld")
    assert snapshot() == before
    with Session(engine) as session:
        session.add(grids[2])
        session.commit()
    run_grand_cli(config, "populate", "kld")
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
    from server_external.client.workflow import stockholder_jobs
    from server_external.client.registry import ChainRegistry
    command = get_python_exc_and_script(str(config), "qcp_dens")
    registry = ChainRegistry(address, config.parent / "scratch", commands={"qcp_dens": command})
    with Session(engine) as session:
        part = session.get(ElectrostaticPartitioning, part_ids[0])
        completed_grid = session.get(grid_setup, hashes[0])
    assert not list(stockholder_jobs(address, registry.commands, {part.id: (registry, completed_grid, [KLD])}, KLD, 1))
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
    assert not list(stockholder_jobs(address, registry.commands, {part.id: (registry, variant_grid, [KLD])}, KLD, 1))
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


def check_retained_inputs(address, scratch, checkpoint):
    import lzma

    table = ElectrostaticPartitioning.__name__
    # Each job retains its checkpoint, inputs, and generated results after upload.
    part_dir, = scratch.glob(f"{table}_*_wid-*")
    kld_dir, = scratch.glob("KLD_*_wid-*")
    part_input, = part_dir.glob("*.fchk")
    kld_input = yaml.safe_load((kld_dir / "KLD.yaml").read_text())["density_evaluation"]["wave_function"]
    assert part_input.read_bytes() == (kld_dir / kld_input).read_bytes() == lzma.decompress(checkpoint)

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
            run_cli(config, "client", "Wave_Function", "--scratch-dir", str(tmp_path / "scratch"), "--test")

        # The client reports the failure after the server stores the diagnostic archive.
        record = get_record(address, "Wave_Function", job_id)
        assert record["status"] == RecordStatus.failed
        with open_run_archive(address, "Wave_Function", job_id) as (archive, directory):
            result = json.load(archive.extractfile(f"{directory}/results_for_database.json"))
            assert result["run_info"]["status_code"] == 0
        summary = get_record(address, "Wave_Function_Run_Summary", job_id)
        assert summary["errors"]
        assert (summary["warnings"] or "") == "\n".join(result["run_info"]["warnings"])


@pytest.fixture(scope="module")
def h2_checkpoint(tmp_path_factory, worker_environment):
    from workflow_utils import require_workers

    # Exercise the installed CLI once, then close the server before cloning the data.
    require_workers(worker_environment, "horton", "qcp_dens")
    root = tmp_path_factory.mktemp("h2_checkpoint")
    with workflow_server(root, worker_environment) as (address, config):
        wave = populate_wave_function(address, config, populate_h2_geometry(address, config))
        checkpoint = compute_wave_function(address, config, wave)
    return root, wave, checkpoint


@contextmanager
def h2_server(tmp_path, worker_environment, h2_checkpoint):
    # Each client can reset or add rows without affecting the other branch.
    root, wave, checkpoint = h2_checkpoint
    copy2(root / "hirshfeld.db", tmp_path)
    copytree(root / "storage", tmp_path / "storage")
    with workflow_server(tmp_path, worker_environment) as (address, config):
        yield address, config, wave, checkpoint


@pytest.mark.extended
@pytest.mark.xdist_group("hirshfeld")
def test_h2_computes_partitioning_with_kld(tmp_path, worker_environment, h2_checkpoint):
    with h2_server(tmp_path, worker_environment, h2_checkpoint) as server:
        compute_partitioning(*server)


@pytest.mark.xdist_group("hirshfeld")
def test_isa_deferred_moments(tmp_path, worker_environment, h2_checkpoint):
    from workflow_utils import get_records

    with h2_server(tmp_path, worker_environment, h2_checkpoint) as (address, config, wave, _):
        # Use the registered reference grid for both native and deferred moments.
        grid_file = ROOT / "examples" / "stockholder_grid.yaml"
        run_grand_cli(config, "populate", "grid_setup", "-f", str(grid_file))
        fit = dict(method="ISA", wave_function_id=wave, grid_id="6ab4789d491c1bc9")
        inputs = tmp_path / "isa.yaml"
        options = ("--scratch-dir", str(tmp_path / "scratch"), "--test", "--num_threads", "1")

        def queue(model, row, *flags):
            inputs.write_text(yaml.safe_dump({"records": [row]}))
            run_grand_cli(config, "populate", model, "-f", str(inputs), *flags)

        run_grand_cli(config, "populate", "stockholder", "-f", str(ROOT / "examples" / "isa.yaml"),
                      "--force-settings")
        run_grand_cli(config, "client", "part", "--method", "ISA", *options)
        first = get_record(address, "ElectrostaticPartitioning")
        assert first["status"] == RecordStatus.succeeded
        assert get_record(address, "ISA_Weights")["radial_densities"]
        assert get_record(address, "KLD")["status"] == RecordStatus.succeeded
        assert not get_records(address, "Distributed_Multipoles")
        assert not get_records(address, "MOM_File")

        # Recompute from the stored radial data before requesting a native variant.
        run_grand_cli(config, "populate", "Distributed_Multipoles", "-f", str(ROOT / "examples" / "isa_dmp.yaml"))
        run_grand_cli(config, "client", "Distributed_Multipoles", *options)
        separate = get_record(address, "Distributed_Multipoles")
        assert separate["status"] == RecordStatus.succeeded
        queue("stockholder", fit, "--force-code")
        assert len(get_records(address, "ElectrostaticPartitioning")) == 1
        queue("stockholder", fit, "--force-settings")
        queue("stockholder", fit, "--force")
        run_grand_cli(config, "client", "part_nokld", "--method", "ISA", *options)
        second, = [r for r in get_records(address, "ElectrostaticPartitioning") if r["id"] != first["id"]]
        native = native_moments(address, second["id"])
        assert native["ranks"] == separate["ranks"] == list(range(6))
        np.testing.assert_allclose(json.loads(native["multipoles"]), json.loads(separate["multipoles"]), atol=1e-8)


@pytest.mark.xdist_group("hirshfeld")
def test_shared_density_across_fits(tmp_path, worker_environment, h2_checkpoint, workflow_workers):
    from workflow_utils import download, get_records, map_values

    # Start with a completed fit. The grouped client must not repeat its optimization.
    with h2_server(tmp_path, worker_environment, h2_checkpoint) as (address, config, wave, _):
        # Use the same small, deterministic quadrature across all three workers.
        grid = quadrature_id(address)
        scratch = str(tmp_path / "scratch")

        def populate(table, records):
            inputs = tmp_path / "queue.yaml"
            inputs.write_text(yaml.safe_dump({"records": records}))
            run_grand_cli(config, "populate", table, "-f", str(inputs))

        # Queue two GISA fits, the KLDs for all three fits and a separate rank-five DMP.
        fit = dict(method="MBIS", wave_function_id=wave, grid_id=grid)
        populate("stockholder", [fit])
        run_grand_cli(config, "client", "part_nokld", "--scratch-dir", scratch, "--test")
        parent = get_record(address, "ElectrostaticPartitioning")
        populate("Distributed_Multipoles", [dict(partitioning_id=parent["id"], grid_id=grid, max_rank=5)])
        populate("stockholder", [dict(fit, method="GISA", settings={"basis": basis})
                                 for basis in ("gbasis0", "set2-11-ravqz")])

        # Two different meshes share the fits' integration grid.
        populate("isosurf", [dict(wave_function_id=wave, spacing=step) for step in (0.6, 0.7)])
        run_grand_cli(config, "client", "isosurf", "--scratch-dir", scratch, "--test")
        references = yaml.safe_load((ROOT / "examples" / "density_esp.yaml").read_text())["records"]
        populate("esprho", [dict(row, grid_id=grid) for row in references])
        run_grand_cli(config, "client", "density_eval", "--record-id", wave, "--batch-size", "2",
                      "--scratch-dir", scratch, "--test")

        # Only one Horton input may generate samples. All later integrations must load them.
        fits = get_records(address, "ElectrostaticPartitioning", method="gisa")
        assert len(fits) == 2
        reused = []
        for row in fits:
            assert row["status"] == RecordStatus.succeeded
            with open_run_archive(address, "ElectrostaticPartitioning", row["id"]) as (archive, prefix):
                settings = yaml.safe_load(archive.extractfile(f"{prefix}/horton.yaml"))
                reused.append(bool(settings["density"].get("density_file")))
            usage = get_record(address, "ElectrostaticPartitioning_Run_Summary", row["id"])
            seconds = json.loads(usage["timing_list"])["density_evaluation"]
            assert (seconds == 0) == reused[-1]
        assert sorted(reused) == [False, True]
        for table, count in (("Distributed_Multipoles", 1), ("KLD", 3)):
            rows = get_records(address, table, side_result_from="none")
            assert len(rows) == count
            for row in rows:
                assert row["status"] == RecordStatus.succeeded
                summary = get_record(address, table + "_Run_Summary", row["id"])
                assert "load_density_checkpoint" in json.loads(summary["timing_list"])

        # Convert the shared checkpoint once. The second map reads the same ESP grid.
        maps = get_records(address, "DNS_ESP_SRF")
        assert len(maps) == 2
        conversions = []
        for row in maps:
            assert row["status"] == RecordStatus.succeeded
            with open_run_archive(address, "DNS_ESP_SRF", row["id"]) as (archive, prefix):
                if f"{prefix}/quadrature.json" in archive.getnames():
                    conversions.append(json.load(archive.extractfile(f"{prefix}/quadrature.json"))["density_file"])
                assert not any(name.endswith(".npz") for name in archive.getnames())
        assert len(conversions) == 1 and conversions[0]

        # A standalone client samples the density independently, even with one mesh per batch.
        def values(row):
            mesh = json.loads(download(address, "ISD_SRF_File", row["surface_id"]))
            return map_values(address, "DNS_ESP_SRF_File", row["id"], mesh)

        expected = {row["id"]: values(row) for row in maps}
        requests.post(f"{address}/reset/DNS_ESP_SRF", params={"ids": list(expected), "force": True},
                      timeout=10).raise_for_status()
        run_grand_cli(config, "client", "esprho", "--batch-size", "1", "--scratch-dir", scratch, "--test")
        for row in maps:
            np.testing.assert_allclose(values(row), expected[row["id"]], rtol=1e-9, atol=1e-8)
        assert not list((tmp_path / "scratch" / "worker_registries").iterdir())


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
