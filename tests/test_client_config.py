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
