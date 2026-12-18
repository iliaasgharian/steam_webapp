"""
Tests for the Anonymous Steam PICS client (app/services/pics_client.py).

All tests use an injected FakeSteamClient — no real Steam connection, no network.
"""

import logging
from types import SimpleNamespace

import pytest

from app.services import pics_client as pics_client_module
from app.services.pics_client import (
    LOGIN_STAGE_ANONYMOUS_AUTH,
    LOGIN_STAGE_CM_CONNECTION,
    LOGIN_STAGE_SECURE_CHANNEL,
    PicsAuthError,
    PicsClient,
    PicsRequestError,
)
from steam.enums import EResult


class FakeSteamClient:
    def __init__(
        self,
        login_result=None,
        login_error=None,
        login_results=None,
        product_info=None,
        fail_product_info: bool = False,
    ) -> None:
        self._login_result = login_result
        self._login_error = login_error
        self._login_results = list(login_results) if login_results is not None else None
        self._product_info = product_info or {"apps": {}}
        self.fail_product_info = fail_product_info
        self.login_calls = 0
        self.logout_called = False
        self.product_calls: list[list[int]] = []
        # Connection state used by PicsClient diagnostics.
        self.connected = True
        self.channel_secured = True
        self.logged_on = False
        self._connecting = False
        self.current_server_addr = ("127.0.0.1", 27017)
        self.cm_servers = ["cm-a", "cm-b"]

    def anonymous_login(self):
        self.login_calls += 1
        if self._login_results is not None:
            item = self._login_results.pop(0) if self._login_results else self._login_result
            if isinstance(item, BaseException):
                raise item
            return item
        if self._login_error is not None:
            raise self._login_error
        return self._login_result

    def get_product_info(self, apps=None):
        batch = list(apps or [])
        self.product_calls.append(batch)
        if self.fail_product_info:
            raise RuntimeError("steam down")
        return self._product_info

    def get_changes_since(self, change_number, app_changes=True, package_changes=False):
        return SimpleNamespace(
            app_changes=[],
            current_change_number=change_number,
            force_full_app_update=False,
        )

    def logout(self):
        self.logout_called = True


def _pics(product_by_appid: dict) -> dict:
    return {
        "apps": {
            str(appid): {"common": {"name": entry.get("name"), "type": entry.get("type", "unknown")}}
            for appid, entry in product_by_appid.items()
        }
    }


def _make_client(fake: FakeSteamClient, **kwargs) -> PicsClient:
    login_result = kwargs.pop("login_result", EResult.OK)
    if login_result is not None:
        fake._login_result = login_result
    defaults = dict(
        client=fake,
        batch_size=2,
        batch_pause_seconds=0,
        login_attempts=2,
        retry_base_seconds=0.01,
        retry_max_seconds=0.01,
        request_attempts=2,
    )
    defaults.update(kwargs)
    return PicsClient(**defaults)


def test_connect_success_sends_anonymous_login():
    fake = FakeSteamClient(login_result=EResult.OK)
    client = _make_client(fake)

    client.connect()

    assert fake.login_calls == 1
    assert client.successful_requests == 1
    assert client.failed_requests == 0


def test_connect_failure_raises_after_max_attempts():
    fake = FakeSteamClient(login_error=RuntimeError("auth server down"))
    client = _make_client(fake)

    with pytest.raises(PicsAuthError):
        client.connect()

    assert fake.login_calls == 2  # login_attempts=2 default in test helper
    assert client.failed_requests == 2


@pytest.mark.parametrize(
    ("pre_state", "post_state", "result", "expected_stage"),
    [
        (
            {"connected": False, "channel_secured": False},
            {"connected": False, "channel_secured": False},
            EResult.Fail,
            LOGIN_STAGE_CM_CONNECTION,
        ),
        (
            {"connected": True, "channel_secured": False},
            {"connected": True, "channel_secured": False},
            EResult.Fail,
            LOGIN_STAGE_SECURE_CHANNEL,
        ),
        (
            {"connected": True, "channel_secured": True},
            {"connected": False, "channel_secured": False},
            EResult.Fail,
            LOGIN_STAGE_ANONYMOUS_AUTH,
        ),
        (
            {"connected": True, "channel_secured": True},
            {"connected": False, "channel_secured": False},
            EResult.TryAnotherCM,
            LOGIN_STAGE_SECURE_CHANNEL,
        ),
        (
            {"connected": True, "channel_secured": True},
            {"connected": False, "channel_secured": False},
            EResult.ServiceUnavailable,
            LOGIN_STAGE_ANONYMOUS_AUTH,
        ),
    ],
)
def test_login_failure_classification_by_result(pre_state, post_state, result, expected_stage):
    assert (
        pics_client_module._classify_login_failure(pre_state, post_state, result, None)
        == expected_stage
    )


def test_login_failure_classification_by_exception_stage():
    pre_state = {"connected": True, "channel_secured": False}
    post_state = dict(pre_state)

    def connect():
        raise RuntimeError("connect failed")

    def wait_event():
        raise RuntimeError("channel timeout")

    def wait_msg():
        raise RuntimeError("logon timeout")

    for func, expected_stage in (
        (connect, LOGIN_STAGE_CM_CONNECTION),
        (wait_event, LOGIN_STAGE_SECURE_CHANNEL),
        (wait_msg, LOGIN_STAGE_ANONYMOUS_AUTH),
    ):
        with pytest.raises(RuntimeError) as excinfo:
            func()
        assert (
            pics_client_module._classify_login_failure(pre_state, post_state, None, excinfo.value)
            == expected_stage
        )


def test_connect_retries_non_ok_login_result_and_logs_diagnostics(caplog):
    fake = FakeSteamClient(
        login_results=[
            EResult.ServiceUnavailable,
            EResult.ServiceUnavailable,
            EResult.OK,
        ]
    )
    client = _make_client(fake, login_attempts=3)

    with caplog.at_level(logging.WARNING, logger="app.services.pics_client"):
        client.connect()

    assert fake.login_calls == 3
    assert client.successful_requests == 1
    assert client.failed_requests == 2
    assert caplog.text.count("ServiceUnavailable (20)") == 2
    assert "stage=anonymous_auth" in caplog.text
    assert "connection_after=" in caplog.text
    assert "connected=" in caplog.text


def test_connect_raises_with_result_code_stage_and_attempt_count(caplog):
    fake = FakeSteamClient(
        login_results=[EResult.ServiceUnavailable, EResult.ServiceUnavailable]
    )
    client = _make_client(fake, login_attempts=2)

    with caplog.at_level(logging.WARNING, logger="app.services.pics_client"):
        with pytest.raises(PicsAuthError) as excinfo:
            client.connect()

    message = str(excinfo.value)
    assert "after 2 attempt(s)" in message
    assert "stage=anonymous_auth" in message
    assert "ServiceUnavailable (20)" in message
    assert "attempts=2/2" in message
    assert "connected=" in message
    assert client.last_login_error is not None
    assert "ServiceUnavailable (20)" in client.last_login_error
    assert fake.login_calls == 2


def test_connect_logs_exception_class_and_traceback(caplog):
    fake = FakeSteamClient(login_error=RuntimeError("socket closed"))
    client = _make_client(fake, login_attempts=1)

    with caplog.at_level(logging.ERROR, logger="app.services.pics_client"):
        with pytest.raises(PicsAuthError):
            client.connect()

    assert "RuntimeError" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert "stage=" in caplog.text
    assert "connection_after=" in caplog.text


def test_login_diagnostics_do_not_log_credentials(caplog):
    fake = FakeSteamClient(login_results=[EResult.ServiceUnavailable])
    client = _make_client(fake, login_attempts=1)

    with caplog.at_level(logging.DEBUG, logger="app.services.pics_client"):
        with pytest.raises(PicsAuthError):
            client.connect()

    text = caplog.text.lower()
    assert "password" not in text
    assert "login_key" not in text
    assert "token" not in text


def test_get_product_info_normalizes_batches():
    fake = FakeSteamClient(product_info=_pics({
        730: {"name": "Counter-Strike 2", "type": "game"},
        570: {"name": "Dota 2", "type": "tool"},
        620: {"name": "Fallout 4", "type": "game"},
    }))
    client = _make_client(fake)

    client.connect()
    products = client.get_product_info([730, 570, 620])

    # batch_size=2 -> three appids => two batches
    assert fake.product_calls == [[730, 570], [620]]
    assert products[730] == {"name": "Counter-Strike 2", "type": "game"}
    assert products[570] == {"name": "Dota 2", "type": "tool"}
    assert products[620] == {"name": "Fallout 4", "type": "game"}


def test_get_product_info_skips_entries_without_name():
    fake = FakeSteamClient(product_info=_pics({730: {"name": None, "type": "game"}}))
    client = _make_client(fake)

    client.connect()
    products = client.get_product_info([730])

    assert products == {}


def test_get_product_info_retries_then_raises_on_persistent_failure():
    fake = FakeSteamClient(fail_product_info=True)
    client = _make_client(fake)

    with pytest.raises(PicsRequestError):
        client.get_product_info([730, 570])

    assert client.failed_requests == 2  # request_attempts=2
    assert len(fake.product_calls) == 2  # both batches retried
    assert len(fake.product_calls[0]) == 2  # batching keeps working while retrying


def test_get_changes_since_returns_changes():
    fake = FakeSteamClient()
    client = _make_client(fake)

    client.connect()
    changes = client.get_changes_since(12345)

    assert changes.current_change_number == 12345
    assert changes.force_full_app_update is False
    assert client.successful_requests >= 2


def test_close_logs_out_injected_client():
    fake = FakeSteamClient(login_result=EResult.OK)
    client = _make_client(fake)

    client.connect()
    client.close()

    assert fake.logout_called is True
