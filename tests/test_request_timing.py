from collections import Counter
from math import sqrt

import pytest
from fastapi.testclient import TestClient

from server_external.launch_server import app_setup
from server_internal import timing
from util.config import qcAPI_storage_info


def test_time_buckets(monkeypatch):
    # Unequal request counts must weight each measurement equally across buckets.
    tracker = timing.RequestTimings()
    now = 0
    monkeypatch.setattr(timing, "monotonic", lambda: now)
    for elapsed in (3, 4):
        tracker.record("GET /info/KLD", Counter(total=elapsed / 1000), False)
    now = 60
    tracker.record("GET /info/KLD", Counter(total=0.012), True)
    row = tracker.snapshot()["routes"]["GET /info/KLD"]
    assert row["count"] == 3 and row["errors"] == 1
    assert row["ms"]["total"] == pytest.approx(dict(mean=19/3, rms=sqrt(169/3), maximum=12))

    # Evict only the expired minute, then the remaining bucket.
    now = 3600
    assert tracker.snapshot()["routes"]["GET /info/KLD"]["count"] == 1
    now += 60
    assert tracker.snapshot()["routes"] == {}


def test_http_timing(tmp_path):
    app = app_setup(tmp_path / "timing.db", qcAPI_storage_info(storage_root_directory=str(tmp_path)))
    with TestClient(app) as api:
        # Distinguish models on the same route, excluding identifiers from the statistics.
        for table in ("KLD", "KLD", "Wave_Function"):
            response = api.get("/info/" + table)
            assert response.is_success and response.json()["failed_parent"] == response.json()["waiting_for_parent"] == 0
        api.put("/fill/KLD/private-worker-id", json={})
        snapshot = api.get("/timings").json()["routes"]
        assert snapshot["GET /info/KLD"]["count"] == 2
        assert snapshot["GET /info/Wave_Function"]["count"] == 1
        assert snapshot["PUT /fill/KLD"]["errors"] == 1
        assert snapshot["PUT /fill/KLD"]["received_bytes"] > 0
        assert snapshot["GET /info/KLD"]["statements"] >= 4
        assert snapshot["GET /info/KLD"]["ms"]["sql"]["mean"] > 0
        assert snapshot == api.get("/timings").json()["routes"]
