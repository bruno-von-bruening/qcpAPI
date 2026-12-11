"""Server version that last successfully wrote each calculation result."""
from time import time

from sqlalchemy import inspect
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Field, Session, SQLModel

from qcp_versioning.helper import get_version_hash
from util.sql_util import get_primary_key


class QcpApiVersion(SQLModel, table=True):
    __tablename__ = "qcpapi_version"
    version_key: str = Field(primary_key=True)
    reported_version: str
    qcp_orm_version: str | None = None
    first_used: float | None = None
    last_started: float


class ResultProvenance(SQLModel, table=True):
    __tablename__ = "qcpapi_result_provenance"
    table_name: str = Field(primary_key=True)
    row_id: str = Field(primary_key=True)
    version_key: str = Field(foreign_key="qcpapi_version.version_key")


def upgrade_version_table(session: Session):
    # Serialize startup upgrades so two servers cannot add the same column.
    connection = session.connection()
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    columns = {column["name"] for column in inspect(connection).get_columns("qcpapi_version")}

    # Older rows retain their original keys. Their ORM version and first use are unknown.
    if "qcp_orm_version" not in columns:
        connection.exec_driver_sql("ALTER TABLE qcpapi_version ADD COLUMN qcp_orm_version VARCHAR")
    if "first_used" not in columns:
        connection.exec_driver_sql("ALTER TABLE qcpapi_version ADD COLUMN first_used FLOAT")


def register_server_version(session: Session, version: str, orm_version: str) -> str:
    # Tagged releases can omit the Git hash in their version string.
    api_key = get_version_hash(version, "running qcpAPI") if "+" in version else version
    orm_key = get_version_hash(orm_version, "running qcp_orm") if "+" in orm_version else orm_version
    key = f"{api_key}:{orm_key}"

    # A returning version pair keeps its first accepted startup timestamp.
    now = time()
    statement = insert(QcpApiVersion).values(
        version_key=key, reported_version=version, qcp_orm_version=orm_version,
        first_used=now, last_started=now,
    )
    session.execute(statement.on_conflict_do_update(
        index_elements=["version_key"],
        set_={"last_started": statement.excluded.last_started,
              "reported_version": statement.excluded.reported_version,
              "qcp_orm_version": statement.excluded.qcp_orm_version},
    ))
    return key


def record_result_version(session: Session, record: SQLModel, version_key: str):
    # Flush first so that newly inserted side results have their assigned ID.
    session.flush()
    statement = insert(ResultProvenance).values(
        table_name=record.__tablename__, row_id=str(get_primary_key(record)),
        version_key=version_key,
    )
    session.execute(statement.on_conflict_do_update(
        index_elements=["table_name", "row_id"], set_={"version_key": version_key},
    ))
