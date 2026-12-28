import asyncio
from io import BytesIO
from pathlib import Path

from fastapi import HTTPException, Request, UploadFile
import pytest
from sqlmodel import Session, create_engine, select

from orm_import.database_declaration import (
    Code, Compound, Conformation, ElectrostaticPartitioning, ElectrostaticPartitioning_Run_Files,
    KLD, Wave_Function, Wave_Function_Run_Files, grid_setup,
)
from orm_import.qcAPI_database import RecordStatus
from server_external.launch_server import app_setup
from util.config import qcAPI_storage_info


@pytest.mark.parametrize("case", ["partitioning", "kld", "no_cascade", "shared", "file", "outside"])
def test_delete_failed_partitioning_with_run_archive(tmp_path, case):
    # Seed a failed partitioning with the diagnostics row uploaded by a worker.
    database = tmp_path / "server.db"
    storage = tmp_path / "storage"
    storage.mkdir()
    archive = (tmp_path if case == "outside" else storage) / "diagnostics.tar.xz"
    if case != "file":
        archive.touch()
    engine = create_engine(f"sqlite:///{database}")
    app = app_setup(database, qcAPI_storage_info(storage_root_directory=str(storage)))
    delete_route = next(route.endpoint for route in app.routes if route.path == "/delete/{prop}")
    upload_route = next(route.endpoint for route in app.routes if route.path == "/upload_file/{the_property}/{id}")

    async def delete_case():
        async with app.router.lifespan_context(app):
            with Session(engine) as session:
                await exercise_delete(session)

    async def exercise_delete(session):
        nonlocal archive
        session.connection().exec_driver_sql("PRAGMA foreign_keys=ON")
        code = Code(code="test", reported_version="0.1")
        compound = Compound(inchikey="hydrogen", elements=["H", "H"], bonds=[{"aid1": 1, "aid2": 2, "order": 1}])
        geometry = Conformation(compound_id=compound.inchikey, elements=["H", "H"],
                                coordinates=[[0, 0, 0], [0, 0, 0.7]])
        wfn = Wave_Function(method="hf", basis="sto-3g", conformation_id=geometry.id, code_tag=code.tag)
        session.add_all([code, compound, geometry, wfn])
        session.flush()
        failed = ElectrostaticPartitioning(method="MBIS", wave_function_id=wfn.id, code_tag=code.tag,
                                          status=RecordStatus.failed)
        pending = ElectrostaticPartitioning(method="LISA", wave_function_id=wfn.id, code_tag=code.tag,
                                           settings={"basis": "gbasis0"})
        session.add_all([failed, pending])
        session.flush()
        failed_id, pending_id = failed.id, pending.id
        session.commit()

        # Exercise an actual upload before deleting a file row directly.
        if case == "file":
            request = Request({"type": "http", "app": app})
            await upload_route("ElectrostaticPartitioning_Run_Files", str(failed_id), session, request,
                               UploadFile(BytesIO(b"archive"), filename="diagnostics.tar.xz"))
            uploaded = session.get(ElectrostaticPartitioning_Run_Files, failed_id)
            archive = Path(uploaded.realpath)
            assert archive.read_bytes() == b"archive"
        else:
            session.add(ElectrostaticPartitioning_Run_Files(
                id=failed_id, path_to_container=str(archive.parent), file_name=archive.name, size=0,
            ))
        file_fields = {"path_to_container": str(archive.parent), "file_name": archive.name, "size": 0}
        if case == "shared":
            session.add(Wave_Function_Run_Files(id=wfn.id, **file_fields))
        if case in {"kld", "no_cascade"}:
            grid = grid_setup()
            session.add_all([grid, KLD(
                partitioning_id=failed_id, grid_id=grid.grid_hash, code_tag=code.tag,
            )])
        session.commit()

        # A preview must explain how to apply the deletion and preserve the archive.
        preview = delete_route("partitioning", session, force=False, filters=["status--0"], cascade=case != "no_cascade")
        assert "Nothing was deleted" in preview["message"] and "--force" in preview["message"]
        assert archive.exists()
        session.rollback()

        # A dependent job rolls back the archive row and leaves its file on disk.
        if case == "no_cascade":
            with pytest.raises(HTTPException) as conflict:
                delete_route("partitioning", session, force=True, filters=["status--0"], cascade=False)
            assert conflict.value.status_code == 409
        elif case == "file":
            delete_route("ElectrostaticPartitioning_Run_Files", session, force=True,
                         filters=[f"id--{failed_id}"])
        else:
            applied = delete_route("partitioning", session, force=True, filters=["status--0"])
            assert "Deleted " in applied["message"] and "--force" not in applied["message"]

        # Direct file deletes preserve the parent and shared or external files stay on disk.
        assert (session.get(ElectrostaticPartitioning, failed_id) is not None) == (case in {"no_cascade", "file"})
        assert (session.get(ElectrostaticPartitioning_Run_Files, failed_id) is not None) == (case == "no_cascade")
        assert session.get(ElectrostaticPartitioning, pending_id) is not None
        assert len(session.exec(select(KLD)).all()) == int(case == "no_cascade")
        assert archive.exists() == (case in {"no_cascade", "outside", "shared"})

    try:
        asyncio.run(delete_case())
    finally:
        engine.dispose()
