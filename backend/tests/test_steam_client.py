"""
Tests for app/services/steam_client.py — retry/backoff behavior, error
classification, app-list pagination and outcome typing.

No network: the requests session is replaced with a scripted fake.
"""

from unittest.mock import patch

import requests

from app.services.steam_client import (
    AppDetailsOutcome,
    SteamClient,
    _parse_retry_after,
)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None, malformed=False):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self._malformed = malformed

    def json(self):
        if self._malformed:
            raise ValueError("malformed body")
        return self._payload


class FakeSession:
    """Returns scripted responses in order; the last one repeats."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


def _client(responses) -> tuple[SteamClient, FakeSession]:
    session = FakeSession(responses)
    return SteamClient(session=session), session


def _details_payload(appid, *, success=True, data=None, include_success=True):
    entry = {}
    if include_success:
        entry["success"] = success
    if success:
        entry["data"] = data or {"name": "Test Game", "is_free": False}
    return {str(appid): entry}


# --------------------------------------------------------------- _request_json

def test_retries_429_with_retry_after_header():
    client, session = _client([
        FakeResponse(429, headers={"Retry-After": "7"}),
        FakeResponse(200, payload={"ok": True}),
    ])

    with patch("app.services.steam_client.time.sleep") as sleep_mock:
        payload = client._request_json("https://example.invalid/x")

    assert payload == {"ok": True}
    assert len(session.calls) == 2
    # Server-provided Retry-After is honored exactly.
    assert sleep_mock.call_args.args[0] == 7.0


def test_retry_after_is_capped():
    client, _ = _client([
        FakeResponse(429, headers={"Retry-After": "99999"}),
        FakeResponse(200, payload={"ok": True}),
    ])

    with patch("app.services.steam_client.time.sleep") as sleep_mock:
        client._request_json("https://example.invalid/x")

    assert sleep_mock.call_args.args[0] == 120.0  # STEAM_HTTP_RETRY_AFTER_CAP_SECONDS


def test_retries_server_errors_until_success():
    client, session = _client([
        FakeResponse(503),
        FakeResponse(500),
        FakeResponse(200, payload={"ok": True}),
    ])

    with patch("app.services.steam_client.time.sleep") as sleep_mock:
        payload = client._request_json("https://example.invalid/x")

    assert payload == {"ok": True}
    assert len(session.calls) == 3
    # First retry uses the base backoff with ±20% jitter.
    first_sleep = sleep_mock.call_args_list[0].args[0]
    assert 0.8 <= first_sleep <= 1.2


def test_gives_up_after_max_attempts():
    client, session = _client([FakeResponse(500)])

    with patch("app.services.steam_client.time.sleep") as sleep_mock:
        payload = client._request_json("https://example.invalid/x")

    assert payload is None
    assert len(session.calls) == 4  # STEAM_HTTP_MAX_ATTEMPTS
    assert sleep_mock.call_count == 3  # no sleep after the final attempt


def test_does_not_retry_client_errors():
    client, session = _client([FakeResponse(404)])

    with patch("app.services.steam_client.time.sleep") as sleep_mock:
        payload = client._request_json("https://example.invalid/x")

    assert payload is None
    assert len(session.calls) == 1
    sleep_mock.assert_not_called()


def test_retries_transport_errors():
    class BrokenSession:
        def __init__(self):
            self.calls = 0

        def get(self, url, params=None, timeout=None):
            self.calls += 1
            raise requests.Timeout("timed out")

    session = BrokenSession()
    client = SteamClient(session=session)

    with patch("app.services.steam_client.time.sleep"):
        payload = client._request_json("https://example.invalid/x")

    assert payload is None
    assert session.calls == 4


def test_retries_malformed_json():
    client, session = _client([
        FakeResponse(200, malformed=True),
        FakeResponse(200, payload={"ok": True}),
    ])

    with patch("app.services.steam_client.time.sleep"):
        payload = client._request_json("https://example.invalid/x")

    assert payload == {"ok": True}
    assert len(session.calls) == 2


def test_parse_retry_after():
    assert _parse_retry_after("7") == 7.0
    assert _parse_retry_after("0") == 0.0
    assert _parse_retry_after("-3") == 0.0
    assert _parse_retry_after(None) is None
    assert _parse_retry_after("") is None
    assert _parse_retry_after("Wed, 21 Oct 2026 07:28:00 GMT") is None  # date form -> backoff


# ---------------------------------------------------------------- appdetails

def test_fetch_app_details_found_with_country():
    client, session = _client([FakeResponse(200, payload=_details_payload(620))])

    with patch("app.services.steam_client.time.sleep"):
        outcome, data = client.fetch_app_details(620, cc="de")

    assert outcome is AppDetailsOutcome.FOUND
    assert data["name"] == "Test Game"
    assert session.calls[0]["params"]["cc"] == "de"
    assert session.calls[0]["params"]["appids"] == 620


def test_fetch_app_details_not_available():
    payload = _details_payload(999999, success=False)
    client, _ = _client([FakeResponse(200, payload=payload)])

    with patch("app.services.steam_client.time.sleep"):
        outcome, data = client.fetch_app_details(999999)

    assert outcome is AppDetailsOutcome.NOT_AVAILABLE
    assert data is None


def test_fetch_app_details_unexpected_shape_is_transient():
    # A payload without a `success` key must NOT be treated as "no such app".
    client, _ = _client([FakeResponse(200, payload={"error": "throttled"})])

    with patch("app.services.steam_client.time.sleep"):
        outcome, data = client.fetch_app_details(620)

    assert outcome is AppDetailsOutcome.TRANSIENT_ERROR
    assert data is None


def test_fetch_app_details_http_failure_is_transient():
    client, session = _client([FakeResponse(500)])

    with patch("app.services.steam_client.time.sleep"):
        outcome, data = client.fetch_app_details(620)

    assert outcome is AppDetailsOutcome.TRANSIENT_ERROR
    assert data is None
    assert len(session.calls) == 4  # retried before giving up


def test_get_app_details_wrapper_returns_found_only():
    responses = [
        FakeResponse(200, payload=_details_payload(620)),
        FakeResponse(200, payload=_details_payload(570, success=False)),
        FakeResponse(500),
    ]
    client, _ = _client(responses)

    with patch("app.services.steam_client.time.sleep"):
        found = client.get_app_details([620, 570, 400])

    assert set(found) == {620}


# ------------------------------------------------------------------ app list

def test_get_app_list_paginates():
    page1 = {"response": {"apps": [{"appid": 1, "name": "A"}, {"appid": 2, "name": "B"}]}}
    page2 = {"response": {"apps": [{"appid": 3, "name": "C"}]}}
    client, session = _client([FakeResponse(200, payload=page1), FakeResponse(200, payload=page2)])

    with patch("app.services.steam_client.time.sleep"):
        apps = client.get_app_list(max_count=2)

    assert [a["appid"] for a in apps] == [1, 2, 3]
    assert len(session.calls) == 2
    assert "last_appid" not in session.calls[0]["params"]
    assert session.calls[1]["params"]["last_appid"] == 2


def test_get_app_list_stops_on_short_page():
    page1 = {"response": {"apps": [{"appid": 1, "name": "A"}, {"appid": 2, "name": "B"}]}}
    page2 = {"response": {"apps": [{"appid": 3, "name": "C"}]}}  # short page, no have_more
    client, session = _client([FakeResponse(200, payload=page1), FakeResponse(200, payload=page2)])

    with patch("app.services.steam_client.time.sleep"):
        apps = client.get_app_list(max_count=2)

    assert len(apps) == 3
    assert len(session.calls) == 2  # no third request after the short page


def test_get_app_list_raises_on_first_page_failure():
    client, _ = _client([FakeResponse(500)])

    with patch("app.services.steam_client.time.sleep"):
        try:
            client.get_app_list()
        except RuntimeError as exc:
            assert "Failed to fetch the Steam app list" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")


def test_get_app_list_raises_on_truncated_pagination():
    page1 = {"response": {"apps": [{"appid": 1, "name": "A"}, {"appid": 2, "name": "B"}]}}
    client, _ = _client([FakeResponse(200, payload=page1), FakeResponse(500)])

    with patch("app.services.steam_client.time.sleep"):
        try:
            client.get_app_list(max_count=2)
        except RuntimeError as exc:
            assert "truncated" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")


# ------------------------------------------------------------ player counts

def test_current_player_count_ok():
    payload = {"response": {"result": 1, "player_count": 812345}}
    client, _ = _client([FakeResponse(200, payload=payload)])

    with patch("app.services.steam_client.time.sleep"):
        assert client.get_current_player_count(730) == 812345


def test_current_player_count_not_ok_is_none():
    payload = {"response": {"result": 2}}
    client, _ = _client([FakeResponse(200, payload=payload)])

    with patch("app.services.steam_client.time.sleep"):
        assert client.get_current_player_count(730) is None


def test_current_player_count_http_failure_is_none():
    client, session = _client([FakeResponse(500)])

    with patch("app.services.steam_client.time.sleep"):
        assert client.get_current_player_count(730) is None

    assert len(session.calls) == 4  # retried, then gave up without raising
