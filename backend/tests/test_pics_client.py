"""
Tests for the Anonymous Steam PICS client (app/services/pics_client.py).

All tests use an injected FakeSteamClient — no real Steam connection, no network.
"""

from types import SimpleNamespace

import pytest

from app.services.pics_client import PicsAuthError, PicsClient, PicsRequestError
from steam.enums import EResult


class FakeSteamClient:
    def __init__(
        self,
        login_result=None,
        login_error=None,
        product_info=None,
        fail_product_info: bool = False,
    ) -> None:
        self._login_result = login_result
        self._login_error = login_error
        self._product_info = product_info or {"apps": {}}
        self.fail_product_info = fail_product_info
        self.login_calls = 0
        self.logout_called = False
        self.product_calls: list[list[int]] = []

    def anonymous_login(self):
        self.login_calls += 1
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
