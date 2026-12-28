import json
from hashlib import sha256
from pathlib import Path
from shutil import copyfile

import pytest
import requests
import yaml
from sqlmodel import Session, SQLModel, create_engine

from orm_import.database_declaration import Compound, Conformation, ElectrostaticPartitioning
from qcpAPI.bin.populate import main
from server_internal.populate.populate import populate_main
from server_internal.populate.util import population_summary
from workflow_utils import get_record, populate_wave_function, run_grand_cli, version_only_worker, workflow_server


ESP_TABLES = ("DMP_ESP_SRF", "MOL_ESP_SRF", "DMP_vs_DNS_ESP_SRF", "MOL_vs_DNS_ESP_SRF")


def test_multi_property_population(tmp_path, capsys):
    # Generate a commented, editable section for each requested property.
    main(["-p", *ESP_TABLES, "--example"])
    example = capsys.readouterr().out
    sections = yaml.safe_load(example)
    assert list(sections) == [name.lower() for name in ESP_TABLES]
    assert "# rank_mask" in example

    # Reverse the section order. Requests must still reach the server in CLI order.
    path = tmp_path / "maps.yml"
    sections["mol_esp_srf"] = {}
    path.write_text(yaml.safe_dump(dict(reversed(list(sections.items()))), sort_keys=False))
    with workflow_server(tmp_path, version_only_worker(tmp_path, "qcp_dens")) as (_, config):
        for args in ([], ["-f", str(path)]):
            output = run_grand_cli(config, "populate", "espdmp", *ESP_TABLES[1:], *args)
            assert [line for line in output.splitlines() if line in ESP_TABLES] == list(ESP_TABLES)


@pytest.mark.parametrize("content", [
    {"dmp_esp_srf": {}},
    {"dmp_esp_srf": {}, "mol_esp_srf": {}, "espdmp": {}},
    {"records": [{"surface_id": 1}]},
])
def test_validate_all_sections_before_submission(tmp_path, monkeypatch, content):
    from server_external.populate import main as implementation

    # Never submit unrelated or incomplete sections as unrestricted population requests.
    path = tmp_path / "input.yaml"
    path.write_text(yaml.safe_dump(content))
    monkeypatch.setattr(implementation, "submit_table", lambda *args: pytest.fail("unexpected submission"))
    with pytest.raises(ValueError):
        implementation.main([str(path)], "http://local", str(path), list(ESP_TABLES[:2]))


def test_population_summary_aligns_counts_and_tag_comments():
    # Mixed batches include exact matches, multiple producer versions and automatic KLDs.
    message = population_summary(ElectrostaticPartitioning, 4, 347, queued_kld=12,
                                 variants={"different code_tag A": 247, "different code_tag B": 9})
    assert message.splitlines() == [
        "ElectrostaticPartitioning",
        "- POPULATED  :   4",
        "- REUSED     : 347  (247 with different code_tag A)",
        "                    (9 with different code_tag B)",
        "- QUEUED KLD :  12",
        "Use --force to create the requested variants.",
    ]


def test_conformation_population_counts_existing_rows_once():
    # Vary the bond length so each input has a distinct geometry ID.
    records = [{"compound_id": "hydrogen", "elements": ["H", "H"],
                "coordinates": [[0, 0, 0], [0, 0, 0.7 + i / 1000]]} for i in range(85)]
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        # Populate the first 72 geometries before submitting the whole batch.
        compound = {"inchikey": "hydrogen", "elements": ["H", "H"], "bonds": [{"aid1": 1, "aid2": 2, "order": 1}]}
        populate_main(Compound, session, json={"records": [compound]})
        first = populate_main(Conformation, session, json={"records": records[:72]})
        result = populate_main(Conformation, session, json={"records": records})

        # The counters and omitted IDs describe the same existing rows.
        assert result["counts"]["already_there"] == 72
        assert result["counts"]["populated"] == 13
        assert "- POPULATED : 13\n- REUSED    : 72" in result["message"]
        assert sorted(result["ids"]["omitted"]) == sorted(first["ids"]["succeeded"])


def populate_water_from_example(tmp_path, monkeypatch, capsys, address, config):
    # Use the example unchanged with a bare YAML filename and its neighboring XYZ.
    xyz = Path(__file__).resolve().parent / "supplementary_files/conformations/h2o_nist.xyz"
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    main(["-p", "Conformation", "--example"])
    Path("input.yaml").write_text(capsys.readouterr().out)
    copyfile(xyz, "water.xyz")

    # Seed water locally so the round trip exercises only the CLI and database.
    compound = {"inchikey": "XLYOFNOQVPJJNP-UHFFFAOYSA-N", "elements": ["O", "H", "H"],
                "charge": 0, "multiplicity": 1,
                "bonds": [{"aid1": 1, "aid2": 2, "order": 1}, {"aid1": 1, "aid2": 3, "order": 1}]}
    response = requests.post(f"{address}/populate/Compound", json={"records": [compound]}, timeout=10)
    response.raise_for_status()
    main(["-p", "Conformation", "--config", str(config), "--files", "input.yaml"])
    row = get_record(address, "Conformation", compound_id=compound["inchikey"])
    assert row["elements"] == "O H H"
    return row["id"]


def test_population_examples_and_producer_versions(tmp_path, monkeypatch, capsys):
    # Generate table input offline and preserve its comments while editing the ID.
    main(["-p", "part", "--example"])
    example = capsys.readouterr().out
    record, = yaml.safe_load(example)["records"]
    assert record["method"] == "lisa" and record["settings"] == {"basis": "gbasis0", "lmax": 5}

    # Submit the generated file and verify the selected inputs in the actual row.
    environment = version_only_worker(tmp_path, "horton")
    environment["run_psi4"] = environment["horton"]
    camcasp = tmp_path / "camcasp.py"
    camcasp.write_text("print('1.0')\n")
    environment["camcasp"] = {**environment["horton"], "script": str(camcasp)}
    with workflow_server(tmp_path, environment) as (address, config):
        geometry_id = populate_water_from_example(tmp_path, monkeypatch, capsys, address, config)
        wave_function_id = populate_wave_function(address, config, geometry_id)
        path = tmp_path / "partitioning.yaml"
        path.write_text(example.replace(record["wave_function_id"], wave_function_id))
        run_grand_cli(config, "populate", "part", "--files", str(path))
        stored = get_record(address, ElectrostaticPartitioning.__name__, wave_function_id=wave_function_id)
        assert stored["code_tag"] == "fixture_producer@1.0"
        assert stored["method"] == record["method"] and json.loads(stored["settings"]) == record["settings"]

        # New schemas expose a plain hexadecimal lookup for canonical settings.
        if "settings_hash" in ElectrostaticPartitioning.model_fields:
            expected = sha256(stored["settings"].encode()).hexdigest()[:32]
            assert stored["settings_hash"] == expected
            url = f"{address}/get/{ElectrostaticPartitioning.__name__}"
            for digest, rows in ((expected, [stored]), ("0" * 32, [])):
                response = requests.get(url, params={"ids": "all", "settings_hash": digest}, timeout=10)
                response.raise_for_status()
                assert json.loads(response.json()["json"])["record"] == rows

        # Both CamCASP methods share a producer even when requested in the same file.
        methods = tmp_path / "camcasp.yaml"
        methods.write_text(yaml.safe_dump({"records": [
            {"wave_function_id": wave_function_id, "method": method} for method in ("gdma", "bsisa")
        ]}))
        run_grand_cli(config, "populate", "part", "--files", str(methods))
        for method in ("GDMA", "BSISA"):
            row = get_record(address, ElectrostaticPartitioning.__name__, wave_function_id=wave_function_id, method=method)
            assert row["code_tag"] == "camcasp@1.0"

        # Select one wave function for the finite-field calculation.
        capsys.readouterr()
        main(["-p", "Molecular_Polarizability", "--example"])
        molpol = tmp_path / "molpol.yaml"
        template = capsys.readouterr().out
        # Inherited parents must be complete. An explicit Psi4 schedule can create its own checkpoint.
        molpol.write_text(template.replace("wfn_id: inherit_all", f"wfn_id: [{wave_function_id}]"))
        assert "- POPULATED : 0" in run_grand_cli(config, "populate", "Molecular_Polarizability", "--files", str(molpol))
        molpol.write_text(template.replace("wfn_id: inherit_all", f"ids: [{wave_function_id}]"))
        run_grand_cli(config, "populate", "Molecular_Polarizability", "--files", str(molpol))

        # A producer upgrade reuses the existing job unless explicitly requested.
        Path(environment["horton"]["script"]).write_text("print('2.0')\n")
        for table, inputs in (("part", path), ("wfn", tmp_path / "levels.yaml"), ("Molecular_Polarizability", molpol)):
            args = ("populate", table, "--files", str(inputs))
            assert ": 1  (different code_tag:" in run_grand_cli(config, *args)
            assert "POPULATED : 1" in " ".join(run_grand_cli(config, *args, "--force").split())
            assert "POPULATED : 0" in " ".join(run_grand_cli(config, *args, "--force").split())


def test_multi_file_population_and_group_cascade(tmp_path):
    # Submit disjoint and repeated settings in a single client request.
    with workflow_server(tmp_path) as (address, config):
        files = []
        for index, sizes in enumerate(([201, 202], [202, 203])):
            path = tmp_path / f"settings-{index}.yaml"
            path.write_text(yaml.safe_dump({"records": [{"radial_points": size} for size in sizes]}))
            files.append(str(path))
        result = run_grand_cli(config, "populate", "grid_setup", "--files", *files)
        assert "grid_setup\n- POPULATED : 3\n- REUSED    : 1" in result

        # A group tree can list its child first or last and reuse the same membership.
        groups = {"records": [{"id": 1, "name": "parent", "lower": [2]},
                              {"id": 2, "name": "child", "upper": [1]}]}
        for field in ("succeeded", "omitted"):
            response = requests.post(f"{address}/populate/Group", json=groups, timeout=10)
            assert response.ok, response.text
            assert response.json()["ids"][field] == [1, 2]
        edge = get_record(address, "Group_to_Group")
        assert (edge["upper_group_id"], edge["lower_group_id"]) == (1, 2)
        response = requests.post(f"{address}/delete/Group", params={"cascade": True, "force": True,
                                                                    "filters": "id--1"}, timeout=10)
        response.raise_for_status()
        assert get_record(address, "Group")["id"] == 2
