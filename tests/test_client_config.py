"""Shared configuration for qcp_api run and client."""
from unittest.mock import Mock

import pytest
import yaml

from util import config


@pytest.mark.parametrize("host, target", [
    ("0.0.0.0", "127.0.0.1"), ("::", "[::1]"), ("::1", "[::1]"), ("example.org", "example.org"),
])
def test_config_address_and_explicit_checks(tmp_path, monkeypatch, host, target):
    # Both commands can read the same file without contacting the server.
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(dict(host=host, port=8000, database_file="test.db", environment={},
                                        storage_info={"storage_root_directory": str(tmp_path)})))
    online, offline = Mock(), Mock()
    monkeypatch.setattr(config.server_communication, "check_server", online)
    monkeypatch.setattr(config, "check_address", offline)
    client = config.load_worker_config(str(path))
    server = config.load_server_config(str(path))
    address = f"http://{target}:8000"
    assert client.normalized_address == server.normalized_address == client.address == address
    online.assert_not_called()
    offline.assert_not_called()

    # Client and server have opposite requirements at startup.
    assert client.check_server() == server.check_server(expect_running=False) == address
    online.assert_called_once_with(address)
    offline.assert_called_once_with(address, negate=True)


def test_client_settings_override_only_supplied_fields(tmp_path, monkeypatch):
    from qcpAPI.bin import client
    from util.run_utils import ClientSettings

    # Load server and worker settings from the same YAML, including imported values.
    path = tmp_path / "config.yaml"
    defaults = tmp_path / "defaults.yaml"
    defaults.write_text("client: {num_threads: 4, num_subworkers: 2, test: true}")
    options = dict(batch_size=3, memory_GB=2.5, max_iter=40, delay=10, scratch_dir=str(tmp_path),
                   keep_workdir=True, output=dict(store_map=True, store_surface_density=False))
    path.write_text(yaml.safe_dump(dict(host="localhost", port=8000, imports=str(defaults), max_threads=6,
                                        database_file="test.db", storage_info={"storage_root_directory": str(tmp_path)},
                                        environment={}, client=options)))
    assert config.load_server_config(str(path)).max_threads == 6
    assert config.load_server_config(str(path), max_threads=3).max_threads == 3

    # The grouped comparison keeps trial maps in scratch even with a global file preference.
    invoke = Mock()
    monkeypatch.setattr(client, "main_internal", invoke)
    args = ["-c", str(path), "-p", "eval_mupo_esp", "--surface-id", "all"]
    client.main(args)
    loaded = invoke.call_args.args[0]
    settings = ClientSettings.from_config(loaded)
    assert settings.num_threads == 4 and settings.memory_GB == 2.5
    assert not settings.output.store_map and not settings.output.store_surface_density
    assert settings.scratch_dir == str(tmp_path) and settings.test
    assert loaded.client.keep_workdir and loaded.client.num_subworkers == 2
    assert loaded.client.max_iter == 40 and loaded.client.delay == 10

    # Explicit false and zero are valid overrides. Other YAML settings remain intact.
    client.main([*args, "-n", "3", "--no-store-map", "--no-keep-workdir", "--no-test", "-d", "0"])
    current = invoke.call_args.args[0].client
    assert current.num_threads == 3 and current.batch_size == 3 and current.delay == 0
    assert not current.test and not current.keep_workdir
    assert not current.output.store_map and not current.output.store_surface_density
    with pytest.raises(SystemExit):
        client.main([*args, "--batch-size", "1"])


def test_conflicting_import_and_cycle(tmp_path):
    # File conflicts remain errors even with the new CLI override layer.
    first, second = tmp_path / "first.yml", tmp_path / "second.yml"
    first.write_text(yaml.safe_dump(dict(imports=str(second), host="one")))
    second.write_text("host: two")
    with pytest.raises(ValueError, match="Conflicting values for host"):
        config.load_worker_config(str(first))
    second.write_text(yaml.safe_dump(dict(imports=str(first))))
    with pytest.raises(ValueError, match="Circular configuration import"):
        config.load_worker_config(str(first))


@pytest.mark.parametrize("selection", ["density_eval", "wfn"])
def test_failed_batch_stops_pool_before_scratch_cleanup(tmp_path, monkeypatch, selection):
    from contextlib import contextmanager
    from server_external.client import main, workflow

    # A worker may still be reading cached files while the pool shuts down.
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(dict(host="localhost", port=8000, environment={},
                                        client={"scratch_dir": str(tmp_path)})))
    events = []

    @contextmanager
    def pool(size):
        try:
            yield object()
        finally:
            assert list((tmp_path / "worker_registries").iterdir())
            events.append("closed")

    def fail(*args):
        events.append("started")
        raise RuntimeError("batch failed")

    monkeypatch.setattr(config.server_communication, "check_server", Mock())
    monkeypatch.setattr(workflow, "worker_commands", Mock(return_value={}))
    monkeypatch.setattr(main, "worker_pool", pool)
    monkeypatch.setattr(main, "process_block", fail)
    monkeypatch.setattr(workflow, "iter_job_batches", Mock(return_value=[(([1], None, {}), {})]))
    monkeypatch.setattr(workflow.JobGroup, "blocks", Mock(return_value=[[1]]))
    monkeypatch.setattr("server_external.client.density.claim_density", Mock(return_value=[1]))

    # Both workflow types share one processing loop and unwind their own registries.
    with pytest.raises(RuntimeError, match="batch failed"):
        main.main(config.load_worker_config(str(path)), property_chain=[selection])
    assert events == ["started", "closed"]
    assert not list((tmp_path / "worker_registries").iterdir())
