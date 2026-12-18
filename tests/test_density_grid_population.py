"""Exercise grid population independently of downstream ESP jobs."""

import json
from shlex import join

import pytest
import requests
import yaml
from sqlmodel import Session, create_engine
from orm_import.database_declaration import ISD_SRF, Wave_Function, grid_setup
from orm_import.qcAPI_database import RecordStatus
from qcp_global_utils.shell_processes.execution import run_shell_command
from server_external.client.util import get_python_exc_and_script
from workflow_utils import (
    Workflow, get_record, get_records, populate_h2_geometry, require_workers, run_cli,
    worker_environment, workflow_server,
)


@pytest.fixture
def workflow(tmp_path, worker_environment):
    # Keep candidate grids out of the shared scientific workflow database.
    with workflow_server(tmp_path, worker_environment) as (address, config):
        conformation = populate_h2_geometry(address, config)
        yield Workflow(address, config, worker_environment, get_record(address, "Conformation", conformation))


@pytest.mark.extended
def test_cli_populate_density_esp_with_selected_grid(workflow, tmp_path):
    # Grid selection only needs successful parent rows.
    wfn_id = workflow.queue_wave_function()
    database = yaml.safe_load(workflow.config.read_text())["database_file"]
    engine = create_engine(f"sqlite:///{database}")
    with Session(engine) as session:
        wfn = session.get(Wave_Function, wfn_id)
        wfn.status = RecordStatus.succeeded
        surface = ISD_SRF(wave_function_id=wfn_id, code_tag=wfn.code_tag, status=RecordStatus.succeeded)
        session.add(surface)
        session.commit()
        surface_id = surface.id
    engine.dispose()

    # Register two candidate grids and explicitly select one for population.
    grids = [grid_setup(radial_points=n) for n in (77, 79)]
    inputs = tmp_path / "inputs.yaml"
    inputs.write_text(yaml.safe_dump({"records": [grid.model_dump(mode="json") for grid in grids]}))
    run_cli(workflow.config, "populate", "grid_setup", "--files", str(inputs))
    selection = {"surface_id": surface_id, "grid_id": grids[0].grid_hash}
    inputs.write_text(yaml.safe_dump({"records": [selection]}))
    for _ in range(2):
        run_cli(workflow.config, "populate", "DNS_ESP_SRF", "--files", str(inputs))
    reference = get_record(workflow.address, "DNS_ESP_SRF", **selection)
    assert reference["status"] == RecordStatus.pending

    # Reuse an explicitly equivalent switch and keep an unswitched job on the same grid.
    assert reference["settings"]["range_sep"]["iterations"] == 3
    for profile in (reference["settings"]["range_sep"], None):
        inputs.write_text(yaml.safe_dump({"records": [{**selection, "settings": {"range_sep": profile}}]}))
        run_cli(workflow.config, "populate", "DNS_ESP_SRF", "--files", str(inputs))
    variants = get_records(workflow.address, "DNS_ESP_SRF", **selection)
    assert len(variants) == len({row["eval_hash"] for row in variants}) == 2

    # Verify selection without launching a density calculation.
    assert not get_records(workflow.address, "DNS_ESP_SRF", surface_id=surface_id, grid_id=grids[1].grid_hash)


def test_populate_density_trial_grids(workflow):
    # Read the catalog from the same environment as the configured density worker.
    require_workers(workflow.workers, "qcp_dens")
    python, _ = get_python_exc_and_script(str(workflow.config), "qcp_dens")
    command = join([python, "-I", "-m", "qcp_density_operations.trial_grids"])
    catalog = json.loads(run_shell_command(command, stdout_file=None, stderr_file=None)["stdout"])
    assert isinstance(catalog, dict) and catalog

    # Convert both density-controller options and nested molecular grids to ORM rows.
    recipes = {}
    for name, config in catalog.items():
        assert isinstance(config, dict) and config, name
        try:
            row = grid_setup.from_horton_grid(config) if "radial" in config else grid_setup.from_density_grid(**config)
        except ValueError as error:
            pytest.fail(f"Invalid qcp_dens trial grid {name!r}: {error}")
        recipes[name] = row.model_dump(mode="json")

    # Populate every named recipe, including any aliases that share a grid hash.
    url = f"{workflow.address}/populate/grid_setup"
    payload = {"records": list(recipes.values())}
    for attempt in range(2):
        response = requests.post(url, json=payload, timeout=30)
        response.raise_for_status()
        counts = response.json()["counts"]
        assert counts["populated"] + counts["already_there"] == len(recipes)
        if attempt:
            assert counts["already_there"] == len(recipes)

    # Verify the persisted settings for each trial, including the angular cap and rotation.
    stored = {row["grid_hash"]: row for row in get_records(workflow.address, "grid_setup")}
    for name, recipe in recipes.items():
        assert stored[recipe["grid_hash"]] == recipe, name
