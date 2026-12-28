from unittest.mock import Mock

import pytest
import requests

from qcpAPI.cli import main


@pytest.mark.parametrize("command", [
    ["operations", "reset", "-p", "electrostatic_partitioning", "--filters", "method__bsisa", "status__-2"],
    ["operations", "reset", "-p", "part", "--force"],
    ["progress_info", "-p", "part"], ["restart"], ["schema_update"], ["storage_info"],
])
def test_validate_before_network(command, monkeypatch, tmp_path):
    # Reject missing, conflicting or incomplete addresses before the first request.
    config = tmp_path / "server.yaml"
    config.write_text("host: localhost\n")
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("unexpected request"))
    for target in ([], ["-a", "http://localhost"], ["-a", "localhost:0"], ["-c", str(config)],
                   ["-a", "localhost:9000", "-c", str(config)]):
        with pytest.raises(SystemExit) as error:
            main(command + target)
        assert error.value.code == 2


@pytest.mark.parametrize("failure", [requests.Timeout(), requests.ConnectionError(), None])
def test_unreachable_stops_reset(monkeypatch, tmp_path, capsys, failure):
    # A failed check must never reach the mutation endpoint.
    config = tmp_path / "server.yaml"
    config.write_text("host: 0.0.0.0\nport: 9123\n")
    get = Mock(side_effect=failure, return_value=Mock(status_code=503))
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("unexpected reset"))
    with pytest.raises(SystemExit) as error:
        main(["operations", "reset", "-p", "part", "--force", "-c", str(config)])
    assert error.value.code == 1
    assert "127.0.0.1:9123" in capsys.readouterr().err
    get.assert_called_once_with("http://127.0.0.1:9123", timeout=2, allow_redirects=False)


def test_server_template_requires_explicit_port(tmp_path, monkeypatch, capsys):
    import yaml

    # Generating a template stays offline and leaves the port for the operator.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("unexpected request"))
    with pytest.raises(SystemExit):
        main(["run"])
    config = tmp_path / "config.yaml"
    assert yaml.safe_load(config.read_text())["port"] is None
    with pytest.raises(SystemExit) as error:
        main(["run", "-c", str(config)])
    assert error.value.code == 2
    assert "host and port" in capsys.readouterr().err
