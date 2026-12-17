"""Populate, execute and verify individual jobs in the grand workflow."""

import json
from pathlib import Path

import numpy as np
import pytest
import yaml
from qcp_orm.linked_tables import linked_tables as models
from qcp_objects.convention.multipolar_ordering import CartesianComponentOrder
from qcp_objects.objects.properties import DistributedMultipoleMoments
from run_routines.part.run_partitioning import HORTON_MANIFESTS

from orm_import.qcAPI_database import RecordStatus
from orm_import.database_declaration import ElectrostaticPartitioning
from workflow_utils import (
    MOLPOL_INPUT, download, get_record, get_records, map_values, open_run_archive,
    populate_record, run_cli, worker_code_tag,
)


class IndividualRun:
    tag: str
    description: str
    table: str
    worker: str
    requires: tuple[str, ...] = ()
    client_options: tuple[str, ...] = ()
    client_property: str | None = None

    def __init__(self, workflow):
        self.workflow = workflow
        self.address = workflow.address
        self.config = workflow.config
        self.completed = workflow.completed

    def inputs(self):
        raise NotImplementedError

    def populate(self):
        # Repeating the same scientific job must resolve to the original row.
        self.fields = self.inputs()
        self.fields["code_tag"] = worker_code_tag(self.address, self.config, self.worker)
        first = populate_record(self.address, self.table, self.fields)
        repeat = populate_record(self.address, self.table, self.fields)
        assert repeat["ids"]["omitted"] == first["ids"]["succeeded"]
        self.id, = first["ids"]["succeeded"]

    def run(self):
        # Identify the exact pending row and run the worker through its public CLI.
        pending = (get_record(self.address, self.table, self.id) if hasattr(self, "id")
                   else get_record(self.address, self.table, **self.fields))
        assert pending["status"] == RecordStatus.pending, pending
        self.id = pending["id"]
        run_cli(self.config, "client", self.client_property or self.table, "--target_dir", str(self.config.parent / "scratch"),
                "--record-id", str(self.id), "--delay", "0.5", "--test", "--keep-workdir", *self.client_options)

    def check(self):
        # Every executed job must succeed and retain its inputs, timings and archive.
        self.record = get_record(self.address, self.table, self.id)
        assert self.record["status"] == RecordStatus.succeeded, self.record
        for key, expected in self.fields.items():
            actual = self.record[key]
            if key == "settings":
                actual = json.loads(actual)
            assert actual == expected, key
        with open_run_archive(self.address, self.table, self.id) as (archive, directory):
            payload = json.load(archive.extractfile(f"{directory}/results_for_database.json"))

        # Every reported job warning must survive upload to both the archive and the ORM row.
        summary = get_record(self.address, f"{self.table}_Run_Summary", self.id)
        assert summary["total_time"] > 0
        archived = payload["run_info"]["warnings"]
        # A joined client emits diagnostics from both independently archived jobs.
        observed = set(archived)
        if self.client_property == "part":
            kld = get_record(self.address, "KLD", partitioning_id=self.id, grid_id=self.record["grid_id"])
            with open_run_archive(self.address, "KLD", kld["id"]) as (archive, directory):
                kld_payload = json.load(archive.extractfile(f"{directory}/results_for_database.json"))
                observed.update(kld_payload["run_info"]["warnings"])
        assert self.reported_warnings <= observed
        assert len(archived) == len(set(archived))
        assert summary["warnings"] == "\n".join(archived)
        self.check_result()

    def check_result(self):
        raise NotImplementedError


class HFWaveFunctionRun(IndividualRun):
    tag = "hf-wave-function"
    description = "Compute an HF checkpoint and verify its density-derived molecular moments."
    table = "Wave_Function"
    worker = "run_psi4"
    method = "hf"
    basis = "cc-pvdz"  # The finite-field job produces the HF/STO-3G checkpoint.

    def populate(self):
        # Queue a standalone single point at this method.
        wfn_id = self.workflow.queue_wave_function(self.method, self.basis)
        self.fields = {"id": wfn_id}

    def check_result(self):
        # A non-perturbative single point delivers its molecular moments alongside its checkpoint.
        assert np.isfinite(self.record["energy"])
        producer = get_record(self.address, "Code", self.record["code_tag"])
        assert producer["code"] == self.worker and producer["reported_version"]
        assert download(self.address, "FCHK_File", self.id)
        moments = get_record(self.address, "Molecular_Multipoles", wfn_id=self.id, evaluated_through="density")
        assert moments["side_result_from"] == f"{self.table}%{self.id}"
        assert moments["ranks"] and 1 in moments["ranks"]
        assert len(moments["multipoles"]) > 0 and np.isfinite(moments["multipoles"]).all()
        assert moments["expansion_center_type"] == "CONC"
        assert moments["traceless"] is False

        # Compare with the standalone worker output, including a physical tensor component.
        with open_run_archive(self.address, self.table, self.id) as (archive, directory):
            storage, = (m for m in archive if m.name.startswith(f"{directory}/STORAGE_") and m.name.endswith(".yaml"))
            report = yaml.safe_load(archive.extractfile(storage))

        # Check that the database preserves measured CPU fractions, including zero parallel time.
        usage = report["about_the_run"]["resource_usage"]
        summary = get_record(self.address, "Wave_Function_Run_Summary", self.id)
        assert summary["production_time"] == pytest.approx(usage["real_time"])
        for mode in ("idle", "serial", "parallel"):
            assert summary[f"frac_{mode}"] == pytest.approx(usage["time_ratios"][mode])

        stored = report["results"]
        components = stored["MolMoms_from_dens"]
        assert sorted(moments["ranks"]) == sorted({len(key) for key in components})
        np.testing.assert_allclose(moments["expansion_center"], stored["properties"]["expansion_center"])
        assert moments["ranks"][0] == 1
        # Compare every stored Cartesian component to the worker's independently labelled value.
        order = CartesianComponentOrder.LOWER_TRIANGULAR
        expected = [components[label] for rank in moments["ranks"] for label in order.labels(rank)]
        np.testing.assert_allclose(moments["multipoles"], expected)


class DFTWaveFunctionRun(HFWaveFunctionRun):
    tag = "dft-wave-function"
    description = "Compute a PBE checkpoint and verify its density-derived molecular moments."
    method = "pbe"
    basis = "sto-3g"


class WaterDipoleRun(DFTWaveFunctionRun):
    tag = "water-dipole"
    description = "Compute the gas-phase water dipole at its experimental geometry."
    method = "pbe0"
    basis = "aug-cc-pvtz"


class WaterSmokeDipoleRun(WaterDipoleRun):
    method = "hf"
    basis = "sto-3g"


class MolecularPolarizabilityRun(IndividualRun):
    tag = "molecular-polarizability"
    description = "Compute the finite-field polarizability, molecular moments and shared checkpoint."
    table = "Molecular_Polarizability"
    worker = "run_psi4"

    def populate(self):
        # Limit the finite-field request to this workflow's geometry and wave function.
        self.wfn_id = self.workflow.queue_wave_function()
        settings = yaml.safe_load(MOLPOL_INPUT.read_text())
        settings["ids"] = [self.wfn_id]
        inputs = self.config.parent / "molpol.yaml"
        inputs.write_text(yaml.safe_dump(settings))
        run_cli(self.config, "populate", self.table, "--files", str(inputs))
        self.fields = {"wfn_id": self.wfn_id}

    def check_result(self):
        # The polarizability run owns the summary for its checkpoint and molecular moments.
        moments = get_record(self.address, "Molecular_Multipoles", wfn_id=self.wfn_id, evaluated_through="energy")
        assert len(moments["multipoles"]) > 0 and np.isfinite(moments["multipoles"]).all()
        source = f"{self.table}%{self.id}"
        assert moments["side_result_from"] == source
        wave_function = get_record(self.address, "Wave_Function", self.wfn_id)
        assert wave_function["side_result_from"] == source
        assert wave_function["code_tag"] == self.record["code_tag"]

        # Each completed side job exposes the producer's stored archive through its own file table.
        archive = download(self.address, "Molecular_Polarizability_Run_Files", self.id)
        assert download(self.address, "Wave_Function_Run_Files", self.wfn_id) == archive
        for side in get_records(self.address, self.table, side_result_from=source):
            assert download(self.address, "Molecular_Polarizability_Run_Files", side["id"]) == archive
        assert get_records(self.address, "Wave_Function_Run_Summary", self.wfn_id) == []
        assert download(self.address, "FCHK_File", self.wfn_id)


class PartitioningRun(IndividualRun):
    table = ElectrostaticPartitioning.__name__
    requires = (MolecularPolarizabilityRun.tag,)
    method: str
    family: str

    def inputs(self):
        # The checkpoint comes from a standalone wave function or a polarizability job.
        parent = self.completed[self.requires[0]]
        return {"wave_function_id": parent.record.get("wfn_id", parent.id), "method": self.method}

    def check_result(self):
        # Each site must have moments and the downloadable MOM file must exist.
        assert self.record["family"] == self.family
        moments = get_record(self.address, "Distributed_Multipoles", self.id)
        assert len(moments["site_coordinates"]) == len(json.loads(moments["multipoles"])) > 0
        assert download(self.address, "MOM_File", self.id)


def check_worker_usage(summary, usage):
    # Check the persisted measurements, including genuine zero parallel or idle time.
    ratios = usage["time_ratios"]
    assert sum(ratios.values()) == pytest.approx(1, abs=0.01)
    for mode in ("idle", "serial", "parallel"):
        assert 0 <= ratios[mode] <= 1
        assert summary[f"frac_{mode}"] == pytest.approx(ratios[mode])
    assert summary["production_time"] == pytest.approx(usage["real_time"])
    assert summary["mem_use_max"] == pytest.approx(usage["peak_memory"])
    assert summary["load_total_max"] == pytest.approx(usage["max_loads"]["cpu_total"])


class MBISRun(PartitioningRun):
    tag = "mbis"
    description = "Partition the density with MBIS and check the fitted ISA weights."
    method = "MBIS"
    family = "stockholder"
    worker = "horton"
    client_options = ("--num_threads", "4", "--memory", "4")
    client_property = "part"
    # The independent full-suite MBIS reference used this quadrature for the fit.
    full_grid = {"radial": {"scheme": "exponential", "points": 200},
                 "angular": {"scheme": "pruned", "preset": "ultrafine"}}

    def inputs(self):
        # Register the integration grid used for the stockholder fit.
        smoke_grid = {"radial": {"scheme": "treutler-ahlrichs", "points": 60},
                      "angular": {"scheme": "pruned", "preset": "insane"}}
        grid = models.grid_setup.from_horton_grid(self.full_grid if self.workflow.full else smoke_grid)
        populate_record(self.address, "grid_setup", grid.model_dump(mode="json"))
        return {**super().inputs(), "grid_id": grid.grid_hash}

    def check_result(self):
        super().check_result()
        # Check the archived worker input against the registered grid.
        with open_run_archive(self.address, self.table, self.id) as (archive, directory):
            worker_input = yaml.safe_load(archive.extractfile(f"{directory}/horton.yaml"))
            manifest_name = next(name for name in HORTON_MANIFESTS if f"{directory}/{name}" in archive.getnames())
            manifest = yaml.safe_load(archive.extractfile(f"{directory}/{manifest_name}"))
            if self.method == "LISA" and self.client_property == "part":
                derivatives = manifest["files"]["kld_derivatives"]
                fitted_kld = yaml.safe_load(archive.extractfile(f"{directory}/{derivatives}"))["kld"]
        summary = get_record(self.address, f"{self.table}_Run_Summary", self.id)
        timing = json.loads(summary["timing_list"])
        assert timing == manifest["timings"]
        check_worker_usage(summary, manifest["resource_usage"]["whole_run"])
        assert worker_input["lmax"] == manifest["settings"]["lmax"] == 5
        self.check_mom_round_trip()
        requested_grid = models.grid_setup.from_horton_grid(worker_input["grid"])
        assert requested_grid.grid_hash == self.record["grid_id"]
        assert worker_input["hardware_setup"] == {"num_threads": 4, "memory_limit": str(4 * 1024**3)}
        self.weights = get_record(self.address, "ISA_Weights", self.id)
        assert self.weights["types_of_sites"].split() == self.workflow.conformation["elements"].split()

        # Check the same-grid KLD consumed Horton's density and completed both atomic decompositions.
        if self.client_property == "part":
            joined = get_record(self.address, "KLD", partitioning_id=self.id, grid_id=self.record["grid_id"])
            assert joined["status"] == RecordStatus.succeeded
            assert joined["KLD"] == pytest.approx(sum(joined["KLD_local"]))
            assert len(joined["KLD_local_aniso"]) == self.workflow.conformation["num_nuclei"]
            with open_run_archive(self.address, "KLD", joined["id"]) as (archive, directory):
                config = yaml.safe_load(archive.extractfile(f"{directory}/KLD.yaml"))
                result = yaml.safe_load(archive.extractfile(f"{directory}/RESULTS_KLD.yaml"))
            assert Path(config["density_file"]).name == Path(manifest["files"]["density"]).name
            assert config["hardware_setup"] == worker_input["hardware_setup"]
            assert result["timings"]["load_density_checkpoint"] >= 0
            assert "evaluate_density" not in result["timings"]
            kld_summary = get_record(self.address, "KLD_Run_Summary", joined["id"])
            check_worker_usage(kld_summary, result["resource_usage"])
            if self.method == "LISA":
                assert joined["KLD"] == pytest.approx(fitted_kld, abs=1e-8)


    def check_mom_round_trip(self):
        # Read the original Horton MOM and reconstruct an independent object from the API row.
        original_path = self.config.parent / f"horton-{self.id}.mom"
        original_path.write_bytes(download(self.address, "MOM_File", self.id))
        original = DistributedMultipoleMoments(original_path)
        stored = models.Distributed_Multipoles(**get_record(self.address, "Distributed_Multipoles", self.id))
        restored = stored.to_object()

        # Export and reread through the public ORIENT writer and MOM reader.
        database = Path(yaml.safe_load(self.config.read_text())["database_file"])
        exports = database.parent / "moment_round_trip"
        exports.mkdir(exist_ok=True)
        output = exports / f"{self.method}-{self.id}.mom"
        restored.write_orient_moment_file(str(output), decimal_places=17)
        reread = DistributedMultipoleMoments(output)
        for candidate in (restored, reread):
            assert candidate.atom_types == original.atom_types
            assert candidate.length_units == original.length_units
            np.testing.assert_allclose(candidate.atom_coordinates, original.atom_coordinates, rtol=0, atol=1e-14)
            for expected, actual in zip(original.spherical_moments, candidate.spherical_moments, strict=True):
                for rank in range(6):
                    tag = original.tag_to_rank[rank]
                    assert len(actual[tag]) == 2 * rank + 1
                    np.testing.assert_allclose(actual[tag], expected[tag], rtol=0, atol=1e-14)


class WaterMBISRun(MBISRun):
    requires = (WaterDipoleRun.tag,)
    client_property = None

    # Resolve the diffuse rank-four water moments with a full Lebedev rule on each shell.
    full_grid = {"radial": {"scheme": "treutler-ahlrichs", "points": 200},
                 "angular": {"scheme": "fixed", "points": 1454}}


class LISARun(MBISRun):
    tag = "lisa-set2-11-ravqz"
    method = "LISA"
    basis = "set2-11-ravqz"
    full_grid = {"radial": {"scheme": "treutler-ahlrichs", "points": 200},
                 "angular": {"scheme": "pruned", "preset": "insane"}}
    description = "Fit stockholder weights with the CamCASP-derived radial basis."

    def inputs(self):
        return {**super().inputs(), "settings": {"basis": self.basis, "solver": "global-cvxopt_custom", "lmax": 5}}


class LISAGBasis0Run(LISARun):
    tag = "lisa-gbasis0"
    basis = "gbasis0"
    description = "Fit stockholder weights with the HORTON-Part GISA Gaussian basis."


class WaterLISAGBasis0Run(LISAGBasis0Run):
    requires = (WaterDipoleRun.tag,)
    client_property = None

    full_grid = WaterMBISRun.full_grid


class GDMARun(PartitioningRun):
    tag = "gdma"
    description = "Compute GDMA distributed moments and verify that no ISA weights or KLD rows are created."
    method = "GDMA"
    family = "DMA"
    worker = "camcasp"

    def check_result(self):
        super().check_result()
        assert get_records(self.address, "ISA_Weights", self.id) == []
        assert get_records(self.address, "KLD", partitioning_id=self.id) == []


def quadrature_id(address, setup):
    # Register the quadrature before referring to its hash in a job.
    populate_record(address, "grid_setup", setup.model_dump(mode="json"))
    return setup.grid_hash


class KLDRun(IndividualRun):
    tag = "mbis-kld"
    description = "Integrate the KLD using the MBIS weights and check its per-site decomposition."
    table = "KLD"
    worker = "qcp_dens"
    requires = (MBISRun.tag,)

    def inputs(self):
        grid = models.grid_setup() if self.workflow.full else models.grid_setup(radial_points=60, angular_preset="coarse")
        return {"partitioning_id": self.completed[MBISRun.tag].id, "grid_id": quadrature_id(self.address, grid)}

    def check_result(self):
        local = self.record["KLD_local"]
        assert len(local) == len(self.record["KLD_local_aniso"]) == self.workflow.conformation["num_nuclei"]
        assert self.record["KLD"] == pytest.approx(sum(local))

        # Verify worker-side monitoring on a standalone density evaluation as well.
        with open_run_archive(self.address, self.table, self.id) as (archive, directory):
            result = yaml.safe_load(archive.extractfile(f"{directory}/RESULTS_KLD.yaml"))
        summary = get_record(self.address, f"{self.table}_Run_Summary", self.id)
        check_worker_usage(summary, result["resource_usage"])


class IsodensitySurfaceRun(IndividualRun):
    tag = "isodensity-surface"
    description = "Construct the shared isodensity mesh and verify its stored vertices and faces."
    table = "ISD_SRF"
    worker = "iso_density_surface"
    spacing = 0.6  # A coarse H₂ mesh exercises every map operation.
    requires = (MolecularPolarizabilityRun.tag,)

    def inputs(self):
        return {"wave_function_id": self.completed[MolecularPolarizabilityRun.tag].wfn_id,
                "spacing": self.spacing}

    def check_result(self):
        mesh = json.loads(download(self.address, "ISD_SRF_File", self.id))
        self.mesh = mesh
        assert len(mesh["vertices"]) == self.record["num_vertices"] > 0
        assert len(mesh["faces"]) == self.record["num_faces"] > 0
        assert self.record["spacing"] == pytest.approx(self.spacing)
        assert self.record["relative_refinement_prc"] == 0.01 and self.record["setup_id"]

        # The saved surface carries the measured density at each final vertex.
        density = np.asarray(mesh["values"])
        target = self.record["iso_density"]
        assert mesh["density_units"] == "e/bohr^3" and density.shape == (len(mesh["vertices"]),)
        assert np.max(np.abs(density - target)) <= target * self.record["relative_refinement_prc"] / 100

        # Compare each stored weight with its independently accumulated share of the mesh area.
        triangles = np.asarray(mesh["vertices"])[mesh["faces"]]
        cross = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
        areas = np.linalg.norm(cross, axis=1) / 2
        shares = np.zeros(len(mesh["vertices"]))
        for face, area in zip(mesh["faces"], areas):
            shares[face] += area / 3
        weights = np.asarray(mesh["_weights"]["triangle_surfaces"])
        np.testing.assert_allclose(weights, shares / areas.sum(), rtol=1e-12, atol=0)
        assert weights.sum() == pytest.approx(1.0, rel=1e-12)


class DensityESPRun(IndividualRun):
    tag = "density-esp"
    description = "Evaluate the density-derived reference potential on the shared surface."
    table = "DNS_ESP_SRF"
    worker = "density_esp"
    requires = (IsodensitySurfaceRun.tag,)

    def inputs(self):
        surface = self.completed[IsodensitySurfaceRun.tag]
        return {"wave_function_id": surface.record["wave_function_id"], "surface_id": surface.id,
                "grid_id": quadrature_id(self.address, models.grid_setup())}

    def check_result(self):
        surface = self.completed[IsodensitySurfaceRun.tag]
        self.values = map_values(self.address, "DNS_ESP_SRF_File", self.id, surface.mesh)


class MBISMapRun(IndividualRun):
    tag = "mbis-esp"
    description = "Evaluate the MBIS multipolar potential through rank five on the shared surface."
    table = "DMP_ESP_SRF"
    worker = "multipolar_esp"
    partition = MBISRun
    requires = (partition.tag, IsodensitySurfaceRun.tag)

    def inputs(self):
        return {"partitioning_id": self.completed[self.partition.tag].id,
                "surface_id": self.completed[IsodensitySurfaceRun.tag].id, "rank_mask": 63}

    def check_result(self):
        surface = self.completed[IsodensitySurfaceRun.tag]
        self.values = map_values(self.address, "DMP_ESP_SRF_File", self.id, surface.mesh)


class GDMAMapRun(MBISMapRun):
    tag = "gdma-esp"
    description = "Evaluate the GDMA multipolar potential through rank five on the shared surface."
    partition = GDMARun
    requires = (partition.tag, IsodensitySurfaceRun.tag)


class MBISDifferenceRun(IndividualRun):
    tag = "mbis-esp-difference"
    description = "Compare the stored MBIS difference with the signed difference at each vertex."
    table = "DMP_vs_DNS_ESP_SRF"
    worker = "esp_comparison"
    trial = MBISMapRun
    requires = (trial.tag, DensityESPRun.tag)

    def inputs(self):
        trial = self.completed[self.trial.tag]
        reference = self.completed[DensityESPRun.tag]
        return {"dmp_map_id": trial.id, "rho_map_id": reference.id, "surface_id": reference.record["surface_id"]}

    def check_result(self):
        surface = self.completed[IsodensitySurfaceRun.tag]
        difference = map_values(self.address, "DMP_vs_DNS_ESP_SRF_File", self.id, surface.mesh)
        expected = self.completed[self.trial.tag].values - self.completed[DensityESPRun.tag].values
        np.testing.assert_allclose(difference, expected, rtol=1e-6, atol=1e-8)


class GDMADifferenceRun(MBISDifferenceRun):
    tag = "gdma-esp-difference"
    description = "Compare the stored GDMA difference with the signed difference at each vertex."
    trial = GDMAMapRun
    requires = (trial.tag, DensityESPRun.tag)
