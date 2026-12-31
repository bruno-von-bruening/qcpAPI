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
    monkeypatch.setattr(probe_server.requests, "get", lambda url, **kw: SimpleNamespace(status_code=200, json=lambda: counts))
    main([command, "-a", "http://localhost:8000", "-p", "KLD", "--refresh", "0"])
    output = capsys.readouterr().out
    assert "worker claims per table active in the last 10 min" in output
    assert output.splitlines()[-1].split() == [
        "KLD", "[21.43%]", "3/14", "r,f,w=4,1,1", "wait_prnt,fail_prnt,lost_wrkr=3,4,2",
    ]


def test_live_progress_waits_for_retries(monkeypatch, capsys):
    # Continue polling when the only claimable work is a lost job.
    counts = dict(succeeded=0, failed=0, pending=0, running=0, recently_active_workers=0)
    updates = iter([{**counts, "worker_lost": 1}, {**counts, "worker_lost": 1}, {**counts, "succeeded": 1}])
    monkeypatch.setattr(probe_server.requests, "get",
                        lambda url, **kw: SimpleNamespace(status_code=200, json=lambda: next(updates)))
    probe_server.probe_server("http://testserver", 600, 0.001, "KLD", None)
    output = capsys.readouterr().err
    assert "lost_wrkr=0,0,1" in output and "lost_wrkr=0,0,0" in output


@pytest.mark.parametrize("refresh", ["0", "1"])
def test_multiple_tables_keep_order_and_share_refresh(monkeypatch, capsys, refresh):
    # The first table is empty, the second has one job on the initial poll.
    calls = []
    counts = dict(succeeded=0, failed=0, pending=0, running=0, recently_active_workers=2)

    def get(url, **kwargs):
        calls.append(url)
        row = dict(counts, pending=int(len(calls) == 2), succeeded=int(len(calls) == 4))
        return SimpleNamespace(status_code=200, json=lambda: row)

    monkeypatch.setattr("util.server_communication.check_server", lambda address: None)
    monkeypatch.setattr(probe_server.requests, "get", get)
    monkeypatch.setattr(probe_server.time, "sleep", lambda delay: None)
    main(["progress_info", "-a", "localhost:8000", "-p", "espdmp", "KLD", "DMP_ESP_SRF", "-r", refresh])
    stdout, stderr = capsys.readouterr()
    output = stdout if refresh == "0" else stderr
    rounds = 1 if refresh == "0" else 2
    assert calls == [f"http://localhost:8000/info/{name}?delay=600.0" for name in ("DMP_ESP_SRF", "KLD")] * rounds
    assert output.count("Progress =") == 1
    rows = output.splitlines()[-2:]
    assert rows[0].startswith("DMP_ESP_SRF") and "0/0" in rows[0]
    assert rows[1].startswith("KLD") and ("0/1" if refresh == "0" else "1/1") in rows[1]
    assert rows[0].index("r,f,w=") == rows[1].index("r,f,w=")
