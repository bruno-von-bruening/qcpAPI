# basic imports
from util.import_helper import *
import numpy as np
import importlib.metadata
__version__ = importlib.metadata.version("qcpAPI")

from util.trackers import track_http_request

# from qcp_global_utils.pydantic.pydantic import file, directory

# HTTP imports
from fastapi import HTTPException, Request, Query
from http import HTTPStatus
from pydantic import validate_call, ValidationError; val_call=validate_call(config=dict(arbitrary_types_allowed=True))
from typing import Annotated

from fastapi import File, UploadFile

from util.trackers import message_tracker, track_ids
# Database imports
from sqlmodel import select, Session, func, SQLModel
from orm_import.qcAPI_database import (
    Worker, RecordStatus
)

from util.util import analyse_exception
from util.sql_util import create_record, update_record, get_prev_record, get_primary_key, get_primary_key_name

from util.sql_util import get_next_record_from_db, filter_db, pdtc_sql_row, SQLModelMetaclass
from orm_import.utils import get_unique_tag
from util.auxiliary import my_exception
from typing import Optional
from pydantic import Field, BeforeValidator




@validate_call
def get_prop_pdtc(input):
    if not isinstance(input, str): raise ValidationError
    return get_unique_tag(input)
pdtc_prop=Annotated[str, BeforeValidator(get_prop_pdtc)]
    

from itertools import chain


from orm_import.utils import (
    get_object_for_tag,
    NAME_ESPCMP,NAME_ESPCMP_FILE,NAME_ESPDMP,NAME_ESPRHO,
    NAME_IDSURF,
    NAME_PART,NAME_WFN,
    NAME_DISPOL, NAME_PAIRPOL_FILE, NAME_MOLPOL,
)
from util.util import (
    NAME_BSISA, 
    NAME_GDMA,
    NAME_LISA,NAME_MBIS,
)

from orm_import.qcAPI_database import RecordStatus
from orm_import.database_declaration import (
    Wave_Function, ISA_Weights, ISD_SRF, Compound, Conformation,
    Distributed_Multipoles, MOM_File, Distributed_Polarisabilities,
    DMP_vs_DNS_ESP_SRF_File,DMP_ESP_SRF,DMP_ESP_SRF_Stats,DMP_ESP_SRF_File,DMP_vs_DNS_ESP_SRF,DMP_vs_DNS_ESP_SRF_Stats, FCHK_File, ElectrostaticPartitioning, ISD_SRF_File, DNS_ESP_SRF,DNS_ESP_SRF_Stats,DNS_ESP_SRF_File
)
# Types import
from pydantic import validate_call, ConfigDict, BaseModel
from typing import List, Tuple, Annotated
import uuid
import time
import requests

from  orm_import.qcAPI_database import RecordStatus
