from http import HTTPStatus

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine

from orm_import.database_declaration import (
    Code, Compound, Conformation, DNS_ESP_SRF, ElectrostaticPartitioning, ISD_SRF, Wave_Function,
)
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
        def post(url, *, params, timeout):
            assert url.startswith("http://127.0.0.1:9137/")
            return client.post(url, params=params)

        monkeypatch.setattr(server_operations.requests, "post", post)
        monkeypatch.setattr(server_operations.requests, "get", lambda url, **kwargs: client.get(url))
        target = ["-a", "127.0.0.1:9137"]
        main(["operations", "reset", "-p", "partitioning", "--filters", "id__1012", *target])
        assert "Matched 1 ElectrostaticPartitioning records" in capsys.readouterr().out

        # Aliases and method filters accept either case.
        for method in ("mbis", "MBIS"):
            main(["operations", "reset", "-p", "ELECTROSTATIC_PARTITIONING", *target, "--filters", f"method__{method}"])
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
        assert session.get(ElectrostaticPartitioning, 1012).status == RecordStatus.waiting_for_parent
        assert session.get(ElectrostaticPartitioning, 1013).status == RecordStatus.failed

        # A negative status must reach the server intact and count only running maps.
        for key, status in enumerate((RecordStatus.running, RecordStatus.failed), start=1):
            surface = ISD_SRF(id=key, wave_function_id=wfn.id, code_tag=code.tag, spacing=key / 10)
            session.add(surface)
            session.flush()
            session.add(DNS_ESP_SRF(id=key, wave_function_id=wfn.id, surface_id=key, code_tag=code.tag,
                                    eval_type="dens-mat", status=status))
        session.commit()
        command = ["operations", "reset", "-p", "dns_esp_srf", *target, "--filters"]
        main([*command, "status__-2"])
        assert "Matched 1 DNS_ESP_SRF records" in capsys.readouterr().out
        main([*command, "status__-2", "id__2"])
        assert "Matched 0 DNS_ESP_SRF records" in capsys.readouterr().out
        main([*command, "status__-2", "status__0"])
        assert "Matched 2 DNS_ESP_SRF records" in capsys.readouterr().out
        session.expire_all()
        assert session.get(DNS_ESP_SRF, 1).status == RecordStatus.running
        assert session.get(DNS_ESP_SRF, 2).status == RecordStatus.failed

        # Applying the same selection needs an explicit target and confirmation.
        main([*command, "status__-2", "--force"])
        assert "Reset 1 DNS_ESP_SRF records" in capsys.readouterr().out
        session.expire_all()
        assert session.get(DNS_ESP_SRF, 1).status == RecordStatus.waiting_for_parent
        assert session.get(DNS_ESP_SRF, 2).status == RecordStatus.failed
    engine.dispose()
