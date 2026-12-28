"""Shared helpers for live qcpAPI workflow tests."""

from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
import gzip
import io
import json
import lzma
import math
import os
from pathlib import Path
from shlex import join, quote
import socket
import sys
import tarfile
from tempfile import TemporaryDirectory
from unittest.mock import patch
import warnings

import numpy as np

import pytest
import requests
import yaml
from qcp_global_utils.shell_processes.execution import run_shell_command

from qcp_objects.objects.properties import geometry

from orm_import.database_declaration import Conformation
from orm_import.qcAPI_database import RecordStatus
from server_external.launch_server import start_server
from util.config import load_worker_config
from server_external.client.util import DENSITY_OPERATIONS, get_python_exc_and_script
from server_external.populate.main import main as populate_cli
from util.code_version import populate_code_tag
from workflow_warnings import record_client_files, record_output, reported_job_warnings, warning_command


ROOT = Path(__file__).resolve().parents[1]
H2_INPUT = ROOT / "tests" / "supplementary_files" / "geometries" / "dummy" / "h2.xyz"
H2_INCHIKEY = "UFHFLCQGNIYNRP-UHFFFAOYSA-N"
MOLPOL_INPUT = ROOT / "tests" / "supplementary_files" / "molpol" / "molpol_ff.yaml"


def version_only_worker(directory, worker):
    # Queue-only tests identify a producer without installing its scientific backend.
    script = directory / "fixture_producer.py"
    script.write_text("print('1.0')\n")
    return {worker: {"python_env": Path(sys.prefix).name, "script": str(script)}}


def run_grand_cli(config, command, table, *args):
    """Reuse pytest's interpreter for repeated CLI calls. Workers still run separately."""
    from qcpAPI.cli import main

    argv = [command, "--config", str(config), "-p", table, *args]
    scratch = config.parent / "scratch"
    previous = set(scratch.glob("*_wid-*")) if command == "client" else set()
    stdout, stderr = io.StringIO(), io.StringIO()
    with warning_command(join(["qcp_api", *argv])):
        try:
            with chdir(config.parent), redirect_stdout(stdout), redirect_stderr(stderr):
                main(argv)
        finally:
            # Keep diagnostics attached to the job even when the CLI raises.
            for name, stream, target in (("stdout", stdout, sys.stdout), ("stderr", stderr, sys.stderr)):
                record_output(name, stream.getvalue().splitlines())
                print(stream.getvalue(), end="", file=target)
            if command == "client":
                for directory in sorted(set(scratch.glob("*_wid-*")) - previous):
                    record_client_files(directory)
    return stdout.getvalue()


def run_cli(config, command, table, *args):
    # Exercise the installed console entry point against the checkout under test.
    source_paths = [str(ROOT / "src")]
    if pythonpath := os.environ.get("PYTHONPATH"):
        source_paths.append(pythonpath)
    argv = [
        "env", f"PYTHONPATH={os.pathsep.join(source_paths)}",
        str(Path(sys.executable).with_name("qcp_api")), command,
        "--config", str(config), "-p", table, *args,
    ]
    cmd = f"cd -- {quote(str(config.parent))} && {join(argv)}"
    with warning_command(join(argv[2:])):
        result = run_shell_command(cmd, stdout_file=None, stderr_file=None, uncritical=True)
        for stream in ("stdout", "stderr"):
            record_output(stream, result[stream].splitlines())
    print(result["stdout"], end="")
    print(result["stderr"], end="", file=sys.stderr)

    # Report intact output so CI annotations can show the worker's actual error.
    if result["returncode"] != 0:
        stdout_tail = "\n".join(result["stdout"].splitlines()[-25:])
        stderr_tail = "\n".join(result["stderr"].splitlines()[-40:])
        pytest.fail(
            f"{command} {table} failed with exit code {result['returncode']}\n"
            f"STDOUT:\n{stdout_tail}\nSTDERR:\n{stderr_tail}",
            pytrace=False,
        )
    return result["stdout"]


def get_records(address, table, record_id="all", **filters):
    # Read matching records through the public API.
    params = {"ids": record_id, "filters": [f"{key}--{json.dumps(value)}" for key, value in filters.items()]}
    response = requests.get(f"{address}/get/{table}", params=params, timeout=10)
    response.raise_for_status()
    return json.loads(response.json()["json"])["record"]


def native_moments(address, partitioning_id):
    # Independent evaluations share the fit but have a calculation ID.
    rows = get_records(address, "Distributed_Multipoles", partitioning_id=partitioning_id)
    native, = (row for row in rows if row["side_result_from"] == f"ElectrostaticPartitioning%{partitioning_id}")
    return native


def get_record(address, table, record_id="all", **filters):
    # Require exactly one match for a single-row assertion.
    records = get_records(address, table, record_id, **filters)
    assert len(records) == 1, f"Expected one {table} record for {record_id}, got {records}"
    return records[0]


def check_completed_run(config, table, *, keep_workdir=False):
    # Probe the completed job and verify the requested worker directory policy.
    output = run_cli(config, "probe_server", table, "--refresh", "0")
    assert "[100.00%]" in output and "r,f,w=0,0," in output
    assert any((config.parent / "scratch").glob(f"{table}_*_wid-*")) == keep_workdir


@contextmanager
def open_run_archive(address, table, record_id, grid_hash=None):
    # Download the archive and check the enclosing directory is named for the job key.
    params = {"ids": record_id, "grid_hash": grid_hash}
    response = requests.get(f"{address}/get_file/{table}_Run_Files", params=params, timeout=10)
    response.raise_for_status()
    job_key = record_id if grid_hash is None else f"{record_id}_{grid_hash}"
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:xz") as bundle:
        storage_dir, = {name.split("/", 1)[0] for name in bundle.getnames()}
        assert storage_dir.startswith(f"{table}_{job_key}_WID-")
        assert storage_dir.endswith("_STORAGE")
        assert bundle.getmember(storage_dir).isdir()
        yield bundle, storage_dir


def populate_geometry(address, config, xyz_file, compound=None, charge=None, multiplicity=None):
    """Populate one XYZ geometry, using optional offline PubChem reference data."""
    # Use supplied compound metadata when available. Otherwise use the CLI's normal lookup.
    xyz_file = Path(xyz_file).resolve(strict=True)
    entry = {"geometry": str(xyz_file)}
    if compound is not None:
        entry.update({key: compound[key] for key in ("inchikey", "charge", "multiplicity")})
        for key, value in (("charge", charge), ("multiplicity", multiplicity)):
            if value is not None and value != entry[key]:
                raise ValueError(f"{key} disagrees with the supplied compound")

    else:
        entry.update(charge=0 if charge is None else charge,
                     multiplicity=1 if multiplicity is None else multiplicity)

    # Exercise the same file-based population path as the command-line workflow.
    with TemporaryDirectory(dir=config.parent) as directory:
        inputs = Path(directory) / "geometry.yaml"
        inputs.write_text(yaml.safe_dump([entry]))
        if compound is None:
            with warning_command(join(["populate", "-p", "Conformation", "--config", str(config),
                                       "--files", str(inputs)])):
                populate_cli([str(inputs)], address, str(config), "Conformation")
        else:
            # Preserve implicit parent creation and replace only the external lookup.
            def lookup(keys, **kwargs):
                assert keys == [compound["inchikey"]]
                return [compound]
            with patch("server_external.populate.populate_extension.load_pubchem_data", side_effect=lookup):
                populate_cli([str(inputs)], address, str(config), "Conformation")

    # Retrieve this geometry by its ORM identifier even when the database has other conformations.
    geom = geometry(str(xyz_file), charge=entry["charge"], multiplicity=entry["multiplicity"])
    geom.units.LENGTH = "BOHR"
    expected = Conformation(elements=geom.atom_types, coordinates=geom.coordinates)
    record = get_record(address, "Conformation", expected.id)
    assert record["elements"] == expected.elements
    assert record["num_nuclei"] == len(geom.atom_types)
    if compound is not None:
        assert record["compound_id"] == get_record(address, "Compound", compound["inchikey"])["inchikey"]
    return record


def populate_h2_geometry(address, config):
    # Supply the H2 compound locally and check the reference bond length in bohr.
    compound = {
        "inchikey": H2_INCHIKEY,
        "elements": ["H", "H"],
        "bonds": [{"aid1": 1, "aid2": 2, "order": 1}],
        "charge": 0,
        "multiplicity": 1,
    }
    record = populate_geometry(address, config, H2_INPUT, compound=compound)
    coordinates = [float(value) for value in record["coordinates"].split()]
    assert math.isclose(math.dist(coordinates[:3], coordinates[3:]), 1.3983973, rel_tol=1e-6)
    return record["id"]


def populate_water_geometry(address, config):
    # Seed water locally so the test works without a PubChem connection.
    water = {
        "inchikey": "XLYOFNOQVPJJNP-UHFFFAOYSA-N",
        "elements": ["O", "H", "H"],
        "bonds": [{"aid1": 1, "aid2": atom, "order": 1} for atom in (2, 3)],
        "charge": 0,
        "multiplicity": 1,
    }
    xyz_file = ROOT / "tests" / "supplementary_files" / "conformations" / "h2o_nist.xyz"

    return populate_geometry(address, config, xyz_file, compound=water)


def populate_wave_function(address, config, conformation_id, basis="sto-3g", *, method="hf"):
    # Queue the requested level for the geometry and return its pending row ID.
    levels = config.parent / "levels.yaml"
    levels.write_text(
        yaml.safe_dump([{"method": method, "basis": basis, "protocol": {"type": "pk"}}])
    )
    run_cli(config, "populate", "Wave_Function", "--files", str(levels))
    wave_function = get_record(address, "Wave_Function", conformation_id=conformation_id, method=method, basis=basis)
    assert wave_function["conformation_id"] == conformation_id
    assert wave_function["method"] == method
    assert wave_function["basis"] == basis
    assert wave_function["status"] == RecordStatus.pending
    return wave_function["id"]


@contextmanager
def workflow_server(work_dir, environment=None, *, storage_dir=None, database=None):
    # Give each run its own database, storage, and loopback address.
    database = database or work_dir / "hirshfeld.db"
    (work_dir / "scratch").mkdir()
    storage_dir = storage_dir or work_dir / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    host = "127.0.0.1"
    with socket.socket() as listener:
        listener.bind((host, 0))
        port = listener.getsockname()[1]
    address = f"http://{host}:{port}"
    config = work_dir / "hirshfeld.yaml"
    config.write_text(yaml.safe_dump({
        "host": host,
        "port": port,
        "database_file": str(database),
        "storage_info": {"storage_root_directory": str(storage_dir)},
        "environment": environment or {},
    }))

    print(f"Workflow database: {database}", flush=True)
    with start_server(str(config)):
        yield address, config


@pytest.fixture(scope="module")
def worker_environment(pytestconfig):
    # Resolve overrides from the pytest invocation and the default from this checkout.
    override = os.environ.get("QCPAPI_WORKER_CONFIG")
    config = ROOT / "install" / "env_setup.yml"
    if override:
        config = pytestconfig.invocation_params.dir / override
        warnings.warn(
            f"Using worker configuration {config}. Set QCPAPI_WORKER_CONFIG only when you "
            "intend to override install/env_setup.yml.",
            stacklevel=1,
        )
    return load_worker_config(str(config.resolve())).model_dump()["environment"]


def download(address, table, job_id):
    # Read the scientific file attached to this job, unpacking stored inputs if needed.
    response = requests.get(f"{address}/get_file/{table}", params={"ids": job_id}, timeout=30)
    response.raise_for_status()
    data = response.content
    assert data, (table, job_id)
    if data.startswith(b"\xfd7zXZ\x00"):
        return lzma.decompress(data)
    if data.startswith(b"\x1f\x8b"):
        return gzip.decompress(data)
    return data


def populate_record(address, table, record, *, params=None):
    # Submit inputs to the server and require a successful response from this specific stage.
    response = requests.post(f"{address}/populate/{table}", json={"records": [record]}, params=params, timeout=30)
    assert response.ok, f"populate {table}: {response.status_code} {response.text}"
    return response.json()


def worker_code_tag(address, config, worker):
    # Register the executable which will produce the result.
    command = get_python_exc_and_script(str(config), worker)
    with warning_command(join([*command, "--version"])):
        return populate_code_tag(address, command)


@dataclass
class Workflow:
    address: str
    config: Path
    workers: dict
    conformation: dict
    completed: dict = field(default_factory=dict)

    def queue_wave_function(self, method="hf", basis="sto-3g"):
        # Exercise the worker handoff with a density-fitted wave function.
        protocol = {"type": "df", "df_basis": "def2-universal-jkfit"}

        # Target this conformation when multiple molecules share the workflow database.
        fields = {"method": method, "basis": basis, "protocol": protocol,
                  "code_tag": worker_code_tag(self.address, self.config, "run_psi4")}
        result = populate_record(self.address, "Wave_Function", fields, params={"ids": self.conformation["id"]})
        wave_function_id, = result["ids"]["succeeded"]
        return wave_function_id


def run_stage(job):
    # Reuse verified stages within this geometry's workflow.
    completed = job.workflow.completed
    if job.tag in completed:
        previous = completed[job.tag]
        assert type(previous) is type(job), f"Duplicate workflow tag {job.tag}"
        return previous
    missing = [tag for tag in job.requires if tag not in completed]
    assert not missing, f"{job.tag} requires completed stages: {', '.join(missing)}"
    require_workers(job.workflow.workers, job.worker)
    if job.expects_kld:
        require_workers(job.workflow.workers, "qcp_dens")

    # Publish the tag only after the populated job succeeds and its outputs pass.
    print(f"{job.tag}: {job.description}", flush=True)
    job.populate()
    with reported_job_warnings() as job.reported_warnings:
        job.run()
    job.check()
    completed[job.tag] = job
    return job


def map_values(address, table, job_id, mesh):
    vertices = mesh["vertices"]
    # Verify the map uses the mesh vertices in order and has one finite scalar per vertex.
    data = json.loads(download(address, table, job_id))
    from hashlib import sha256
    assert data["grid_points_sha256"] == sha256(np.asarray(vertices, dtype="<f8").tobytes()).hexdigest()
    assert data["weights_sha256"] == mesh["weights_sha256"]
    assert data["triangles_sha256"] == mesh["triangles_sha256"]
    assert data["num_vertices"] == len(vertices) and data["energy_units"] == "kJ/mol"
    assert {"vertices", "faces", "_weights", "values", "density_units"}.isdisjoint(data)
    values = np.asarray(data.get("scalars", data.get("surface_values")), dtype=float)
    assert values.shape == (len(vertices),) and np.isfinite(values).all()
    # Check the statistics row belongs to this result and describes these vertex values.
    stats_table = table.removesuffix("_File") + "_Stats"
    stats = (get_record(address, stats_table, job_id) if table == "DNS_ESP_SRF_File"
             else get_record(address, stats_table, evaluation_id=job_id))
    for field, expected in {"mean": np.average(values, weights=mesh["_weights"][mesh["weight_type"]]), "min": values.min(), "max": values.max()}.items():
        assert stats[field] == pytest.approx(expected)
    return values


def require_workers(environment, *names):
    # A partially configured machine can still run independent scientific branches.
    required = {"qcp_dens" if name in DENSITY_OPERATIONS else name for name in names}
    missing = required.difference(environment)
    if missing:
        pytest.skip(f"Missing scientific workers: {', '.join(sorted(missing))}")


def complete_cascade_fixture(address, compound, wfn, partition_id):
    # Seed group memberships and use the existing grand workflow checkpoint.
    groups = {"records": [{"id": 1, "name": "parent", "lower": [2]},
                          {"id": 2, "name": "child", "leaves": [compound]}]}
    requests.post(f"{address}/populate/Group", json=groups, timeout=10).raise_for_status()
    # Exercise distributed-polarisability result submission with small file and summary fixtures.
    table = "Distributed_Polarisabilities"
    fields = {"wave_function_id": wfn, "partitioning_id": partition_id}
    populate_record(address, table, fields)
    job = get_record(address, table, **fields)
    response = requests.get(f"{address}/get_next/{table}", params={"record_id": job["id"], "for_production": False},
                            timeout=10)
    response.raise_for_status()
    worker = response.json()["worker_id"]
    for target in ("Pairwise_Polarisabilities_File", f"{table}_Run_Files"):
        response = requests.post(f"{address}/upload_file/{target}/{job['id']}",
                                 files={"file": ("fixture.bin", b"test fixture")}, timeout=10)
        response.raise_for_status()
    summary = {"id": job["id"], "messages": "fixture", "warnings": "", "errors": "", "machine": "localhost"}
    response = requests.put(f"{address}/fill/{table}/{worker}", json={"main_record": {**job, "status": RecordStatus.succeeded},
                            "sub_entries": {f"{table}_Run_Summary": summary}}, timeout=10)
    assert response.ok, response.text


def verify_table_cascades(work_dir, source_database):
    """Delete each public table through HTTP against its own copy of the populated graph."""
    import sqlite3
    from contextlib import closing
    from orm_import.utils import object_mapper

    # Each case starts from the same snapshot. The API's private storage root excludes source archives.
    work_dir.mkdir()
    database = work_dir / "cascade.db"
    with closing(sqlite3.connect(source_database)) as source, closing(sqlite3.connect(database)) as clone:
        source.backup(clone)
        with workflow_server(work_dir, database=database) as (address, config):
            for model in sorted(set(object_mapper.values()), key=lambda model: model.__name__):
                source.backup(clone)
                assert clone.execute(f'SELECT 1 FROM "{model.__tablename__}" LIMIT 1').fetchone(), model.__name__
                response = requests.post(f"{address}/delete/{model.__name__}",
                                         params={"cascade": True, "force": True}, timeout=30)
                assert response.ok, (model.__name__, response.text)
                assert clone.execute(f'SELECT count(*) FROM "{model.__tablename__}"').fetchone() == (0,)
                assert not clone.execute("PRAGMA foreign_key_check").fetchall(), model.__name__
