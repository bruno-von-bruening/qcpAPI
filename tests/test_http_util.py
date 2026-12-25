from unittest.mock import Mock, call

import pytest
import requests

from util import http_util


@pytest.mark.parametrize("timeouts", [0, 1, 9])
def test_upload_stops_probing_on_success(monkeypatch, timeouts):
    # Uploads allow ten attempts. A successful response ends the retry loop.
    get = Mock(side_effect=[requests.Timeout()] * timeouts + [Mock(ok=True)])
    monkeypatch.setattr(http_util.requests, "get", get)
    sleep = Mock()
    monkeypatch.setattr(http_util.time, "sleep", sleep)

    assert http_util.check_address("localhost:9000", repeats=10) == "http://localhost:9000"
    assert get.call_args_list == [call("http://localhost:9000", timeout=6)] * (timeouts + 1)
    assert sleep.call_count == timeouts


def test_upload_exhausts_retries(monkeypatch):
    # A persistent timeout still fails without waiting after the final attempt.
    get = Mock(side_effect=requests.Timeout())
    monkeypatch.setattr(http_util.requests, "get", get)
    sleep = Mock()
    monkeypatch.setattr(http_util.time, "sleep", sleep)
    with pytest.raises(TimeoutError, match="after 10 repeats"):
        http_util.check_address("localhost:9000", repeats=10)
    assert get.call_count == 10
    assert sleep.call_count == 9
