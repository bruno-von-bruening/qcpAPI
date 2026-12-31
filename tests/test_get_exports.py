import json
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from sqlmodel import Session, create_engine

from server_internal.get.get import get_functions
from server_internal.get.get_main import (
    Distributed_Multipoles, Molecular_Multipoles, get_object, get_object_for_tag,
    message_tracker, plain_scalar_table,
)


@pytest.mark.parametrize("rank", [None, 1, 3])
def test_statistics_export_matches_model_rows(rank, monkeypatch):
    # Include nulls, booleans and enough rows to cross a fetch boundary.
    model = get_object_for_tag("DMP_vs_RHO_MAP_Stats")
    engine = create_engine("sqlite://")
    model.__table__.create(engine)
    values = {column.name: 0.125 for column in model.__table__.columns if not column.nullable}
    values["max"] = float("inf")
    with Session(engine) as session:
        session.connection().execute(model.__table__.insert(), [
            dict(values, id=i, rank_mask=1 + i % 2, molecular=bool(i % 2)) for i in range(1001)
        ])

        # Use the original ORM path as the reference for the complete JSON payload.
        filters = {} if rank is None else {"rank_mask": rank}
        expected = get_object(session, message_tracker(), model, ["all"], filters=filters)[1]
        app = get_functions(FastAPI(), Annotated[Session, Depends(lambda: session)])
        endpoint = next(route.endpoint for route in app.routes if route.path == "/get/{object}")
        monkeypatch.setattr("server_internal.get.get.get_object", lambda *a, **k: pytest.fail("ORM fallback"))
        args = [] if rank is None else [f"rank_mask--{rank}"]
        response = endpoint(session, "DMP_vs_RHO_MAP_Stats", [], args, ["all"], None)
        assert json.loads(response["json"]) == json.loads(expected.model_dump_json())


def test_multipoles_keep_model_conversions():
    assert not plain_scalar_table(Molecular_Multipoles)
    assert not plain_scalar_table(Distributed_Multipoles)
