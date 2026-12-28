from unittest.mock import Mock

import pytest
import httpx
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine, select

from orm_import.database_declaration import Code, Compound, Conformation, ISD_SRF, Wave_Function
from orm_import.qcAPI_database import RecordStatus, Worker
from qcpAPI.bin import client
from server_external.client.push_results.batch import UploadQueue
from server_external.launch_server import app_setup
from server_internal.get.get_ext import return_data
from util.config import qcAPI_storage_info


@pytest.mark.parametrize("topology", [{}, {"num_bodies": 1, "genus": 3}, {"num_bodies": 2, "genus": 0}])
def test_surface_worker_records_measured_topology(tmp_path, monkeypatch, topology):
    from run_routines.surfaces import workflow

    # An older worker must clear both measurements on a rerun.
    record = ISD_SRF(wave_function_id="wfn", code_tag="dens", num_bodies=1, genus=1)
    mesh = dict(vertices=[0] * 8, faces=[0] * 12, meta=topology)
    monkeypatch.setattr(workflow, "density_config", Mock(return_value={}))
    monkeypatch.setattr(workflow, "run_command", Mock())
    monkeypatch.setattr(workflow, "surface_report", Mock(return_value={"spacings": [record.spacing]}))
    monkeypatch.setattr(workflow, "load_json_or_yaml", Mock(return_value=mesh))

    workflow.surface(record, ["qcp_dens", "ISODENS_SURF"], Mock(), None, tmp_path)
    assert (record.num_vertices, record.num_faces) == (8, 12)
    assert (record.num_bodies, record.genus) == (topology.get("num_bodies"), topology.get("genus"))


def test_client_batch_defaults(tmp_path, monkeypatch):
    # Existing invocations continue to execute one claim at a time.
    invoke = Mock()
    monkeypatch.setattr(client, "main_internal", invoke)
    options = ["-c", str(tmp_path / "config.yaml"), "-p", "esp_cmp", "--surface-id", "3", "7"]
    client.main(options)
    assert invoke.call_args.kwargs["batch_size"] == invoke.call_args.kwargs["num_subworkers"] == 1
    assert invoke.call_args.kwargs["record_ids"] == ["3", "7"]
    assert invoke.call_args.kwargs["property_chain"] == ["isosurf", "espdmp", "espcmp"]

    client.main([*options, "--batch-size", "4", "--num-subworkers", "2"])
    assert invoke.call_args.kwargs["num_subworkers"] == 2
    with pytest.raises(SystemExit):
        client.main([*options, "--batch-size", "2", "--subworkers", "3"])


def test_claim_release_and_resume(tmp_path, monkeypatch):
    # Create two surfaces of the same wave function plus an unselected job.
    db = tmp_path / "batch.db"
    app = app_setup(db, qcAPI_storage_info(storage_root_directory=str(tmp_path)))
    engine = create_engine(f"sqlite:///{db}")
    with TestClient(app) as api, Session(engine) as session:
        code = Code(code="fixture", reported_version="1")
        compound = Compound(inchikey="helium", elements=["He"], bonds=[])
        conf = Conformation(compound_id=compound.inchikey, elements=["He"], coordinates=[[0, 0, 0]])
        wfn = Wave_Function(method="hf", basis="sto-3g", conformation_id=conf.id, code_tag=code.tag,
                            status=RecordStatus.succeeded)
        session.add_all([code, compound, conf, wfn])
        session.flush()
        for index in range(1, 4):
            session.add(ISD_SRF(id=index, wave_function_id=wfn.id, code_tag=code.tag, spacing=index / 10))
        session.commit()

        # Concurrent clients cannot reserve an already claimed job.
        url = "/job_batch/claim/ISD_SRF"
        params = dict(code_tag=code.tag, limit=2)
        jobs = [return_data(**row) for row in api.post(url, params=params, json={"surfaces": [1, 3]}).json()]
        assert [j.record.id for j in jobs] == [1, 3]
        assert api.post(url, params=params, json={"surfaces": [1, 3]}).json() == []
        assert api.get("/job_batch/surfaces?pending=true").json() == [2]
        assert api.post("/job_batch/heartbeat", json=[j.worker_id for j in jobs]).json() == 2

        # A network interruption leaves durable claims. Unstarted jobs return to pending on retry.
        queue = UploadQueue.create(tmp_path, jobs, "http://testserver")
        monkeypatch.setattr(httpx, "post", Mock(side_effect=httpx.ReadError("lost response")))
        with pytest.raises(RuntimeError, match="resume-batch"):
            queue.flush("http://testserver")
        assert (queue.path / "claims.json").is_file()
        monkeypatch.setattr(httpx, "post", lambda url, files, timeout: api.post(url, files=files))
        queue.submit("http://testserver")
        queue.submit("http://testserver")
        assert api.get("/job_batch/surfaces?pending=true").json() == [1, 2, 3]
        assert not session.exec(select(Worker)).all()

        # An old retry must never release the replacement claim.
        replacement, = api.post(url, params=params, json={"surfaces": [1]}).json()
        with pytest.raises(RuntimeError, match="Expired claim"):
            queue.flush("http://testserver")
        assert api.get("/job_batch/surfaces?pending=true").json() == [2, 3]
        assert replacement["worker_id"] != jobs[0].worker_id

        # Discard the old results without releasing the replacement worker.
        queue.flush("http://testserver", discard=True)
        assert not queue.path.exists()
        assert api.get("/job_batch/surfaces?pending=true").json() == [2, 3]
    engine.dispose()
