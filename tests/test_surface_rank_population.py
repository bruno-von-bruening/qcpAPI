import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine, select

from orm_import.database_declaration import (
    Code, Compound, Conformation, Distributed_Multipoles, DMP_ESP_SRF, ElectrostaticPartitioning,
    ISD_SRF, MOL_ESP_SRF, Molecular_Multipoles, Wave_Function,
)
from orm_import.qcAPI_database import RecordStatus
from qcp_objects.objects.properties import DistributedMultipoleMoments, read_mom_file
from server_external.launch_server import app_setup
from util.config import qcAPI_storage_info


@pytest.mark.parametrize(("surface_status", "map_status"), [
    (RecordStatus.succeeded, RecordStatus.pending),
    (RecordStatus.failed, RecordStatus.failed_parent),
    (RecordStatus.pending, RecordStatus.waiting_for_parent),
])
def test_mixed_distributed_ranks_in_automatic_population(tmp_path, surface_status, map_status):
    # Both sources share a mesh and have identical requested lmax but different recorded ranks.
    database = tmp_path / "mixed.db"
    app = app_setup(database, qcAPI_storage_info(storage_root_directory=str(tmp_path)))
    engine = create_engine(f"sqlite:///{database}")
    with TestClient(app) as client, Session(engine) as session:
        code = Code(code="fixture", reported_version="1")
        compound = Compound(inchikey="helium", elements=["He"], bonds=[])
        geom = Conformation(compound_id=compound.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
        wfn = Wave_Function(method="hf", basis="sto-3g", conformation_id=geom.id, code_tag=code.tag)
        session.add_all([code, compound, geom, wfn])
        session.flush()
        surface = ISD_SRF(wave_function_id=wfn.id, code_tag=code.tag, status=surface_status)
        session.add(surface)
        sources = {}
        for highest, method in ((4, "MBIS"), (5, "LISA")):
            parent = ElectrostaticPartitioning(wave_function_id=wfn.id, method=method, settings={"lmax": 5},
                                               code_tag=code.tag, status=RecordStatus.succeeded)
            session.add(parent)
            session.flush()
            blocks = {read_mom_file.tag_to_rank[r]: [0.] * (2*r + 1) for r in range(highest + 1)}
            moments = DistributedMultipoleMoments(atom_types=[2], atom_coordinates=[[0, 0, 0]],
                                                   spherical_moments=[blocks])
            session.add(Distributed_Multipoles.from_object(moments, id=parent.id))
            sources[highest] = parent.id
        session.commit()

        # A series owns all cutoffs, including the molecular sum. No additional MOL job is needed.
        url = "/populate/DMP_ESP_SRF"
        automatic = client.post(url, json={"code_tag": code.tag})
        assert automatic.is_success, automatic.text
        assert len(automatic.json()["ids"]["succeeded"]) == 2
        standalone = client.post("/populate/MOL_ESP_SRF", json={"code_tag": code.tag})
        assert standalone.is_success and standalone.json()["ids"]["succeeded"] == []
        for highest, parent_id in sources.items():
            row = session.exec(select(DMP_ESP_SRF).where(DMP_ESP_SRF.partitioning_id == parent_id)).one()
            assert row.status == map_status and row.series
            assert row.rank_masks == tuple(2**(r+1)-1 for r in range(highest + 1))
            assert row.rank_mask == max(row.rank_masks)
            total = session.exec(select(Molecular_Multipoles).where(
                Molecular_Multipoles.distributed_multipoles_id == parent_id)).one()
            assert total.expansion_center_type == "CONC"

            # A requested individual mask remains distinguishable from the series.
            inputs = dict(partitioning_id=parent_id, surface_id=surface.id, code_tag=code.tag)
            again = client.post(url, json={"records": [inputs]})
            assert again.json()["ids"]["omitted"] == [row.id]
            full = client.post(url, json={"records": [{**inputs, "rank_mask": "max"}]})
            assert full.is_success and len(full.json()["ids"]["succeeded"]) == 1
            explicit = client.post(url, json={"records": [{**inputs, "rank_mask": 63}]})
            assert explicit.status_code == (422 if highest == 4 else 200)

            # Mixing a sparse selection with cumulative cutoffs would change the requested ranks.
            mixed = client.post(url, json={"records": [{**inputs, "rank_mask": 5, "series": True}]})
            assert mixed.status_code == 422
    engine.dispose()
