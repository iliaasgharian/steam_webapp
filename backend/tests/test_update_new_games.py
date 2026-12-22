"""
Tests for app/scripts/update_new_games.py — new-appid insertion and the
store-miss TTL cache (permanent misses are not re-probed every cycle,
transient failures are).

No network: the SteamClient is replaced with a scripted fake.
"""

import pytest

from app.scripts import update_new_games
from app.scripts.update_new_games import main
from app.services.appdb_catalog import AppdbCatalog, AppdbCatalogError
from app.services.steam_client import AppDetailsOutcome


@pytest.fixture(autouse=True)
def _default_to_getapplist(monkeypatch):
    """Existing tests exercise the keyed GetAppList path with a fake client;
    appdb-source tests opt back in explicitly."""
    monkeypatch.setattr(update_new_games, "STEAM_CATALOG_SOURCE", "getapplist")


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


# ------------------------------------------------- appdb catalog source (Phase B)


def _appdb_catalog(entries, stale=False):
    from datetime import datetime

    return AppdbCatalog(
        entries=list(entries),
        fetched_at=datetime.utcnow(),
        fetched_count=len(entries),
        valid_count=len(entries),
        invalid_count=0,
        duplicate_count=0,
        last_commit_date=None,
        is_stale=stale,
    )


def _use_appdb_source(monkeypatch, catalog):
    monkeypatch.setattr(update_new_games, "STEAM_CATALOG_SOURCE", "appdb")
    monkeypatch.setattr(
        "app.services.appdb_catalog.fetch_catalog", lambda **kwargs: catalog
    )


def test_appdb_delta_discovers_and_inserts_store_verified(monkeypatch, db_session):
    # Upstream suggests names; the STORE decides what gets written.
    _use_appdb_source(
        monkeypatch,
        _appdb_catalog([(620, "Upstream Suggested Name"), (570, "Upstream Dota")]),
    )
    client = FakeListClient(
        app_list=[],  # unused on the appdb path
        details={
            620: (AppDetailsOutcome.FOUND, _game_details("Store Verified Name")),
            570: (AppDetailsOutcome.NOT_AVAILABLE, None),
        },
    )

    stats = main(client=client, db=db_session)

    assert stats["listed"] == 2
    assert stats["new_candidates"] == 2
    assert stats["inserted"] == 1
    assert stats["store_missing"] == 1

    row = db_session.query(update_new_games.Game).filter_by(appid=620).one()
    assert row.name == "Store Verified Name"  # NOT the upstream name
    assert row.fetch_success is True
    # The store-less appid was not inserted, only miss-cached.
    assert db_session.query(update_new_games.Game).filter_by(appid=570).count() == 0
    assert 570 in update_new_games._store_misses


def test_removed_games_remain_active_and_untouched(monkeypatch, db_session):
    from app.models.game import Game
    from datetime import datetime

    existing = Game(
        appid=999,
        name="Delisted Somewhere",
        type="game",
        is_active=True,
        pics_miss_count=3,
        last_seen_at=datetime(2026, 12, 1),
    )
    db_session.add(existing)
    db_session.commit()

    # Upstream snapshot no longer lists 999 — delta sync must ignore it.
    _use_appdb_source(monkeypatch, _appdb_catalog([(620, "Portal 2")]))
    client = FakeListClient(
        app_list=[],
        details={620: (AppDetailsOutcome.FOUND, _game_details("Portal 2"))},
    )

    stats = main(client=client, db=db_session)

    assert stats["inserted"] == 1
    db_session.expire_all()
    row = db_session.query(Game).filter_by(appid=999).one()
    assert row.is_active is True                 # never deactivated
    assert row.name == "Delisted Somewhere"      # never touched
    assert row.pics_miss_count == 3              # PICS lifecycle untouched
    assert row.last_seen_at == datetime(2026, 12, 1)


def test_stale_upstream_is_additive_only(monkeypatch, db_session):
    from app.models.game import Game

    db_session.add(Game(appid=999, name="Existing", type="game", is_active=True))
    db_session.commit()

    _use_appdb_source(monkeypatch, _appdb_catalog([(620, "Portal 2")], stale=True))
    client = FakeListClient(
        app_list=[],
        details={620: (AppDetailsOutcome.FOUND, _game_details("Portal 2"))},
    )

    stats = main(client=client, db=db_session)

    # Stale source still works additively; absence is never removal evidence.
    assert stats["inserted"] == 1
    assert db_session.query(Game).filter_by(appid=999, is_active=True).count() == 1


def test_appdb_source_failure_aborts_cleanly(monkeypatch, db_session):
    def _boom(**kwargs):
        raise AppdbCatalogError("game.json validation failed: truncated")

    monkeypatch.setattr(update_new_games, "STEAM_CATALOG_SOURCE", "appdb")
    monkeypatch.setattr("app.services.appdb_catalog.fetch_catalog", _boom)
    client = FakeListClient(app_list=[], details={})

    try:
        main(client=client, db=db_session)
    except AppdbCatalogError:
        pass
    else:
        raise AssertionError("expected AppdbCatalogError to propagate")

    # Nothing was written, nothing was deactivated.
    assert db_session.query(update_new_games.Game).count() == 0
