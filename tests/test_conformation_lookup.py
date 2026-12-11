import json

import pytest

from orm_import.database_declaration import Conformation, Wave_Function
from server_external.client.registry import ChainRegistry
from server_internal.get.get_ext import return_data


def test_stored_conformation_survives_worker_lookup(tmp_path, monkeypatch):
    # IDs can be checked using the stored coordinates even with a coarse storage precision.
    conf = Conformation(compound_id="test", elements=["O", "H", "H"], coordinate_decimals=3,
                        coordinates=[[0.234, 1.23, 1.513], [2.321, 1.42, -1.19], [-1.23, 2.2, 3.3]])
    row = conf.model_dump()
    wfn = Wave_Function(method="hf", basis="sto-3g", conformation_id=conf.id)

    # A worker claim includes the conformation as a serialized dependency.
    claim = return_data(worker_id="worker", record_type="Wave_Function", record=wfn,
                        sub_entries={"Conformation": row})
    assert claim.sub_entries["Conformation"].model_dump() == row

    # Direct lookups preserve the same stored geometry and still reject an unrelated row.
    registry = ChainRegistry("unused", tmp_path)
    monkeypatch.setattr("server_external.client.registry.get_row",
                        lambda *args, **kwargs: {"json": json.dumps({"record": [row]})})
    loaded = registry.resolve(Conformation, conf.id)
    assert loaded.model_dump() == row
    assert registry.resolve(Conformation, conf.id) is loaded
    with pytest.raises(ValueError, match="Unexpected Conformation ID"):
        registry.resolve(Conformation, "wrong-id")

    # An uncached response must also match its own coordinates on both client paths.
    row["coordinates"] = "0 0 0 0 0 0 0 0 0"
    with pytest.raises(ValueError, match="ID does not match"):
        ChainRegistry("unused", tmp_path).resolve(Conformation, conf.id)
    with pytest.raises(ValueError, match="ID does not match"):
        return_data(worker_id="worker", record_type="Wave_Function", record=wfn,
                    sub_entries={"Conformation": row})
