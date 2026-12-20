"""
Tests for app/scripts/update_new_games.py — new-appid insertion and the
store-miss TTL cache (permanent misses are not re-probed every cycle,
transient failures are).

No network: the SteamClient is replaced with a scripted fake.
"""

import pytest

from app.scripts import update_new_games
from app.scripts.update_new_games import main
from app.services.steam_client import AppDetailsOutcome


class FakeListClient:
    """Fake with get_app_list() + fetch_app_details()."""

    def __init__(self, app_list, details):
        self.app_list = app_list
        self.details = details  # appid -> (outcome, data)
        self.probe_calls = []

    def get_app_list(self):
        return self.app_list

    def fetch_app_details(self, appid, cc="us"):
        self.probe_calls.append(appid)
        return self.details.get(
            appid, (AppDetailsOutcome.TRANSIENT_ERROR, None)
        )

    def close(self):
        pass


def _reset_miss_cache():
    update_new_games._store_misses.clear()


@pytest.fixture(autouse=True)
def _clean_miss_cache():
    """The miss cache is module-level state — never leak it between tests."""
    _reset_miss_cache()
    yield
    _reset_miss_cache()


def _app(appid, name=None):
    return {"appid": appid, "name": name or f"App {appid}"}


def _game_details(name="New Game"):
    return {"name": name, "is_free": False, "price_overview": {"final": 999}}


def test_new_appid_is_inserted(db_session):
    client = FakeListClient(
        app_list=[_app(620)],
        details={620: (AppDetailsOutcome.FOUND, _game_details())},
    )

    stats = main(client=client, db=db_session)

    assert stats["inserted"] == 1
    row = db_session.query(update_new_games.Game).one()
    assert row.appid == 620
    assert row.name == "New Game"


def test_known_appid_is_not_probed(db_session):
    client = FakeListClient(
        app_list=[_app(620), _app(570)],
        details={570: (AppDetailsOutcome.FOUND, _game_details())},
    )
    # 620 already known
    from app.models.game import Game

    db_session.add(Game(appid=620, name="Existing"))
    db_session.commit()

    stats = main(client=client, db=db_session)

    assert client.probe_calls == [570]
    assert stats["new_candidates"] == 1


def test_store_missing_appid_is_cached_and_not_reprobed(db_session):
    client = FakeListClient(
        app_list=[_app(111)],
        details={111: (AppDetailsOutcome.NOT_AVAILABLE, None)},
    )

    first = main(client=client, db=db_session)
    assert first["store_missing"] == 1
    assert client.probe_calls == [111]

    # Second cycle: the miss is cached -> no probe, no insert.
    second = main(client=client, db=db_session)
    assert second["new_candidates"] == 0
    assert client.probe_calls == [111]  # unchanged

    assert db_session.query(update_new_games.Game).count() == 0


def test_transient_failure_is_retried_next_cycle(db_session):
    client = FakeListClient(
        app_list=[_app(222)],
        details={222: (AppDetailsOutcome.TRANSIENT_ERROR, None)},
    )

    first = main(client=client, db=db_session)
    assert first["transient"] == 1

    # Next cycle probes again (nothing was cached) and now succeeds.
    client.details[222] = (AppDetailsOutcome.FOUND, _game_details("Recovered"))
    second = main(client=client, db=db_session)

    assert client.probe_calls == [222, 222]
    assert second["inserted"] == 1


def test_recovered_appid_clears_cached_miss(db_session):
    # Force a cached miss, then make the appid available.
    update_new_games._remember_miss(333)
    client = FakeListClient(
        app_list=[_app(333)],
        details={333: (AppDetailsOutcome.FOUND, _game_details())},
    )

    # Still cached -> not probed on this cycle.
    stats = main(client=client, db=db_session)
    assert stats["new_candidates"] == 0
    assert client.probe_calls == []

    # Expire the TTL -> probed again, succeeds, cache entry forgotten.
    from datetime import datetime, timedelta

    update_new_games._store_misses[333] = datetime.utcnow() - timedelta(
        hours=update_new_games.STEAM_STORE_MISS_TTL_HOURS + 1
    )
    stats = main(client=client, db=db_session)

    assert stats["new_candidates"] == 1
    assert client.probe_calls == [333]
    assert stats["inserted"] == 1
    assert 333 not in update_new_games._store_misses


def test_miss_cache_resets_between_tests(db_session):
    # Guard: the module-level dict must not leak across tests.
    _reset_miss_cache()
    assert update_new_games._store_misses == {}
