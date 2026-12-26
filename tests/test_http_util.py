from unittest.mock import Mock, call

import pytest
import httpx
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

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


def test_retry_connect_only_before_delivery(monkeypatch):
    # A refused connection is safe to retry even for a non-idempotent job claim.
    sleep = Mock()
    monkeypatch.setattr(http_util.time, "sleep", sleep)
    refused = MaxRetryError(None, "/claim", NewConnectionError(None, "connection refused"))
    claim = Mock(side_effect=[requests.ConnectionError(refused), "claimed"])
    assert http_util.retry_connect(claim) == "claimed"
    sleep.assert_called_once_with(1)

    # Never replay a request with an ambiguous outcome.
    for error in (requests.ConnectionError("reset during upload"), requests.ReadTimeout(), httpx.ReadError("EOF")):
        submit = Mock(side_effect=error)
        with pytest.raises(type(error)):
            http_util.retry_connect(submit)
        submit.assert_called_once()


def test_retry_connect_has_a_limit(monkeypatch):
    # Leave the recovery queue in charge once the restart window expires.
    sleep = Mock()
    monkeypatch.setattr(http_util.time, "sleep", sleep)
    upload = Mock(side_effect=httpx.ConnectError("offline"))
    with pytest.raises(httpx.ConnectError):
        http_util.retry_connect(upload)
    assert upload.call_count == 6
    assert sleep.call_args_list == [call(delay) for delay in (1, 2, 4, 8, 15)]
