from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from server_external.populate.main import main
from orm_import.database_declaration import Conformation
from server_external.populate.populate_extension import load_pubchem_data


def test_inline_conformation_normalizes_once_across_submission(tmp_path, monkeypatch):
    # Start with an input that requires centering and rotation.
    record = {"compound_id": "water", "elements": ["O", "H", "H"],
              "coordinates": [1.1234567891, 2, 3, 2, 3, 4, 0, 2, 4]}
    inputs = tmp_path / "inline.yaml"
    inputs.write_text(yaml.safe_dump([record]))
    post = Mock()
    monkeypatch.setattr("server_external.populate.main.post_populate", post)

    # Population sends the generated ID and coordinates together.
    main([str(inputs)], "http://localhost", str(inputs), "Conformation")
    post.assert_called_once()
    sent, = post.call_args.kwargs["json"]["records"]
    assert sent == Conformation(**record).model_dump()
    monkeypatch.setattr("qcp_orm.tables.tables.normalize_coordinates",
                        lambda *args: pytest.fail("server normalized an identified geometry"))
    assert Conformation(**sent).model_dump() == sent


def test_direct_lookup_preserves_key_order_and_selects_lowest_cid(tmp_path, monkeypatch):
    # PubChem can return candidates in a different order from the request.
    monkeypatch.chdir(tmp_path)
    candidates = [SimpleNamespace(inchikey=key, cid=cid) for key, cid in [("B", 8), ("A", 5), ("B", 2)]]
    lookup = Mock(return_value=candidates)
    monkeypatch.setattr("pubchempy.get_compounds", lookup)
    monkeypatch.setattr("helper.pubchempy_handler.pubchem_handler",
                        lambda input: Mock(to_database_entry=lambda: {"cid": input.cid}))

    # Repeat an ambiguous key to verify that the report counts both occurrences.
    keys = ["B", "A", "B"]
    assert load_pubchem_data(keys) == [{"cid": 2}, {"cid": 5}, {"cid": 2}]
    lookup.assert_called_once_with(keys, "inchikey", record_type="2d")
    report, = tmp_path.glob("population_warnings_*.txt")
    assert "Multiple PubChem matches: 2" in report.read_text()


def test_missing_pubchem_matches_abort_conformation_batch(tmp_path, monkeypatch, caplog):
    # Reuse one geometry with explicit keys to exercise a partially matched batch.
    geometry = Path(__file__).parent / "supplementary_files/conformations/h2o_nist.xyz"
    keys = ["XLYOFNOQVPJJNP-UHFFFAOYSA-N", "VNWKTOKETHGBQD-UHFFFAOYSA-N",
            "LFQSCWFLJHTTHZ-UHFFFAOYSA-N", "XLYOFNOQVPJJNP-UHFFFAOYSA-O"]
    monkeypatch.chdir(tmp_path)
    inputs = tmp_path / "conformations.yaml"
    inputs.write_text(yaml.safe_dump([{"geometry": str(geometry), "inchikey": key} for key in keys]))
    monkeypatch.setattr("receiver.get_request.get_row", Mock(return_value={"json": '{"record":[]}'}))
    monkeypatch.setattr("pubchempy.get_compounds", Mock(return_value=[SimpleNamespace(inchikey=keys[0], cid=i) for i in (5, 2)]))
    post = Mock()
    monkeypatch.setattr("server_external.populate.main.post_populate", post)

    # All missing keys and their original input locations appear in one error.
    with pytest.raises(ValueError, match="PubChem returned no match") as error:
        main([str(inputs)], "http://localhost", str(inputs), "Conformation")
    report, = tmp_path.glob("population_warnings_*.txt")
    assert str(report) in str(error.value)
    details = report.read_text()
    assert f"{keys[0]}: selected CID 2 from [2, 5]" in details
    for number, key in enumerate(keys[1:], start=2):
        assert f"{inputs} record {number} ({geometry}): supplied {key}, RDKit {keys[0]}" in details
    post.assert_not_called()

    # The console carries counts while the report retains the individual identifiers.
    for heading in ("MAJOR RDKit InChIKey mismatches (connectivity block differs): 2",
                    "MINOR RDKit InChIKey mismatches (connectivity block matches): 1",
                    "Multiple PubChem matches: 1", "Missing PubChem matches: 3"):
        assert heading in caplog.text and heading in details
    assert all(key not in caplog.text for key in keys)


def test_normalization_errors_are_reported_before_lookup(tmp_path, monkeypatch):
    # Exercise failure handling without depending on numerical differences between LAPACK builds.
    monkeypatch.chdir(tmp_path)
    message = "Test on normalization of coordinates failed: off-diagonals larger than zero(1e-08)"
    monkeypatch.setattr("server_external.populate.main.Conformation.__init__", Mock(side_effect=ValueError(message)))
    lookup = Mock()
    monkeypatch.setattr("receiver.get_request.get_row", lookup)
    geometry = Path(__file__).parent / "supplementary_files/conformations/h2o_nist.xyz"
    inputs = tmp_path / "batch.yaml"
    inputs.write_text(yaml.safe_dump([{"geometry": str(geometry)}, {"coordinates": [0, 0, 0], "elements": ["H"]}]))

    # Preserve the original ORM diagnostics for both geometry-file and inline inputs.
    with pytest.raises(ValueError, match="2 invalid conformation records"):
        main([str(inputs)], "http://localhost", str(inputs), "Conformation")
    report, = tmp_path.glob("population_warnings_*.txt")
    details = report.read_text()
    assert f"record 1 ({geometry}): {message}" in details
    assert f"record 2: {message}" in details
    lookup.assert_not_called()
