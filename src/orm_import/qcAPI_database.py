import uuid
from sqlmodel import Field, SQLModel
from enum import IntEnum

from qcp_orm.data_holders.execution import RecordStatus

# Keep the status names available for clients still using the released ORM.
if not hasattr(RecordStatus, "failed_parent"):
    class _CompatibleStatus(IntEnum):
        @classmethod
        def to_dict(cls):
            return {status.name: status.value for status in cls}

    RecordStatus = _CompatibleStatus("RecordStatus", {**RecordStatus.to_dict(), "waiting_for_parent": -5, "failed_parent": -6})


class Worker(SQLModel, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    hostname: str
    timestamp: float = Field(default=-1., index=True)

from qcp_orm.data_holders.file import File_Model

#class BASE_Status(SQLModel, table=False):
#    id: int=Field(default=None, primary_key=True)
#
#    converged: int = RecordStatus.pending
#    timestamp: float = Field(default=-1., index=True)
#    error: str | None = None
#    message: str | None = None
#    warning: str | None = None
#    elapsed_time: str 
#
#class Status(BASE_Status, SQLModel, table=True):
#    pass
