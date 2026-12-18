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
    IsodensitySurfaceRun, LISARun, MBISRun, MolecularPolarizabilityRun,
    LISAGBasis0Run, WaterDipoleRun, WaterLISAGBasis0Run, WaterMBISRun,
)
from workflow_warnings import warning_report
from workflow_utils import (
    H2_INPUT, H2_INCHIKEY, Workflow, get_record, get_records, populate_geometry, populate_water_geometry, populate_wave_function, run_stage,
    complete_cascade_fixture, map_values, populate_record, run_cli, verify_table_cascades,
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
    # Serialize runs so a second pytest process cannot erase an active workflow.
    module = Path(__file__).resolve()
    directory = module.with_name("grand_test")
    with module.open("rb") as lock:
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
def workflow(grand_run_dir, worker_environment, h2_case):
    # Share calculated data across all downstream branches.
    with workflow_server(grand_run_dir / "scratch", worker_environment, database=grand_run_dir / "grand.db",
                         storage_dir=grand_run_dir / "storage") as (address, config):
        conf = populate_geometry(address, config, h2_case)
        yield Workflow(address, config, worker_environment, conf)


@pytest.mark.extended
@pytest.mark.parametrize("run", [HFWaveFunctionRun, DFTWaveFunctionRun], ids=lambda run: run.tag)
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
    sites = Distributed_Multipoles(**get_record(address, "Distributed_Multipoles", partitioning.id)).to_object()
    total = sites.get_total_moments(density["expansion_center"], center_units=density["length_units"])
    assert total.ranks == [0, 1, 2, 3, 4, 5] and total.representation == "S"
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
        np.testing.assert_allclose(total.tensor_elements[first:last], expected, atol=0.01, rtol=0,
                                   err_msg=f"Water {partition.tag} rank {rank} differs from the density result")


def test_molecular_checkpoint(workflow):
    pol = run_stage(MolecularPolarizabilityRun(workflow))
    assert max(json.loads(pol.record["tensor_elements"])) == pytest.approx(3.0663, rel=1e-3)


@pytest.mark.parametrize("stage,exponents", [
    pytest.param(LISARun, [32, 16, 8, 4, 2, 1, 0.5, 0.25, 0.125], marks=pytest.mark.extended),
    (LISAGBasis0Run, [5.672, 1.505, 0.5308, 0.2204]),
], ids=["set2-11-ravqz", "gbasis0"])
def test_lisa_weights(workflow, stage, exponents):
    run_stage(MolecularPolarizabilityRun(workflow))
    lisa = run_stage(stage(workflow))

    # Check the fitted basis on each H atom against its published or bundled exponents.
    assert lisa.weights["functions_per_site"].split() == [str(len(exponents))] * 2
    for field, expected in (("decay_orders", [2.0] * len(exponents)), ("decay_factors", exponents)):
        sites = lisa.weights[field].split("|")
        assert len(sites) == 2
        for site in sites:
            assert [float(value) for value in site.split(";")] == pytest.approx(expected)


def test_mbis_kld(workflow):
    run_stage(MolecularPolarizabilityRun(workflow))
    part = run_stage(MBISRun(workflow))

    # Reuse the KLD computed from Horton's density on the partitioning grid.
    kld = get_record(workflow.address, "KLD", partitioning_id=part.id, grid_id=part.record["grid_id"])
    assert np.isfinite(kld["KLD"]) and kld["KLD"] > 0


@pytest.fixture(scope="module")
def shared_esp(workflow):
    # Carry one mesh, one density reference and one GDMA trial through the signed comparison.
    for stage in (MolecularPolarizabilityRun, GDMARun, IsodensitySurfaceRun, DensityESPRun,
                  GDMAMapRun, GDMADifferenceRun):
        run_stage(stage(workflow))

    return workflow.completed


def test_esp_difference(workflow, shared_esp):
    # Guard against accidentally expanding any stage across the other registered parents.
    surface_id = shared_esp[IsodensitySurfaceRun.tag].id
    for table in ("DNS_ESP_SRF", "DMP_ESP_SRF", "DMP_vs_DNS_ESP_SRF"):
        assert len(get_records(workflow.address, table, surface_id=surface_id)) == 1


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
    options = ["--target_dir", str(config.parent / "scratch"), "--test"]
    run_cli(config, "client", "MOL_ESP_SRF", "--record-id", str(mol), *options)
    row = get_record(address, "MOL_ESP_SRF", mol)
    np.testing.assert_allclose(row["expansion_center"], [0.4, 0., 0.])
    potential = map_values(address, "MOL_ESP_SRF_File", mol, surface.mesh)

    # Subtract from the stored reference, then replay just this comparison from the same maps.
    table = "MOL_vs_DNS_ESP_SRF"
    fields = {"mol_map_id": mol, "rho_map_id": reference.id, "surface_id": surface.id,
              "code_tag": worker_code_tag(address, config, "esp_comparison")}
    comparison, = populate_record(address, table, fields)["ids"]["succeeded"]
    run_cli(config, "client", table, "--record-id", str(comparison), *options)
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
    run_cli(workflow.config, "client", table, "--record-id", str(comparison), "--test",
            "--target_dir", str(workflow.config.parent / "scratch"))
    values = map_values(workflow.address, table + "_File", comparison, shared_esp[IsodensitySurfaceRun.tag].mesh)
    np.testing.assert_allclose(values, expected, atol=1e-8)


@pytest.mark.extended
def test_surface_cascades(workflow, shared_esp, shifted_comparison, tmp_path):
    # Exercise deletion on a private snapshot, including when this test is selected alone.
    run_stage(HFWaveFunctionRun(workflow))
    part = run_stage(MBISRun(workflow))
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
        for parent in ({"molecular_multipoles_id": source["id"]}, {"distributed_multipoles_id": part.id}):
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
    from server_external.client.main import claim_surface_kld
    from server_external.client.registry import ChainRegistry
    from server_external.client.util import get_python_exc_and_script

    # Replay the handoff against the completed jobs with a small staged density file.
    partition = run_stage(MBISRun(workflow))
    reference = DNS_ESP_SRF(**shared_esp[DensityESPRun.tag].record)
    command = get_python_exc_and_script(str(workflow.config), "qcp_dens")
    registry = ChainRegistry(workflow.address, tmp_path, commands={"qcp_dens": command})
    sampled = tmp_path / f"density-{reference.grid_id}.npz"
    np.savez(sampled, density=[1.0], weights=[1.0])
    assert list(claim_surface_kld(registry, reference.surface_id, reference)) == []

    # Only the same wave function and grid may receive this exact file.
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    part = ElectrostaticPartitioning(**partition.record)
    forwarded = registry.density_for_kld(part, reference.grid_id, inputs)
    assert forwarded.samefile(sampled)
    assert registry.density_for_kld(part, "different-grid", inputs) is None
