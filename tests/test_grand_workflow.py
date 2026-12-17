"""Live H₂ and H₂O calculations sharing a database and run-file storage."""

import json
from fcntl import LOCK_EX, flock
from functools import partial
from pathlib import Path
from shlex import join
from shutil import rmtree
from unittest.mock import patch

import numpy as np
import pytest
import requests
import yaml
from orm_import.qcAPI_database import RecordStatus
from orm_import.database_declaration import Distributed_Multipoles, ElectrostaticPartitioning, grid_setup
from qcp_global_utils.shell_processes.execution import run_shell_command
from qcp_objects.objects.properties import MolecularMultipoleMoments, convert_multipoles
from server_external.client.util import get_python_exc_and_script

from workflow_runs import (
    DFTWaveFunctionRun, DensityESPRun, GDMADifferenceRun, GDMAMapRun, GDMARun, HFWaveFunctionRun,
    IsodensitySurfaceRun, KLDRun, LISARun, MBISDifferenceRun, MBISMapRun, MBISRun, MolecularPolarizabilityRun,
    LISAGBasis0Run, WaterDipoleRun, WaterSmokeDipoleRun, WaterLISAGBasis0Run, WaterMBISRun,
)
from workflow_warnings import warning_report
from workflow_utils import (
    H2_INPUT, H2_INCHIKEY, H2_MBIS_KLD, Workflow, get_record, get_records, map_values, run_cli, populate_geometry, populate_water_geometry, populate_wave_function, require_workers, run_stage,
    version_only_worker, worker_environment, workflow_server,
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


def test_requires_completed_partitioning(grand_run_dir):
    # An unavailable prerequisite must stop the stage before it contacts a worker or the API.
    workflow = Workflow("unused", grand_run_dir, {}, {})
    with pytest.raises(AssertionError, match=f"{KLDRun.tag} requires completed stages: {MBISRun.tag}"):
        run_stage(KLDRun(workflow))
    assert not workflow.completed


@pytest.fixture(scope="module")
def workflow(grand_run_dir, worker_environment, h2_case, pytestconfig):
    # Share calculated data across all downstream branches.
    with workflow_server(grand_run_dir / "scratch", worker_environment, database=grand_run_dir / "grand.db",
                         storage_dir=grand_run_dir / "storage") as (address, config):
        conf = populate_geometry(address, config, h2_case)
        yield Workflow(address, config, worker_environment, conf, full=pytestconfig.getoption("--full"))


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
    return Workflow(workflow.address, workflow.config, workflow.workers, water, full=workflow.full)


def test_water_dipole(water_workflow):
    water = water_workflow.conformation
    stage = WaterDipoleRun if water_workflow.full else WaterSmokeDipoleRun
    run = run_stage(stage(water_workflow))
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

    # The minimal-basis smoke test checks the unit scale. The full DFT reference is tighter.
    dipole_norm = np.linalg.norm(dipole)
    assert dipole_norm == pytest.approx(reference_norm, rel=0.02 if water_workflow.full else 0.15)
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
        np.testing.assert_allclose(total.tensor_elements[first:last], expected, atol=1e-4, rtol=0,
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
    run_stage(MBISRun(workflow))
    kld = run_stage(KLDRun(workflow))
    assert np.isfinite(kld.record["KLD"]) and kld.record["KLD"] > 0
    if workflow.full:
        assert kld.record["KLD"] == pytest.approx(H2_MBIS_KLD, rel=1e-5)


@pytest.mark.parametrize("partition,trial,difference", [
    pytest.param(MBISRun, MBISMapRun, MBISDifferenceRun, marks=pytest.mark.extended),
    (GDMARun, GDMAMapRun, GDMADifferenceRun),
], ids=[MBISRun.tag, GDMARun.tag])
def test_esp_difference(workflow, partition, trial, difference):
    for stage in (MolecularPolarizabilityRun, partition, IsodensitySurfaceRun, DensityESPRun, trial, difference):
        run_stage(stage(workflow))


def test_molecular_surface_maps(workflow):
    # Reuse the checkpoint, surface and density reference already verified for this geometry.
    run_stage(MolecularPolarizabilityRun(workflow))
    surface = run_stage(IsodensitySurfaceRun(workflow))
    reference = run_stage(DensityESPRun(workflow))
    run_cli(workflow.config, "client", reference.table, "DMP_ESP_SRF", "MOL_ESP_SRF",
            "DMP_vs_DNS_ESP_SRF", "MOL_vs_DNS_ESP_SRF",
            "--record-id", str(reference.id), "--target_dir", str(workflow.config.parent / "scratch"),
            "--test", "--delay", "0.2")

    # Each Psi4 result should have a molecular expansion and a signed error on this exact mesh.
    parents = get_records(workflow.address, "Molecular_Multipoles", wfn_id=surface.record["wave_function_id"])
    maps = get_records(workflow.address, "MOL_ESP_SRF", surface_id=surface.id)
    assert parents and {row["id"] for row in parents} == {
        row["molecular_multipoles_id"] for row in maps if row["molecular_multipoles_id"] is not None}
    # Verify one map per cumulative cutoff of each actual source, including both DMP families.
    site_maps = get_records(workflow.address, "DMP_ESP_SRF", surface_id=surface.id)
    for source_id in {row["partitioning_id"] for row in site_maps}:
        ranks = get_record(workflow.address, "Distributed_Multipoles", source_id)["ranks"]
        cutoffs = [sum(1 << r for r in ranks if r <= rank) for rank in sorted(ranks) if rank <= 5]
        for rows, key in ((site_maps, "partitioning_id"), (maps, "distributed_multipoles_id")):
            assert sorted(row["rank_mask"] for row in rows if row[key] == source_id) == cutoffs
    for source in parents:
        highest = max(source["ranks"])
        assert sorted(row["rank_mask"] for row in maps if row["molecular_multipoles_id"] == source["id"]) == [
            (1 << (r + 1)) - 1 for r in range(highest + 1)]
    for row in site_maps:
        comparison = get_record(workflow.address, "DMP_vs_DNS_ESP_SRF", dmp_map_id=row["id"], rho_map_id=reference.id)
        assert row["status"] == comparison["status"] == 1
    for row in maps:
        assert row["status"] == 1
        values = map_values(workflow.address, "MOL_ESP_SRF_File", row["id"], surface.mesh)
        comparison = get_record(workflow.address, "MOL_vs_DNS_ESP_SRF", mol_map_id=row["id"], rho_map_id=reference.id)
        assert comparison["status"] == 1
        stats = get_record(workflow.address, "MOL_vs_RHO_ESP_SURFACE_STA", comparison["id"])
        assert stats == get_record(workflow.address, "MOL_vs_DNS_ESP_SRF_Stats", comparison["id"])
        error = map_values(workflow.address, "MOL_vs_DNS_ESP_SRF_File", comparison["id"], surface.mesh)
        np.testing.assert_allclose(error, values - reference.values, atol=1e-8)


@pytest.mark.extended
def test_cli_populate_surface_and_run_map_chain(workflow, tmp_path):
    # Select one checkpoint and a fresh surface recipe through the population CLI.
    parent = run_stage(MolecularPolarizabilityRun(workflow))
    run_stage(GDMARun(workflow))
    recipe = {"wave_function_id": [parent.wfn_id], "spacing": 0.7, "relative_refinement_prc": 0.02}
    inputs = tmp_path / "surface.yaml"
    inputs.write_text(yaml.safe_dump({"records": [recipe]}))
    run_cli(workflow.config, "populate", "ISD_SRF", "--files", str(inputs))
    surface = get_record(workflow.address, "ISD_SRF", spacing=0.7)
    assert surface["wave_function_id"] == parent.wfn_id and surface["relative_refinement_prc"] == 0.02
    assert surface["status"] == RecordStatus.pending

    # Start at the pending mesh without supplying a record ID or populating any maps.
    stages = ("DNS_ESP_SRF", "DMP_ESP_SRF", "MOL_ESP_SRF", "DMP_vs_DNS_ESP_SRF", "MOL_vs_DNS_ESP_SRF")
    selection = {"surface_id": surface["id"]}
    assert all(not get_records(workflow.address, stage, **selection) for stage in stages)
    run_cli(workflow.config, "client", "ISD_SRF", *stages, "--test", "--delay", "0.2")
    assert get_record(workflow.address, "ISD_SRF", surface["id"])["status"] == RecordStatus.succeeded
    rows = {stage: get_records(workflow.address, stage, **selection) for stage in stages}
    for stage, records in rows.items():
        assert records and all(row["status"] == RecordStatus.succeeded for row in records), stage

    # Every trial on this mesh must have a signed difference against every density reference.
    for trial, difference, key in ((stages[1], stages[3], "dmp_map_id"), (stages[2], stages[4], "mol_map_id")):
        assert {(row[key], row["rho_map_id"]) for row in rows[difference]} == {
            (row["id"], ref["id"]) for row in rows[trial] for ref in rows["DNS_ESP_SRF"]
        }


@pytest.mark.extended
def test_cli_populate_density_esp_with_selected_grid(workflow, tmp_path):
    # Register two candidate grids, then select only one in the ESP population file.
    run_stage(MolecularPolarizabilityRun(workflow))
    surface = run_stage(IsodensitySurfaceRun(workflow))
    grids = [grid_setup(radial_points=n) for n in (77, 79)]
    inputs = tmp_path / "inputs.yaml"
    inputs.write_text(yaml.safe_dump({"records": [grid.model_dump(mode="json") for grid in grids]}))
    run_cli(workflow.config, "populate", "grid_setup", "--files", str(inputs))
    selection = {"surface_id": surface.id, "grid_id": grids[0].grid_hash}
    inputs.write_text(yaml.safe_dump({"records": [selection]}))
    for _ in range(2):
        run_cli(workflow.config, "populate", "DNS_ESP_SRF", "--files", str(inputs))
    reference = get_record(workflow.address, "DNS_ESP_SRF", **selection)
    assert reference["status"] == RecordStatus.pending

    # Execute the selected row and verify the unselected grid received no job.
    run_cli(workflow.config, "client", "DNS_ESP_SRF", "--record-id", str(reference["id"]), "--test", "--delay", "0.2")
    assert get_record(workflow.address, "DNS_ESP_SRF", **selection)["status"] == RecordStatus.succeeded
    assert not get_records(workflow.address, "DNS_ESP_SRF", surface_id=surface.id, grid_id=grids[1].grid_hash)


def test_populate_density_trial_grids(workflow):
    # Read the catalog from the same environment as the configured density worker.
    require_workers(workflow.workers, "qcp_dens")
    python, _ = get_python_exc_and_script(str(workflow.config), "qcp_dens")
    command = join([python, "-I", "-m", "qcp_density_operations.trial_grids"])
    catalog = json.loads(run_shell_command(command, stdout_file=None, stderr_file=None)["stdout"])
    assert isinstance(catalog, dict) and catalog

    # Convert both density-controller options and nested molecular grids to ORM rows.
    recipes = {}
    for name, config in catalog.items():
        assert isinstance(config, dict) and config, name
        try:
            row = grid_setup.from_horton_grid(config) if "radial" in config else grid_setup.from_density_grid(**config)
        except ValueError as error:
            pytest.fail(f"Invalid qcp_dens trial grid {name!r}: {error}")
        recipes[name] = row.model_dump(mode="json")

    # Populate every named recipe, including any aliases that share a grid hash.
    url = f"{workflow.address}/populate/grid_setup"
    payload = {"records": list(recipes.values())}
    for attempt in range(2):
        response = requests.post(url, json=payload, timeout=30)
        response.raise_for_status()
        counts = response.json()["counts"]
        assert counts["populated"] + counts["already_there"] == len(recipes)
        if attempt:
            assert counts["already_there"] == len(recipes)

    # Verify the persisted settings for each trial, including the angular cap and rotation.
    stored = {row["grid_hash"]: row for row in get_records(workflow.address, "grid_setup")}
    for name, recipe in recipes.items():
        assert stored[recipe["grid_hash"]] == recipe, name
