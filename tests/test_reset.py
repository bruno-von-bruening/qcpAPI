from http import HTTPStatus

from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine

from orm_import.database_declaration import Code, Compound, Conformation, ElectrostaticPartitioning, Wave_Function
from orm_import.qcAPI_database import RecordStatus
from qcpAPI.cli import main
from server_external.launch_server import app_setup
from util.config import qcAPI_storage_info


def test_reset_preview_and_apply(tmp_path, monkeypatch, capsys):
    # Seed two jobs to verify that a forced reset respects the filter.
    database = tmp_path / "reset.db"
    app = app_setup(database, qcAPI_storage_info(storage_root_directory=str(tmp_path)))
    engine = create_engine(f"sqlite:///{database}")
    with TestClient(app) as client, Session(engine) as session:
        code = Code(code="fixture", reported_version="1")
        compound = Compound(inchikey="hydrogen", elements=["H", "H"], bonds=[{"aid1": 1, "aid2": 2, "order": 1}])
        geom = Conformation(compound_id=compound.inchikey, elements=["H", "H"], coordinates=[[0, 0, 0], [0, 0, 1]])
        wfn = Wave_Function(method="hf", basis="sto-3g", conformation_id=geom.id, code_tag=code.tag)
        session.add_all([code, compound, geom, wfn])
        session.flush()
        for key, method in ((1012, "MBIS"), (1013, "GDMA")):
            session.add(ElectrostaticPartitioning(id=key, wave_function_id=wfn.id, method=method,
                                                  code_tag=code.tag, status=RecordStatus.failed))
        session.commit()

        # Exercise the CLI preview against the same app used for the forced reset.
        from qcpAPI.bin import server_operations
        monkeypatch.setattr(server_operations, "process_client_args", lambda args: ("http://testserver", None))
        monkeypatch.setattr(server_operations, "check_address", lambda address: None)
        monkeypatch.setattr(server_operations.requests, "post", client.post)
        main(["operations", "reset", "-p", "partitioning", "--filters", "id__1012"])
        assert "Matched 1 ElectrostaticPartitioning records" in capsys.readouterr().out

        # Preview with and without filters, then confirm only the selected row.
        assert "Matched 2 " in client.post("/reset/partitioning").json()["message"]
        assert "Matched 0 " in client.post("/reset/partitioning", params={"ids": 999}).json()["message"]
        params = {"filters": "id--1012"}
        for options in (params, {**params, "force": False}):
            response = client.post("/reset/partitioning", params=options)
            assert response.status_code == HTTPStatus.OK
            assert "Use --force" in response.json()["message"]
            session.expire_all()
            assert session.get(ElectrostaticPartitioning, 1012).status == RecordStatus.failed
        response = client.post("/reset/partitioning", params={**params, "force": True})
        assert response.status_code == HTTPStatus.OK
        session.expire_all()
        assert session.get(ElectrostaticPartitioning, 1012).status == RecordStatus.pending
        assert session.get(ElectrostaticPartitioning, 1013).status == RecordStatus.failed
    engine.dispose()
