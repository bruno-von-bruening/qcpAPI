"""Live H₂ and H₂O calculations sharing a database and run-file storage."""

import json
import sqlite3
from contextlib import closing
from fcntl import LOCK_EX, flock
from functools import partial
from pathlib import Path
from shutil import rmtree
from unittest.mock import patch

import numpy as np
import pytest
import requests
import yaml
from orm_import.qcAPI_database import RecordStatus
from orm_import.database_declaration import Distributed_Multipoles, ElectrostaticPartitioning
from qcp_objects.objects.properties import MolecularMultipoleMoments, convert_multipoles

from workflow_runs import (
    DFTWaveFunctionRun, DensityESPRun, GDMADifferenceRun, GDMAMapRun, GDMARun, HFWaveFunctionRun,
    GISAGBasis0Run, GISARun, IsodensitySurfaceRun, LISARun, MBISRun, MolecularPolarizabilityRun,
    LISAGBasis0Run, WaterCamCASPCheckpoint, WaterDipoleRun, camcasp_test_grid_id, WaterLISAGBasis0Run, WaterMBISRun,
    quadrature_id,
)
from workflow_warnings import warning_report
from workflow_utils import (
    native_moments,
    H2_INPUT, H2_INCHIKEY, Workflow, get_record, get_records, populate_geometry, populate_water_geometry, populate_wave_function, run_stage,
    complete_cascade_fixture, download, map_values, open_run_archive, require_workers, populate_record, run_grand_cli, verify_table_cascades,
    version_only_worker, worker_code_tag, worker_environment, workflow_server,
)


@pytest.fixture(scope="module")
def h2_case():
    # Replay PubChem CID 783 at the network boundary so the normal InChIKey importer runs.
    snapshot = Path(__file__).with_name("supplementary_files") / "pubchem_h2.json"
    response = json.loads(snapshot.read_text())

    def get_json(identifier, namespace="cid", **kwargs):
        if kwargs.get("operation") == "synonyms":
            assert identifier == 783
            return None
        assert namespace == "inchikey" and identifier == [H2_INCHIKEY]
        return response

    with patch("pubchempy.get_json", side_effect=get_json):
        yield H2_INPUT


@pytest.fixture(scope="module", autouse=True)
def grand_run_dir(pytestconfig):
    # Give parallel workers separate databases, diagnostics and scratch trees.
    module = Path(__file__).resolve()
    directory = module.with_name("grand_test")
    if hasattr(pytestconfig, "workerinput"):
        directory = module.with_name("scratch") / "grand_test" / pytestconfig.workerinput["workerid"]
        directory.parent.mkdir(parents=True, exist_ok=True)

    # Serialize only runs targeting the same directory.
    with directory.with_suffix(".lock").open("a") as lock:
        flock(lock, LOCK_EX)

        # Replace the previous run once, before any case starts.
        if directory.exists():
            rmtree(directory)
        (directory / "storage").mkdir(parents=True)
        (directory / "timings.yml").touch()
        scratch = directory / "scratch"
        scratch.mkdir()
        with warning_report(directory / "ALL_WARNINGS.txt"), pytest.MonkeyPatch.context() as patch:
            patch.chdir(directory)
            yield directory

        # Keep the databases and uploads after every run.
        if not pytestconfig.getoption("--inspect"):
            rmtree(scratch)


@pytest.fixture
def case_server(grand_run_dir, request):
    # Isolate each database and its uploaded files under the run's common storage root.
    name = request.node.name
    directory = grand_run_dir / "scratch" / name
    directory.mkdir()
    return partial(workflow_server, directory, version_only_worker(directory, "run_psi4"), database=grand_run_dir / f"{name}.db",
                   storage_dir=grand_run_dir / "storage" / name)


def test_grand_workflow_population(case_server, h2_case):
    # Exercise implicit compound creation even without scientific workers.
    with case_server() as (address, config):
        conf = populate_geometry(address, config, h2_case)
        compound = get_record(address, "Compound", H2_INCHIKEY)
        assert compound["source"] == "pubchem"
        assert compound["molecular_formula"] == "H2"
        assert compound["inchi"] == "InChI=1S/H2/h1H"
        assert compound["isomeric_smiles"] == "[HH]"
        assert compound["iupac_name"] == "molecular hydrogen"
        assert compound["molecular_weight"] == pytest.approx(2.016)
        populate_wave_function(address, config, conf["id"])


def test_partitioning_producer_conflict(case_server, h2_case):
    # Queue one scientific job with two registered producer versions.
    with case_server() as (address, config):
        geometry = populate_geometry(address, config, h2_case)
        wfn = populate_wave_function(address, config, geometry["id"])
        endpoint = f"{address}/populate/{ElectrostaticPartitioning.__name__}"
        def submit(version, force=False):
            response = requests.post(f"{address}/populate/Code", json={"code": "fixture", "reported_version": version},
                                     timeout=10)
            response.raise_for_status()
            inputs = {"wave_function_id": wfn, "method": "MBIS", "code_tag": response.json()["tag"]}
            return requests.post(endpoint, params={"force": force}, json={"records": [inputs]}, timeout=10)

        # A repeated version reuses its ID. An explicit force creates a distinct job.
        original = submit("v1")
        original.raise_for_status()
        first, = original.json()["ids"]["succeeded"]
        omitted = submit("v2")
        omitted.raise_for_status()
        assert omitted.json()["ids"]["omitted"] == [first]
        assert "--force" in omitted.json()["message"]
        assert submit("v1").json()["ids"]["omitted"] == [first]
        forced = submit("v2", force=True)
        forced.raise_for_status()
        second, = forced.json()["ids"]["succeeded"]
        assert second != first
        assert submit("v2").json()["ids"]["omitted"] == [second]


def test_requires_completed_surface(grand_run_dir):
    # An unavailable prerequisite must stop the stage before it contacts a worker or the API.
    workflow = Workflow("unused", grand_run_dir, {}, {})
    with pytest.raises(AssertionError, match=f"{DensityESPRun.tag} requires completed stages: {IsodensitySurfaceRun.tag}"):
        run_stage(DensityESPRun(workflow))
    assert not workflow.completed


@pytest.fixture(scope="module")
def workflow(grand_run_dir, worker_environment, h2_case, workflow_workers):
    # Share calculated data across all downstream branches.
    with workflow_server(grand_run_dir / "scratch", worker_environment, database=grand_run_dir / "grand.db",
                         storage_dir=grand_run_dir / "storage") as (address, config):
        conf = populate_geometry(address, config, h2_case)
        yield Workflow(address, config, worker_environment, conf)


@pytest.mark.extended
@pytest.mark.parametrize("run", [
    pytest.param(HFWaveFunctionRun, marks=pytest.mark.xdist_group("storage")),
    DFTWaveFunctionRun,
], ids=lambda run: run.tag)
def test_standalone_wave_function(run, workflow):
    # Keep the single-point archives in the same database as the downstream jobs.
    run_stage(run(workflow))


@pytest.fixture(scope="module")
def water_workflow(workflow):
    # Run a separate single point for neutral water in the same database as H₂.
    water = populate_water_geometry(workflow.address, workflow.config)
    assert water["compound_id"] != workflow.conformation["compound_id"]
    assert get_record(workflow.address, "Conformation", workflow.conformation["id"])["compound_id"] == H2_INCHIKEY
    return Workflow(workflow.address, workflow.config, workflow.workers, water)


@pytest.fixture(scope="module")
def water_camcasp(water_workflow):
    # Both branches share a checkpoint even when the tests run in reverse order.
    require_workers(water_workflow.workers, "camcasp")
    checkpoint = run_stage(WaterCamCASPCheckpoint(water_workflow))
    return checkpoint, camcasp_test_grid_id(water_workflow.address)


def queue_water_partition(water_camcasp, method, *, switch=3):
    # Select one parent and grid explicitly in the shared database.
    checkpoint, grid_id = water_camcasp
    address, config = checkpoint.address, checkpoint.config
    fields = dict(method=method, wave_function_id=checkpoint.id, grid_id=grid_id,
                  code_tag=worker_code_tag(address, config, "camcasp"))
    if method == "BSISA":
        fields["settings"] = {"basis": "set2"}
    elif switch == 0:
        fields.update(grid_id=None, settings={"switch": 0})
    result = populate_record(address, ElectrostaticPartitioning.__name__, fields)
    key, = result["ids"]["succeeded"]
    return get_record(address, ElectrostaticPartitioning.__name__, key)


def check_camcasp_summary(bundle, directory, target, summary):
    # Compare against the runner's own report to distinguish it from client measurements.
    path = f"{directory}/STORAGE_partition_input_{target}.yaml"
    report = yaml.safe_load(bundle.extractfile(path))
    assert json.loads(summary["timing_list"]) == report["timings"]
    assert {"prepare_inputs", "setup", "camcasp"} <= report["timings"].keys()
    usage = report["resource_usage"]
    for column, key in (("production_time", "real_time"), ("load_total_avr", "average_cpu_percent"),
                        ("mem_use_max", "peak_memory")):
        assert summary[column] == pytest.approx(usage[key])


def check_camcasp_archive(bundle):
    # Inspect the uploaded files independently of the worker's output manifest.
    for member in bundle:
        name = Path(member.name).name.lower()
        assert not name.startswith("tmp_")
        assert not {".movecs", ".fchk"}.intersection(Path(name).suffixes)


@pytest.mark.extended
@pytest.mark.parametrize("switch", [3, 0])
def test_water_gdma_from_stored_checkpoint(water_camcasp, tmp_path, switch):
    from qcp_objects.objects.properties import DistributedMultipoleMoments, geometry

    # Compare GDMA with the checkpoint and punch file for this water molecule.
    parent, _ = water_camcasp
    address, config, wfn_id = parent.address, parent.config, parent.id
    table = ElectrostaticPartitioning.__name__
    checkpoint = tmp_path / "water.fchk"
    checkpoint.write_bytes(download(address, "FCHK_File", wfn_id))
    job = queue_water_partition(water_camcasp, "GDMA", switch=switch)
    run_grand_cli(config, "client", "part", "--record-id", str(job["id"]),
            "--scratch-dir", str(config.parent / "scratch"), "--test")
    result = get_record(address, table, job["id"])
    assert result["status"] == RecordStatus.succeeded and result["family"] == "DMA"
    assert result["wave_function_id"] == wfn_id
    assert get_record(address, "Code", result["code_tag"])["code"] == "camcasp"

    # Compare the full rank-five distribution with the saved punch file.
    response = requests.get(f"{address}/get_file/MOM_File", params={"ids": job["id"]}, timeout=10)
    response.raise_for_status()
    punch = tmp_path / "water.mom"
    punch.write_bytes(response.content)
    original = DistributedMultipoleMoments(str(punch))
    stored = native_moments(address, job["id"])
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

    # The original punch is downloadable via MOM_File and stored only once.
    summary = get_record(address, f"{table}_Run_Summary", job["id"])
    with open_run_archive(address, table, job["id"]) as (bundle, directory):
        check_camcasp_archive(bundle)
        check_camcasp_summary(bundle, directory, "dma", summary)
        # Verify the edited YAML and the mode reported by GDMA itself.
        document = yaml.safe_load(bundle.extractfile(f"{directory}/partition.yaml"))
        assert document["part_settings"]["switch"] == switch
        assert {"aux_basis", "atom_aux_basis"}.isdisjoint(document["part_settings"])
        output = bundle.extractfile(f"{directory}/partition_input_dma/OUT/partition_input_dma.out").read().decode()
        if switch == 0:
            assert document["grid"] is None
            assert "BEGIN GRID" not in output and "Standard DMA" in output.splitlines()
        else:
            assert (document["grid"]["radial"], document["grid"]["angular"]) == (20, 50)
            assert "Grid Smoothing 3" in output and "BEGIN GRID" in output
        path = f"{directory}/partition_input_dma/OUT/DMA_Z{switch}_L5.mom"
        assert path not in bundle.getnames()
    assert "Distributed_Multipoles stores ranks 0–4" not in (summary["warnings"] or "")
    assert not get_records(address, "ISA_Weights", job["id"])
    assert not get_records(address, "KLD", partitioning_id=job["id"])
    assert not get_records(address, "Distributed_Multipoles", partitioning_id=job["id"], side_result_from="none")


@pytest.mark.extended
def test_water_bsisa_dmp(water_camcasp):
    from orm_import.database_declaration import grid_setup

    # Follow the fitted weights through independent DMP and KLD evaluation.
    parent, test_grid_id = water_camcasp
    require_workers(parent.workflow.workers, "qcp_dens")
    address, config, wfn_id = parent.address, parent.config, parent.id
    table = ElectrostaticPartitioning.__name__
    isa = queue_water_partition(water_camcasp, "BSISA")
    assert isa["grid_id"] == test_grid_id
    assert get_record(address, "grid_setup", test_grid_id)["radial_transform"] == "euler_maclaurin"
    assert json.loads(isa["settings"])["basis"] == "set2"
    evaluation = grid_setup.from_horton_grid({"radial": {"scheme": "treutler-ahlrichs", "points": 60},
                                               "angular": {"scheme": "fixed", "points": 110}})
    populate_record(address, "grid_setup", evaluation.model_dump(mode="json"))
    run_grand_cli(config, "client", "part", "--record-id", str(isa["id"]), "--evaluation-grid", evaluation.grid_hash,
            "--scratch-dir", str(config.parent / "scratch"), "--test")
    assert get_record(address, table, isa["id"])["status"] == RecordStatus.succeeded
    assert get_record(address, "ISA_Weights", isa["id"])["types_of_sites"] == "O H H"
    native = native_moments(address, isa["id"])
    assert native["ranks"] == list(range(5))

    # Check the archived runner report after worker cleanup.
    summary = get_record(address, f"{table}_Run_Summary", isa["id"])
    with open_run_archive(address, table, isa["id"]) as (archive, prefix):
        check_camcasp_archive(archive)
        # Keep the template's neighbour selection while applying the stored grid.
        grid = yaml.safe_load(archive.extractfile(f"{prefix}/partition.yaml"))["grid"]
        assert (grid["radial"], grid["angular"], grid["algorithms"]["isa"]) == (20, 50, 0)
        assert grid["neighbours"]["type"] == "OVR"
        check_camcasp_summary(archive, prefix, "part", summary)
        for name in ("partition.yaml", "partition_input_part/partition_input_part.cks",
                     "partition_input_part/OUT/partition_input_part.out",
                     "partition_input_part/OUT/partition_input_atoms.ISA"):
            assert archive.getmember(f"{prefix}/{name}").size > 0
        assert f"{prefix}/partition_input_part/OUT/partition_input_ISA.mom" not in archive.getnames()
        assert download(address, "MOM_File", isa["id"])
        assert not any(name.endswith("_ISA-GRID.mom") for name in archive.getnames())

    # The default chain evaluates the same solution and passes the density to KLD.
    from dmp_comparison import molecular_errors
    job = get_record(address, "Distributed_Multipoles", side_result_from="none", partitioning_id=isa["id"])
    kld = get_record(address, "KLD", partitioning_id=isa["id"])
    assert job["status"] == kld["status"] == RecordStatus.succeeded
    assert job["grid_id"] == kld["grid_id"] == evaluation.grid_hash

    # Independent multipole evaluation owns a separate summary and timer report.
    dmp_summary = get_record(address, "Distributed_Multipoles_Run_Summary", job["id"])
    with open_run_archive(address, "Distributed_Multipoles", job["id"]) as (archive, prefix):
        result = json.load(archive.extractfile(f"{prefix}/RESULTS_DMP.json"))
        assert result["timings"] and json.loads(dmp_summary["timing_list"]) == result["timings"]
    assert dmp_summary["production_time"] > 0 and dmp_summary["mem_use_max"] > 0
    assert dmp_summary["load_total_avr"] is not None

    # KLD must reuse the density generated by the multipole evaluation.
    summary = get_record(address, "KLD_Run_Summary", kld["id"])
    assert "load_density_checkpoint" in json.loads(summary["timing_list"])
    explicit = job
    assert explicit["ranks"] == list(range(6))
    assert explicit["representation"] == "CARTESIAN" and not explicit["traceless"]
    # A spherical round trip would erase the trace on every site.
    restored = Distributed_Multipoles(**explicit).to_object()
    labels = restored.ordering.labels(2)
    for site in restored.cartesian_moments:
        quadrupole = site[restored.tag_to_rank[2]]
        assert sum(quadrupole[labels.index(axis)] for axis in ("xx", "yy", "zz")) < -0.1
    density = get_record(address, "Molecular_Multipoles", wfn_id=wfn_id, evaluated_through="density")
    original, recomputed = molecular_errors(density, [native, explicit])
    # Compare both distributions with the molecular moments of the same checkpoint.
    print("Maximum errors by rank (native, recomputed)", original, recomputed)
    assert np.isfinite(original).all()
    assert np.all(recomputed < 0.01), (original, recomputed)


def test_water_dipole(water_workflow):
    water = water_workflow.conformation
    run = run_stage(WaterDipoleRun(water_workflow))
    assert run.record["conformation_id"] == water["id"]

    # Read the Cartesian dipole in e·bohr from the persisted density multipoles.
    moments = get_record(water_workflow.address, "Molecular_Multipoles", wfn_id=run.id, evaluated_through="density")
    assert moments["length_units"] == "BOHR" and moments["ranks"][0] == 1
    dipole = np.array(moments["multipoles"][:3])

    # NIST gas-phase μ₀ = 1.85498 D. For the experimental geometry this corresponds
    # to +0.32924 e on each H and −0.65848 e on O (an effective three-charge model).
    # https://cccbdb.nist.gov/diplistx.asp
    atoms = np.array(water["elements"].split())
    xyz = np.array(water["coordinates"].split(), dtype=float).reshape(-1, 3)
    oxygen, = xyz[atoms == "O"]
    hydrogens = xyz[atoms == "H"]
    assert len(hydrogens) == 2
    reference = 0.32924 * (hydrogens - oxygen).sum(axis=0)
    reference_norm = np.linalg.norm(reference)
    assert reference_norm == pytest.approx(1.85498 / 2.54174647, abs=0.0001)

    # The minimal basis suffices to detect an incorrect unit scale.
    dipole_norm = np.linalg.norm(dipole)
    assert dipole_norm == pytest.approx(reference_norm, rel=0.15)
    assert np.dot(dipole, reference) / (dipole_norm * reference_norm) > 0.999


@pytest.mark.parametrize("partition", [WaterMBISRun, WaterLISAGBasis0Run], ids=lambda stage: stage.tag)
@pytest.mark.extended
def test_water_distributed_multipoles(water_workflow, partition):
    # Both sets of moments must come from the same water checkpoint.
    wave_function = run_stage(WaterDipoleRun(water_workflow))
    partitioning = run_stage(partition(water_workflow))
    assert partitioning.record["wave_function_id"] == wave_function.id

    # Sum the persisted site moments about the center used by Psi4.
    address = water_workflow.address
    density = get_record(address, "Molecular_Multipoles", wfn_id=wave_function.id, evaluated_through="density")
    sites = Distributed_Multipoles(**native_moments(address, partitioning.id)).to_object()
    total = sites.get_total_moments(density["expansion_center"], center_units=density["length_units"])
    assert total.ranks == [0, 1, 2, 3, 4, 5] and total.representation == "C"
    assert total.tensor_elements[0] == pytest.approx(0, abs=1e-4)

    # Project the primitive Psi4 tensors into the same Stone spherical convention.
    assert density["length_units"] == "BOHR" and density["representation"] == "Cartesian"
    assert density["ranks"] == [1, 2, 3, 4]
    direct = MolecularMultipoleMoments(ranks=density["ranks"], tensor_elements=density["multipoles"],
                                      expansion_center=density["expansion_center"], representation="C", symmetrized=True)
    stone_scale = {1: 1, 2: 3 / 2, 3: 5 / 2, 4: 35 / 8}
    for rank, (start, stop) in zip(direct.ranks, direct.slices):
        primitive = np.array(direct.tensor_elements[start:stop])
        expected = convert_multipoles.cartesian_to_spherical(rank, stone_scale[rank] * primitive, ordering=direct.ordering)
        first, last = total.slices[rank]
        # Allow for quadrature and the precision of the stored site coefficients.
        actual = convert_multipoles.cartesian_to_spherical(
            rank, np.asarray(total.tensor_elements[first:last]), ordering=total.ordering)
        np.testing.assert_allclose(actual, expected, atol=0.01, rtol=0,
                                   err_msg=f"Water {partition.tag} rank {rank} differs from the density result")


@pytest.mark.extended
@pytest.mark.parametrize("partition", [WaterMBISRun, WaterLISAGBasis0Run], ids=lambda stage: stage.tag)
def test_water_horton_dmp_on_another_grid(water_workflow, partition):
    # Reuse an existing fit after the partitioning client has exited.
    require_workers(water_workflow.workers, "qcp_dens")
    run_stage(WaterDipoleRun(water_workflow))
    fit = run_stage(partition(water_workflow))
    check_saved_horton_fit(fit.address, fit.config, fit.record)


def check_saved_horton_fit(address, config, fit):
    from orm_import.database_declaration import grid_setup

    # A new integration grid must leave the saved weights and native moments intact.
    key = fit["id"]
    weights = get_record(address, "ISA_Weights", key)
    native = native_moments(address, key)
    grid = grid_setup.from_horton_grid({"radial": {"scheme": "treutler-ahlrichs", "points": 60},
                                       "angular": {"scheme": "fixed", "points": 110}})
    assert grid.grid_hash != fit["grid_id"]
    populate_record(address, "grid_setup", grid.model_dump(mode="json"))
    request = config.parent / f"dmp-{key}.yaml"
    request.write_text(yaml.safe_dump({"records": [{"partitioning_id": key, "grid_id": grid.grid_hash}]}))
    run_grand_cli(config, "populate", "Distributed_Multipoles", "--files", str(request))
    job = get_record(address, "Distributed_Multipoles", side_result_from="none", partitioning_id=key, grid_id=grid.grid_hash)
    run_grand_cli(config, "client", "Distributed_Multipoles", "--record-id", str(job["id"]),
            "--scratch-dir", str(config.parent / "scratch"), "--test")

    # The independent client samples the original wave function on the new grid.
    assert job["wave_function_id"] == fit["wave_function_id"]
    assert get_record(address, "Distributed_Multipoles", job["id"])["status"] == RecordStatus.succeeded
    result = get_record(address, "Distributed_Multipoles", job["id"])
    assert result["grid_id"] == grid.grid_hash and result["partitioning_id"] == key
    assert result["representation"] == "CARTESIAN" and not result["traceless"]
    assert get_record(address, "ISA_Weights", key) == weights
    assert native_moments(address, key) == native


def test_molecular_checkpoint(workflow):
    pol = run_stage(MolecularPolarizabilityRun(workflow))
    assert max(json.loads(pol.record["tensor_elements"])) == pytest.approx(3.0663, rel=1e-3)


@pytest.mark.parametrize("stage,exponents", [
    pytest.param(LISARun, [32, 16, 8, 4, 2, 1, 0.5, 0.25, 0.125], marks=pytest.mark.extended),
    (LISAGBasis0Run, [5.672, 1.505, 0.5308, 0.2204]),
    pytest.param(GISARun, [32, 16, 8, 4, 2, 1, 0.5, 0.25, 0.125], marks=pytest.mark.extended),
    (GISAGBasis0Run, [5.672, 1.505, 0.5308, 0.2204]),
], ids=lambda value: getattr(value, "tag", None))
def test_gaussian_weights(workflow, stage, exponents):
    run_stage(MolecularPolarizabilityRun(workflow))
    fit = run_stage(stage(workflow))

    # Compare every Cartesian component including traces on the original quadrature.
    if stage is LISAGBasis0Run:
        job = get_record(workflow.address, "Distributed_Multipoles", side_result_from="none", partitioning_id=fit.id)
        assert job["grid_id"] == fit.record["grid_id"] and job["status"] == RecordStatus.succeeded
        native = native_moments(workflow.address, fit.id)
        explicit = job
        assert native["ranks"] == explicit["ranks"] == list(range(6))
        actual, expected = (np.array(json.loads(row["multipoles"])) for row in (explicit, native))
        print("LISA maximum component difference", np.max(np.abs(actual - expected)))
        assert native["representation"] == explicit["representation"] == "CARTESIAN"
        assert not native["traceless"] and not explicit["traceless"]
        assert actual.shape == expected.shape == (2, 56)
        np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-10)
        summary = get_record(workflow.address, "Distributed_Multipoles_Run_Summary", job["id"])
        assert "load_density_checkpoint" in json.loads(summary["timing_list"])

    # Check the fitted basis on each H atom against its published or bundled exponents.
    assert fit.weights["functions_per_site"].split() == [str(len(exponents))] * 2
    for field, expected in (("decay_orders", [2.0] * len(exponents)), ("decay_factors", exponents)):
        sites = fit.weights[field].split("|")
        assert len(sites) == 2
        for site in sites:
            assert [float(value) for value in site.split(";")] == pytest.approx(expected)


def test_mbis_kld(workflow):
    run_stage(MolecularPolarizabilityRun(workflow))
    part = run_stage(MBISRun(workflow))

    # Reuse the KLD computed from Horton's density on the partitioning grid.
    kld = get_record(workflow.address, "KLD", partitioning_id=part.id, grid_id=part.record["grid_id"])
    assert np.isfinite(kld["KLD"]) and kld["KLD"] > 0


class SurfaceMBISRun(MBISRun):
    # The surface and the CamCASP jobs use the standalone cc-pVDZ checkpoint.
    tag = "surface-mbis"
    requires = (HFWaveFunctionRun.tag,)


@pytest.fixture(scope="module")
def shared_esp(workflow):
    # Carry one mesh, one density reference and one GDMA trial through the signed comparison.
    for stage in (HFWaveFunctionRun, GDMARun, IsodensitySurfaceRun, DensityESPRun,
                  GDMAMapRun, GDMADifferenceRun):
        run_stage(stage(workflow))

    return workflow.completed


class GracRun(HFWaveFunctionRun):
    tag = "grac-wave-function"
    method = "pbe0-grac"


@pytest.mark.extended
def test_grac_storage(workflow):
    # Compare the committed values with the pre-correction energies reported by Psi4.
    result = run_stage(GracRun(workflow))
    data = get_record(workflow.address, "WFN_DATA", wave_function_id=result.id)
    with open_run_archive(workflow.address, result.table, result.id) as (archive, root):
        entry, = (m for m in archive if m.name.startswith(f"{root}/STORAGE_") and m.name.endswith(".yaml"))
        report = yaml.safe_load(archive.extractfile(entry))
    for field in ("IP", "HOMO", "AC_SHIFT"):
        assert data[field] == pytest.approx(report["results"][field])
    assert data["AC_SHIFT"] == pytest.approx(data["IP"] + data["HOMO"])


def test_esp_difference(workflow, shared_esp):
    # Guard against accidentally expanding any stage across the other registered parents.
    surface_id = shared_esp[IsodensitySurfaceRun.tag].id
    for table in ("DNS_ESP_SRF", "DMP_ESP_SRF", "DMP_vs_DNS_ESP_SRF"):
        assert len(get_records(workflow.address, table, surface_id=surface_id)) == 1

    # The checks above use the separately stored mesh and maps. Keep only the run diagnostics here.
    for stage in (IsodensitySurfaceRun, DensityESPRun, GDMAMapRun, GDMADifferenceRun):
        with open_run_archive(workflow.address, stage.table, shared_esp[stage.tag].id) as (bundle, root):
            assert f"{root}/results_for_database.json" in bundle.getnames()
            assert f"{root}/inputs" not in bundle.getnames()
            assert not any(name.endswith(".json.xz") for name in bundle.getnames())


@pytest.fixture(scope="module")
def shifted_comparison(workflow, shared_esp):
    address, config = workflow.address, workflow.config
    surface = shared_esp[IsodensitySurfaceRun.tag]
    reference = shared_esp[DensityESPRun.tag]

    # Use the molecular moments and surface already produced for this exact checkpoint.
    moments = get_record(address, "Molecular_Multipoles", wfn_id=surface.record["wave_function_id"],
                         evaluated_through="density")
    fields = {"molecular_multipoles_id": moments["id"], "surface_id": surface.id, "rank_mask": 7,
              "center_x": 0.4, "center_y": 0., "center_z": 0.,
              "code_tag": worker_code_tag(address, config, "molecular_esp")}
    mol, = populate_record(address, "MOL_ESP_SRF", fields)["ids"]["succeeded"]
    options = ["--scratch-dir", str(config.parent / "scratch"), "--test"]
    run_grand_cli(config, "client", "MOL_ESP_SRF", "--record-id", str(mol), *options)
    row = get_record(address, "MOL_ESP_SRF", mol)
    np.testing.assert_allclose(row["expansion_center"], [0.4, 0., 0.])
    potential = map_values(address, "MOL_ESP_SRF_File", mol, surface.mesh)

    # Subtract from the stored reference, then replay just this comparison from the same maps.
    table = "MOL_vs_DNS_ESP_SRF"
    fields = {"mol_map_id": mol, "rho_map_id": reference.id, "surface_id": surface.id,
              "code_tag": worker_code_tag(address, config, "esp_comparison")}
    comparison, = populate_record(address, table, fields)["ids"]["succeeded"]
    run_grand_cli(config, "client", table, "--record-id", str(comparison), *options)
    expected = potential - reference.values
    values = map_values(address, table + "_File", comparison, surface.mesh)
    np.testing.assert_allclose(values, expected, atol=1e-8)
    return comparison, expected


@pytest.mark.extended
def test_shifted_molecular_map_and_replay(workflow, shared_esp, shifted_comparison):
    # Reset just the comparison and consume the already uploaded input maps.
    comparison, expected = shifted_comparison
    table = "MOL_vs_DNS_ESP_SRF"
    requests.post(f"{workflow.address}/reset/{table}", params={"force": True, "ids": comparison},
                  timeout=10).raise_for_status()
    run_grand_cli(workflow.config, "client", table, "--record-id", str(comparison), "--test",
            "--scratch-dir", str(workflow.config.parent / "scratch"))
    values = map_values(workflow.address, table + "_File", comparison, shared_esp[IsodensitySurfaceRun.tag].mesh)
    np.testing.assert_allclose(values, expected, atol=1e-8)


@pytest.mark.extended
def test_surface_batches(workflow, shared_esp):
    # Fill in missing cumulative ranks on a mesh with an existing comparison.
    surface = shared_esp[IsodensitySurfaceRun.tag]
    reference = shared_esp[DensityESPRun.tag]
    trial = shared_esp[GDMAMapRun.tag]
    options = ["--surface-id", str(surface.id), "--scratch-dir", str(workflow.config.parent / "scratch"), "--test"]
    run_grand_cli(workflow.config, "client", "esp_cmp", *options, "--batch-size", "4", "--num-subworkers", "2")
    maps = get_records(workflow.address, "DMP_ESP_SRF", surface_id=surface.id)
    gdma = [row for row in maps if row["partitioning_id"] == trial.record["partitioning_id"]]
    series, = [row for row in gdma if row["series"]]
    assert [row["id"] for row in gdma if not row["series"]] == [trial.id]
    assert series["rank_mask"] == 63

    # Replaying through the default client reuses both the maps and the differences.
    table = "DMP_vs_DNS_ESP_SRF"
    before = get_records(workflow.address, table, surface_id=surface.id)
    run_grand_cli(workflow.config, "client", "esp_cmp", *options)
    assert get_records(workflow.address, table, surface_id=surface.id) == before
    assert {row["dmp_map_id"] for row in before} == {row["id"] for row in maps}
    for row in before:
        assert row["status"] == RecordStatus.succeeded
        if next(m for m in maps if m["id"] == row["dmp_map_id"])["series"]:
            stats = get_records(workflow.address, table + "_Stats", evaluation_id=row["id"])
            assert {s["molecular"] for s in stats} == {True, False}
            if row["dmp_map_id"] == series["id"]:
                full, = [s for s in stats if not s["molecular"] and s["rank_mask"] == 63]
                assert full["rms"] == pytest.approx(get_record(workflow.address, table + "_Stats",
                    evaluation_id=shared_esp[GDMADifferenceRun.tag].id)["rms"])
            continue
        values = map_values(workflow.address, "DMP_ESP_SRF_File", row["dmp_map_id"], surface.mesh)
        delta = map_values(workflow.address, table + "_File", row["id"], surface.mesh)
        np.testing.assert_allclose(delta, values - reference.values, rtol=1e-6, atol=1e-8)


@pytest.mark.extended
@pytest.mark.xdist_group("storage")
def test_fast_esp_storage(workflow, tmp_path):
    from qcp_objects.objects.grids import TriangulatedSurface, interaction_map

    # Use a separate mesh so the ordinary JSON workflow remains available for comparison.
    address, config = workflow.address, workflow.config
    wave = run_stage(HFWaveFunctionRun(workflow))
    run_stage(GDMARun(workflow))
    surface = IsodensitySurfaceRun(workflow)
    surface.spacing = 0.65
    surface.client_options = ("--no-store-surface-density",)
    surface.populate()
    surface.run()
    mesh_path = tmp_path / "surface.json"
    assert get_record(address, "ISD_SRF_File", surface.id)["file_name"].endswith(".json.xz")
    mesh_path.write_bytes(download(address, "ISD_SRF_File", surface.id))
    mesh = TriangulatedSurface(mesh_path)
    assert mesh.meta.num_bodies == 1 and mesh.meta.genus == 0
    mesh_data = json.loads(mesh_path.read_bytes())
    assert {"vertices", "faces", "_weights", "meta"} <= mesh_data.keys()
    assert "values" not in mesh_data

    # Retain exactly one reference and share each temporary trial across the joined stages.
    fields = dict(surface_id=surface.id, wave_function_id=wave.id,
                  grid_id=quadrature_id(address),
                  code_tag=worker_code_tag(address, config, "density_esp"))
    ref, = populate_record(address, "DNS_ESP_SRF", fields)["ids"]["succeeded"]
    options = ["--no-store-map", "--test", "--scratch-dir", str(config.parent / "scratch")]
    run_grand_cli(config, "client", "esprho", "--record-id", str(ref), "--batch-size", "4", *options)
    run_grand_cli(config, "client", "eval_mupo_esp", "--surface-id", str(surface.id),
                  "--batch-size", "4", "--num-subworkers", "2", "--test",
                  "--scratch-dir", str(config.parent / "scratch"))
    ref_path = tmp_path / "reference.json"
    assert get_record(address, "DNS_ESP_SRF_File", ref)["file_name"].endswith(".json.xz")
    ref_path.write_bytes(download(address, "DNS_ESP_SRF_File", ref))
    assert len(interaction_map.from_values_file(ref_path, mesh).scalars) == len(mesh.vertices)
    reference = json.loads(ref_path.read_bytes())
    assert "scalars" in reference and {"vertices", "faces", "_weights"}.isdisjoint(reference)
    for table, key in (("ISD_SRF", surface.id), ("DNS_ESP_SRF", ref)):
        with open_run_archive(address, table, key) as (archive, root):
            assert not any(name.endswith((".npz", ".json.xz")) for name in archive.getnames())
            payload = json.load(archive.extractfile(f"{root}/results_for_database.json"))
            assert payload["run_data"]["registry_files"][f"{table}_File"].endswith(".npz")
            assert payload["files_for_entries"][f"{table}_File"].endswith(".json.xz")
    for table in ("DMP_ESP_SRF", "DMP_vs_DNS_ESP_SRF", "MOL_ESP_SRF", "MOL_vs_DNS_ESP_SRF"):
        rows = get_records(address, table, surface_id=surface.id)
        assert rows and all(row["status"] == RecordStatus.succeeded for row in rows)
        # One dispatcher call serves multiple cutoffs while each row keeps its own timings.
        summaries = [get_record(address, f"{table}_Run_Summary", row["id"]) for row in rows]
        timings = [json.loads(summary["timing_list"]) for summary in summaries]
        assert any(timing["batch_size"] > 1 for timing in timings)
        assert all(timing["batch_id"] for timing in timings)
        field = "comparison_seconds" if "_vs_" in table else "map_seconds"
        assert all(timing["batch_seconds"] >= timing[field] >= 0 for timing in timings)
        for row in rows:
            assert row["code_tag"].startswith("qcp_density_operations@")
            assert not get_records(address, f"{table}_File", row["id"])
            stats = get_records(address, f"{table}_Stats", evaluation_id=row["id"])
            masks = {s["rank_mask"] for s in stats}
            assert masks == {2 ** n - 1 for n in range(1, max(masks).bit_length() + 1)}
            assert len(stats) == len(masks) * (2 if table.startswith("DMP") else 1)
            if table.startswith("DMP"):
                assert {s["molecular"] for s in stats} == {True, False}
            with open_run_archive(address, table, row["id"]) as (archive, root):
                assert not any(name.endswith((".npz", ".json.xz")) for name in archive.getnames())
                assert f"{root}/results_for_database.json" in archive.getnames()

    # A new client has no registry links and must regenerate this trial from the recorded ranks.
    table = "DMP_vs_DNS_ESP_SRF"
    key = get_records(address, table, surface_id=surface.id)[0]["id"]
    expected = get_records(address, f"{table}_Stats", evaluation_id=key)
    requests.post(f"{address}/reset/{table}", params={"force": True, "ids": key}, timeout=10).raise_for_status()
    run_grand_cli(config, "client", table, "--record-id", str(key), *options)
    assert not get_records(address, f"{table}_File", key)
    assert get_records(address, f"{table}_Stats", evaluation_id=key) == expected

    # Replay a molecular expansion in a separate process, including its nonzero center.
    moments = get_record(address, "Molecular_Multipoles", wfn_id=wave.id, evaluated_through="density")
    fields = dict(molecular_multipoles_id=moments["id"], surface_id=surface.id, rank_mask=7,
                  center_x=0.4, center_y=0., center_z=0., code_tag=worker_code_tag(address, config, "molecular_esp"))
    mol, = populate_record(address, "MOL_ESP_SRF", fields)["ids"]["succeeded"]
    run_grand_cli(config, "client", "MOL_ESP_SRF", "--record-id", str(mol), *options)
    assert not get_records(address, "MOL_ESP_SRF_File", mol)
    fields = dict(mol_map_id=mol, rho_map_id=ref, surface_id=surface.id,
                  code_tag=worker_code_tag(address, config, "esp_comparison"))
    table = "MOL_vs_DNS_ESP_SRF"
    comparison, = populate_record(address, table, fields)["ids"]["succeeded"]
    run_grand_cli(config, "client", table, "--record-id", str(comparison), *options)
    assert get_record(address, f"{table}_Stats", evaluation_id=comparison)["rank_mask"] == 7
    assert not get_records(address, f"{table}_File", comparison)


@pytest.mark.extended
def test_surface_cascades(workflow, shared_esp, shifted_comparison, tmp_path):
    # The deletion snapshot needs polarizability and explicit DMP archives even
    # when the other H₂ tests ran on a different worker.
    run_stage(GracRun(workflow))
    run_stage(MolecularPolarizabilityRun(workflow))
    run_stage(LISAGBasis0Run(workflow))
    part = run_stage(SurfaceMBISRun(workflow))
    surface = shared_esp[IsodensitySurfaceRun.tag]
    database = Path(yaml.safe_load(workflow.config.read_text())["database_file"])
    clone = tmp_path / "snapshot.db"
    with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(clone)) as target:
        source.backup(target)

    with workflow_server(tmp_path, database=clone) as (address, _):
        # Seed dependent rows for the cascade without recomputing their parents.
        wfn = surface.record["wave_function_id"]
        complete_cascade_fixture(address, workflow.conformation["compound_id"], wfn, part.id)
        other, = populate_record(address, "ISD_SRF", {"wave_function_id": wfn, "relative_refinement_prc": 0.5,
                                 "code_tag": surface.record["code_tag"]})["ids"]["succeeded"]
        # Cover equivalent center selectors on both source types without launching additional workers.
        source = get_record(address, "Molecular_Multipoles", wfn_id=wfn, evaluated_through="density")
        for parent in ({"molecular_multipoles_id": source["id"]}, {"distributed_multipoles_id": native_moments(address, part.id)["id"]}):
            for center in ({}, {"center_x": 0.4, "center_y": 0., "center_z": 0.}):
                fields = {**parent, "surface_id": surface.id, "code_tag": surface.record["code_tag"], "rank_mask": 7}
                ids = populate_record(address, "MOL_ESP_SRF", {**fields, **center})["ids"]
                key, = ids["succeeded"] or ids["omitted"]
                row = get_record(address, "MOL_ESP_SRF", key)
                repeat = populate_record(address, "MOL_ESP_SRF", {**fields, "expansion_center": row["expansion_center"]})
                assert repeat["ids"]["omitted"] == [key]

        verify_table_cascades(tmp_path / "cascade-cases", clone)
        requests.post(f"{address}/delete/ISD_SRF", params={"force": True, "filters": f"id--{surface.id}"},
                      timeout=10).raise_for_status()
        for table in ("DNS_ESP_SRF", "DMP_ESP_SRF", "DMP_vs_DNS_ESP_SRF", "MOL_ESP_SRF", "MOL_vs_DNS_ESP_SRF"):
            assert not get_records(address, table, surface_id=surface.id)
        assert get_record(address, "ISD_SRF", other)["id"] == other
        assert get_record(address, "KLD", partitioning_id=part.id, grid_id=part.record["grid_id"])["status"] == RecordStatus.succeeded


@pytest.mark.extended
def test_esp_checkpoint_forwarded_to_kld(workflow, shared_esp, tmp_path):
    from orm_import.database_declaration import DNS_ESP_SRF
    from server_external.client.workflow import claim_surface_kld
    from server_external.client.registry import ChainRegistry
    from server_external.client.util import get_python_exc_and_script

    # Replay the handoff against the completed jobs with a small staged density file.
    partition = run_stage(SurfaceMBISRun(workflow))
    reference = DNS_ESP_SRF(**shared_esp[DensityESPRun.tag].record)
    command = get_python_exc_and_script(str(workflow.config), "qcp_dens")
    registry = ChainRegistry(workflow.address, tmp_path, commands={"qcp_dens": command})
    sampled = tmp_path / f"density-{reference.id}.npz"
    np.savez(sampled, density=[1.0], weights=[1.0])
    assert list(claim_surface_kld(registry, reference.surface_id, reference)) == []

    # Only the same wave function and grid may receive this exact file.
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    part = ElectrostaticPartitioning(**partition.record)
    forwarded = registry.density_for_kld(part, reference.grid_id, inputs)
    assert forwarded.samefile(sampled)
    assert registry.density_for_kld(part, "different-grid", inputs) is None


@pytest.mark.extended
def test_partition_batches(water_workflow):
    from orm_import.database_declaration import grid_setup

    # Two distinct fits share a single checkpoint. Use one subprocess to exercise sequential batching.
    parent = run_stage(WaterCamCASPCheckpoint(water_workflow))
    address, config = parent.address, parent.config
    tag = worker_code_tag(address, config, "horton")
    ids = []
    for points in (45, 55):
        grid = grid_setup.from_horton_grid({"radial": {"scheme": "treutler-ahlrichs", "points": points},
                                          "angular": {"scheme": "fixed", "points": 110}})
        populate_record(address, "grid_setup", grid.model_dump(mode="json"))
        fit = dict(method="MBIS", wave_function_id=parent.id, grid_id=grid.grid_hash, code_tag=tag)
        ids.extend(populate_record(address, "ElectrostaticPartitioning", fit)["ids"]["succeeded"])
    assert len(ids) == 2

    # Complete each table before the next, reusing the matching density per parent.
    run_grand_cli(config, "client", "part", "Distributed_Multipoles", "kld", "--method", "MBIS",
            "--record-id", *map(str, ids), "--batch-size", "10", "--test",
            "--scratch-dir", str(config.parent / "scratch"))
    for key in ids:
        fit = get_record(address, "ElectrostaticPartitioning", key)
        moments = get_records(address, "Distributed_Multipoles", partitioning_id=key)
        kld = get_record(address, "KLD", partitioning_id=key)
        assert len(moments) == 2
        assert all(row["status"] == RecordStatus.succeeded for row in [fit, kld, *moments])
        assert kld["grid_id"] == fit["grid_id"]
        summary = get_record(address, "KLD_Run_Summary", kld["id"])
        assert "load_density_checkpoint" in json.loads(summary["timing_list"])
