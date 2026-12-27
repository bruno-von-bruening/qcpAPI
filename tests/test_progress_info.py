from types import SimpleNamespace

import pytest

from qcpAPI.cli import main
from server_external import probe_server


@pytest.mark.parametrize("command", ["progress_info", "probe_server"])
def test_progress_names(monkeypatch, capsys, command):
    # Both commands keep the API keys and shorten only the displayed labels.
    counts = dict(succeeded=2, failed=1, pending=1, running=1, recently_active_workers=1,
                  waiting_for_parent=3, failed_parent=4, worker_lost=2)
    monkeypatch.setattr("util.server_communication.check_server", lambda address: None)
    monkeypatch.setattr(probe_server.requests, "get", lambda url: SimpleNamespace(status_code=200, json=lambda: counts))
    main([command, "-a", "http://localhost:8000", "-p", "KLD", "--refresh", "0"])
    output = capsys.readouterr().out
    assert "3/14 (r,f,w = 4,1,1)" in output
    assert "wait_for_prnt=3 fail_prnt=4 lost_wkr=2" in output


def test_live_progress_waits_for_retries(monkeypatch, capsys):
    # Continue polling when the only claimable work is a lost job.
    counts = dict(succeeded=0, failed=0, pending=0, running=0, recently_active_workers=0)
    updates = iter([{**counts, "worker_lost": 1}, {**counts, "worker_lost": 1}, {**counts, "succeeded": 1}])
    monkeypatch.setattr(probe_server.requests, "get",
                        lambda url: SimpleNamespace(status_code=200, json=lambda: next(updates)))
    probe_server.probe_server("http://testserver", 600, 0.001, "KLD", None)
    output = capsys.readouterr().err
    assert "lost_wkr=1" in output and "lost_wkr=0" in output
