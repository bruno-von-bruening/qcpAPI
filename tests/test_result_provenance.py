from sqlmodel import Session, SQLModel, create_engine, select

from orm_import.database_declaration import Wave_Function, WFN_DATA
from orm_import.qcAPI_database import RecordStatus, Worker
from orm_import.result_provenance import QcpApiVersion, ResultProvenance, register_server_version, upgrade_version_table
from server_internal.fill.fill import wrapper_gen_fill
from util.trackers import track_http_request


def test_optional_wave_function_data():
    from run_routines.psi4.run_psi4_help import wave_function_data

    # A missing report creates no row. A zero shift is still a reported value.
    assert wave_function_data({"energy": -1}, "wfn") == {}
    shift = wave_function_data({"AC_SHIFT": 0.0}, "wfn")["WFN_DATA"]
    assert shift.AC_SHIFT == 0 and shift.IP is None and shift.HOMO is None

    # Exercise the serialized child shared by the batch and single-job upload paths.
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        version = register_server_version(session, "0.3.0", "0.5.0")
        job = Wave_Function(method="pbe0-grac", basis="cc-pvdz", conformation_id="test", protocol={"type": "pk"})
        job.status = RecordStatus.running
        worker = Worker(hostname="test")
        session.add_all([job, worker])
        session.commit()
        session.refresh(job)
        entry = job.model_dump()
        entry.update(status=RecordStatus.succeeded, energy=-1.0)
        values = dict(IP=0.6, HOMO=-0.4, AC_SHIFT=0.2)
        data = wave_function_data(values, job.id)["WFN_DATA"]
        wrapper_gen_fill(entry, session, str(worker.id), "Wave_Function", track_http_request(),
                         version, sub_entries={"WFN_DATA": data.model_dump(mode="json")})
        assert session.get(WFN_DATA, job.id).model_dump() == dict(wave_function_id=job.id, **values)


def test_result_version_across_reruns(monkeypatch):
    # Start two versions, then return to the original revision.
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        ticks = iter((10., 20., 30.))
        monkeypatch.setattr("orm_import.result_provenance.time", lambda: next(ticks))
        first = register_server_version(session, "0.1.dev1+gabc1234", "1.0")
        second = register_server_version(session, "0.1.dev1+gabc1234", "1.1")
        assert register_server_version(session, "0.1.dev1+gabc1234", "1.0") == first
        versions = session.exec(select(QcpApiVersion).order_by(QcpApiVersion.last_started.desc())).all()
        assert [row.version_key for row in versions] == [first, second]

        assert [(row.qcp_orm_version, row.first_used, row.last_started) for row in versions] == [
            ("1.0", 10., 30.), ("1.1", 20., 20.),
        ]

        # Submit each attempt through the same fill path used by workers.
        job = Wave_Function(method="hf", basis="sto-3g", conformation_id="test", protocol={"type": "pk"})
        for version, status, expected in (
            (first, RecordStatus.succeeded, first),
            (second, RecordStatus.failed, first),
            (second, RecordStatus.succeeded, second),
        ):
            job.status = RecordStatus.running
            worker = Worker(hostname="test")
            session.add_all([job, worker])
            session.commit()
            session.refresh(job)
            entry = job.model_dump()
            entry.update(status=status, energy=-1.0 if status == RecordStatus.succeeded else None)
            wrapper_gen_fill(entry, session, str(worker.id), "Wave_Function", track_http_request(),
                             version, sub_entries={})

            # All three attempts address the same physical result row.
            provenance = session.exec(select(ResultProvenance)).one()
            assert (provenance.table_name, provenance.row_id) == (job.__tablename__, job.id)
            assert provenance.version_key == expected


def test_upgrade_api_only_version_table():
    # Reopen a database containing provenance recorded before ORM versions were tracked.
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE qcpapi_version (version_key VARCHAR PRIMARY KEY, "
            "reported_version VARCHAR NOT NULL, last_started FLOAT NOT NULL)"
        )
        connection.exec_driver_sql("INSERT INTO qcpapi_version VALUES ('abc1234', '0.1+gabc1234', 50)")
    SQLModel.metadata.create_all(engine)

    # Preserve legacy keys and leave unknown metadata empty across repeated startups.
    with Session(engine) as session:
        for _ in range(2):
            upgrade_version_table(session)
            register_server_version(session, "0.1+gabc1234", "1.0")
            session.commit()
        legacy = session.get(QcpApiVersion, "abc1234")
        assert (legacy.qcp_orm_version, legacy.first_used, legacy.last_started) == (None, None, 50)
        assert len(session.exec(select(QcpApiVersion)).all()) == 2
