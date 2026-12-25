import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine, select

from orm_import.database_declaration import ElectrostaticPartitioning, FCHK_File, Wave_Function, grid_setup
from run_routines.part.run_partitioning_camcasp import apply_camcasp_grid, partition_input
from server_external.client.push_results.generic import pack_results_files
from server_internal.populate.make_jobs_to_populate import camcasp_inputs, eligible_grids
from server_internal.populate.populate import populate_main
from util.camcasp import BSISASettings, DMASettings, camcasp_settings


@pytest.mark.parametrize("method", ["BSISA", "GDMA", "LISA"])
def test_camcasp_archive_copy(tmp_path, method):
    # Include nested restart files, compressed inputs and similarly named logs.
    work = tmp_path / "work"
    scratch = {"input.fchk.xz", "TMP_01", "part/work/TMP_002.gz", "part/work/a.movecs",
               "part/work/b.MOVECS.bz2", "part/work/c.FCHK", "part/TMP_job/state"}
    retained = {"partition.yaml", "part/OUT/a.ISA", "part/OUT/a.mom", "part/a.fchk.log",
                "camcasp.out", "STORAGE_job.yaml", "results_for_database.json"}
    for name in scratch | retained:
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)

    # Inspect the actual tarball and confirm that the original workspace is untouched.
    tracker = SimpleNamespace(working_dir=work, worker_id="test")
    record = ElectrostaticPartitioning(id=1, method=method)
    output = pack_results_files(tracker, record, upload=False)
    with tarfile.open(next(output.glob("*.tar.xz"))) as archive:
        files = {member.name.split("/", 1)[1] for member in archive if member.isfile()}
    assert files == (scratch | retained if method == "LISA" else retained)
    for name in scratch | retained:
        assert (work / name).read_text() == name


def test_camcasp_settings_identity():
    # Order and worker aliases do not change the calculation.
    dma = DMASettings(radii={"H_02": 1, "H_01": 0.8})
    assert dma.settings_hash == DMASettings(switch=3, radii={"H_01": 0.8, "H_02": 1.0}).settings_hash
    assert dma.settings_hash != DMASettings(switch=2.5).settings_hash
    isa = camcasp_settings("BSISA", {"isa_basis": "set2"})
    assert isa.settings_hash == BSISASettings().settings_hash
    assert isa.settings_hash != BSISASettings(atom_aux_basis="aug-cc-pVTZ").settings_hash
    for field in ("aux_basis", "atom_aux_basis"):
        with pytest.raises(ValueError, match=field):
            DMASettings(**{field: "aug-cc-pVTZ"})
    with pytest.raises(ValueError):
        BSISASettings(df_weight=1)
    with pytest.raises(ValueError):
        DMASettings(radii={"H_01": -1})


def test_bsisa_requires_rank_four():
    # BS-ISA has a fixed rank while DMA supports a configurable limit.
    assert BSISASettings().max_rank == BSISASettings(max_rank=4).max_rank == 4
    for rank in (3, 5):
        with pytest.raises(ValueError, match="max_rank"):
            BSISASettings(max_rank=rank)
        assert DMASettings(max_rank=rank).max_rank == rank


def test_apply_recovered_grid_to_yaml():
    # Reload the grid through SQL so this also exercises deserialization.
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        grid = grid_setup.from_camcasp_grid(radial_points=20, angular_points=50, becke_order=2)
        key = grid.grid_hash
        session.add(grid)
        session.commit()
        session.expunge_all()
        grid = session.get(grid_setup, key)

    # Preserve the edited BS-ISA controls while replacing the example quadrature.
    controls = {"algorithms": {"isa": 0}, "quality": {"chi_rho_w": 311},
                "neighbours": {"type": "OVR", "eps": 0.0001}}
    doc = dict(part_method="BS-ISA", grid=dict(controls, radial=40, angular=110))
    apply_camcasp_grid(doc, grid)
    assert yaml.safe_load(yaml.safe_dump(doc))["grid"] == {**controls, **grid.camcasp_grid()}
    with pytest.raises(ValueError, match="CamCASP"):
        apply_camcasp_grid(doc, grid_setup.from_horton_grid())

    # Set both smoothing entries consistently and clear the whole grid for DMA0.
    doc = dict(part_method="DMA", part_settings=dict(switch=3, becke_smoothing=3))
    apply_camcasp_grid(doc, grid)
    assert doc["part_settings"]["becke_smoothing"] == doc["grid"]["becke_smoothing"] == 2
    doc["part_settings"]["switch"] = 0
    apply_camcasp_grid(doc, None)
    assert doc["grid"] is None


def test_bsisa_molecular_integration(tmp_path):
    # The algorithm choice belongs in the job identity and the worker's grid block.
    grid = grid_setup.from_camcasp_grid(radial_points=20, angular_points=50)
    wfn = SimpleNamespace(method="pbe0", basis="aug-cc-pvdz")
    record = SimpleNamespace(method="BSISA", settings="{}")
    job = partition_input(record, tmp_path / "water.fchk", wfn, grid)
    assert job["grid"]["algorithms"] == {"isa": 0}
    assert job["multipoles"] == {"max_rank": 4, "compute_on_grid": False, "grid_algorithm": 0}
    assert "algorithms" not in job["part_settings"]
    local = BSISASettings(algorithms={"isa": 1})
    assert local.settings_hash != BSISASettings().settings_hash
    record.settings = local.model_dump_json()
    assert partition_input(record, tmp_path / "water.fchk", wfn, grid)["grid"]["algorithms"]["isa"] == 1

    # Numerical moments are opt-in for new jobs. Old records retain their original selection.
    numerical = BSISASettings(compute_on_grid=True)
    assert numerical.settings_hash != BSISASettings().settings_hash
    legacy = {"algorithms": {"isa": 0, "isa_multipoles": 0, "isa_grid_multipoles": 0}}
    assert camcasp_settings("BSISA", legacy) == numerical
    record.settings = numerical.model_dump_json()
    job = partition_input(record, tmp_path / "water.fchk", wfn, grid)
    assert job["multipoles"]["compute_on_grid"] is True
    assert "compute_on_grid" not in job["part_settings"]


def test_camcasp_grid_and_population():
    # Use the real schema and verify deduplication through the population endpoint.
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        horton, = eligible_grids(session)
        cam, = eligible_grids(session, camcasp=True)
        assert eligible_grids(session) == [horton]
        assert cam.camcasp_grid()["radial"] == 40
        assert cam.camcasp_grid()["angular"] == 434
        assert cam.grid_hash != grid_setup.from_camcasp_grid(radial_points=80, angular_points=590).grid_hash
        assert cam.grid_hash == grid_setup.from_camcasp_grid().grid_hash
        with pytest.raises(ValueError, match="CamCASP"):
            camcasp_inputs(session, {"grid_id": horton.grid_hash}, "GDMA")
        session.commit()

        # The same basis supplied in different forms reuses a single record.
        job = dict(wave_function_id="h2", code_tag="camcasp@1", method="BS_ISA")
        rows = [job, dict(job, settings={"isa_basis": "set2"}), dict(job, basis="set1")]
        response = populate_main(ElectrostaticPartitioning, session, json={"records": rows})
        assert response["counts"]["populated"] == 2
        assert response["counts"]["already_there"] == 1
        row = session.get(ElectrostaticPartitioning, response["ids"]["succeeded"][0])
        assert row.grid_id == cam.grid_hash
        assert row.settings_hash == BSISASettings().settings_hash
        assert json.loads(row.settings)["basis"] == "set2"


def test_dma_grid_selection(tmp_path):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        # A completed checkpoint makes the wave function eligible for inherit_all.
        wfn = Wave_Function(method="hf", basis="cc-pvdz", conformation_id="water", code_tag="psi4@1", status=1)
        session.add(wfn)
        session.add(FCHK_File(id=wfn.id, file_name="water.fchk", size=1, size_unit="KB"))
        session.commit()
        job = dict(wave_function_id="inherit_all", method="GDMA", code_tag="camcasp@1")
        zero = dict(job, settings={"switch": 0})

        # Neither an omitted grid nor explicit null creates a grid for analytical DMA.
        rows = [zero, dict(zero, grid_id=None)]
        reply = populate_main(ElectrostaticPartitioning, session, json={"records": rows})
        key, = reply["ids"]["succeeded"]
        assert reply["ids"]["omitted"] == [key]
        analytical = session.get(ElectrostaticPartitioning, key)
        assert analytical.grid_id is None and not session.exec(select(grid_setup)).all()
        checkpoint = tmp_path / "water.fchk"
        assert partition_input(analytical, checkpoint, wfn, None)["grid"] is None

        # A registered BS-ISA grid must not replace the default on a numerical DMA record.
        other = grid_setup.from_camcasp_grid()
        session.add(other)
        session.commit()
        reply = populate_main(ElectrostaticPartitioning, session, json={"records": [job]})
        numerical = session.get(ElectrostaticPartitioning, reply["ids"]["succeeded"][0])
        grid = numerical.grid_setup
        assert (grid.radial_points, grid.angular_points) == (80, 590)
        assert partition_input(numerical, checkpoint, wfn, grid)["grid"] == grid.camcasp_grid()
        with pytest.raises(ValueError, match="DMA0"):
            partition_input(analytical, checkpoint, wfn, grid)
        with pytest.raises(ValueError, match="Numerical DMA"):
            partition_input(numerical, checkpoint, wfn, None)

        # Explicit grid inheritance still crosses all registered CamCASP grids.
        inherit = dict(job, grid_id="inherit_all")
        reply = populate_main(ElectrostaticPartitioning, session, json={"records": [inherit]})
        assert reply["ids"]["omitted"] == [numerical.id]
        extra, = reply["ids"]["succeeded"]
        assert session.get(ElectrostaticPartitioning, extra).grid_id == other.grid_hash

        # A BS-ISA record with inherited wave functions selects its own default.
        reply = populate_main(ElectrostaticPartitioning, session, json={"records": [dict(job, method="BSISA")]})
        isa, = reply["ids"]["succeeded"]
        assert session.get(ElectrostaticPartitioning, isa).grid_id == other.grid_hash

        # GDMA uses the orbital basis even when no automatic ISA auxiliary basis exists.
        unmapped = Wave_Function(method="hf", basis="sto-3g", conformation_id="water", code_tag="psi4@1", status=1)
        session.add(unmapped)
        session.add(FCHK_File(id=unmapped.id, file_name="minimal.fchk", size=1, size_unit="KB"))
        session.commit()
        for request in (job, zero):
            reply = populate_main(ElectrostaticPartitioning, session, json={"records": [request]})
            new_id, = reply["ids"]["succeeded"]
            assert session.get(ElectrostaticPartitioning, new_id).wave_function_id == unmapped.id

        # Reject contradictory selectors before crossing grids or scheduling work.
        for parent in (wfn.id, "inherit_all"):
            for record in (dict(zero, grid_id=grid.grid_hash), dict(zero, grid_id="inherit_all"),
                           dict(job, grid_id=None)):
                with pytest.raises(HTTPException) as error:
                    populate_main(ElectrostaticPartitioning, session,
                                  json={"records": [dict(record, wave_function_id=parent)]})
                assert error.value.status_code == 422
