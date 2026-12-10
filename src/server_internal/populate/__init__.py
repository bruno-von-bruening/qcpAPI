from util.import_helper import *
from pydantic import BaseModel, validate_call
val_call=validate_call(config=dict(arbitrary_types_allowed=True), validate_return=True)
from typing import List
import time

from orm_import.utils import get_object_for_tag

from fastapi import HTTPException
from sqlmodel import select
from http import HTTPStatus
from orm_import.utils import (
    get_unique_tag,
    NAME_ESPCMP,NAME_ESPCMP_FILE,NAME_ESPDMP,NAME_ESPRHO,NAME_IDSURF,NAME_PART,NAME_WFN, NAME_GROUP, 
    NAME_DISPOL, NAME_MOLPOL,
)
from util.util import (
    analyse_exception, my_exception, 
)
from util.sql_util import create_record, get_primary_key, get_primary_key_name
import numpy as np

from orm_import.database_declaration import (
    Wave_Function,ISA_Weights,IsoDens_Surf_File,IsoDens_Surface,ElectrostaticPartitioning, RHO_ESP_Map, DMP_ESP_Map, DMP_vs_RHO_ESP_Map, Compound, Conformation,
    Group, Group_to_Group, Compound_to_Group, 
    Distributed_Polarisabilities, Pairwise_Polarisabilities_File, Molecular_Polarizability, Code
)

from util.trackers import message_tracker, track_ids

from util.sql_util import SQLModelMetaclass, get_connections, get_ids_for_table, get_duplicate_entries, get_defining_attributes
from util.sql_util import get_primary_key, get_primary_key_name

from util.type_helpers.data_types import Wave_Function_pass
from sqlalchemy.orm import Session