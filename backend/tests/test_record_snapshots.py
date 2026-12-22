"""
Tests for app/scripts/record_snapshots.py — rotation, dedup, free/missing
price handling, error classification and multi-country snapshots.

No network: the SteamClient is replaced with a scripted fake.
"""

from datetime import datetime, timedelta

import pytest

from app.models.game import Game
from app.models.player_snapshot import PlayerSnapshot
from app.models.price_snapshot import PriceSnapshot
from app.scripts import record_snapshots
from app.services.steam_client import AppDetailsOutcome


class FakeStoreClient:
    """Scripted SteamClient double.

    details: {(appid, cc) | appid: (outcome, data)}; appid key is a
    country-agnostic fallback. Unknown probes return `default`.
    """

    def __init__(self, details=None, players=None, default=None):
        self.details = details or {}
        self.players = players or {}
        self.default = default or (AppDetailsOutcome.TRANSIENT_ERROR, None)
        self.detail_calls = []
        self.player_calls = []

    def fetch_app_details(self, appid, cc="us"):
        self.detail_calls.append((appid, cc))
        if (appid, cc) in self.details:
            return self.details[(appid, cc)]
        if appid in self.details:
            return self.details[appid]
        return self.default

    def get_current_player_count(self, appid):
        self.player_calls.append(appid)
        return self.players.get(appid)

    def close(self):
        pass


def _paid(final=1999, initial=1999, discount=0, currency="USD"):
    return (
        AppDetailsOutcome.FOUND,
        {
            "name": "Paid Game",
            "is_free": False,
            "price_overview": {
                "initial": initial,
                "final": final,
                "discount_percent": discount,
                "currency": currency,
            },
        },
    )


def _free():
    return AppDetailsOutcome.FOUND, {"name": "Free Game", "is_free": True}


def _unpriced():
    # Paid game without a price_overview (region oddity / not yet on sale).
    return AppDetailsOutcome.FOUND, {"name": "Soon Game", "is_free": False}


def _create_game(db_session, **overrides):
    defaults = dict(appid=620, name="Portal 2", type="game", is_active=True)
    defaults.update(overrides)
    game = Game(**defaults)
    db_session.add(game)
    db_session.commit()
    db_session.refresh(game)
    return game


def _snapshots(db_session, game_id=None, country=None):
    query = db_session.query(PriceSnapshot)
    if game_id is not None:
        query = query.filter(PriceSnapshot.game_id == game_id)
    if country is not None:
        query = query.filter(PriceSnapshot.country == country)
    return query.order_by(PriceSnapshot.recorded_at.asc()).all()


def _run(db_session, client, max_games=None):
    return record_snapshots.main(client=client, db=db_session, max_games=max_games)


# --------------------------------------------------------------- price snapshots


def test_paid_game_records_snapshot_and_updates_display(db_session):
    game = _create_game(db_session)
    client = FakeStoreClient(details={(620, "us"): _paid(final=1999)}, players={620: 100})

    stats = _run(db_session, client)

    snaps = _snapshots(db_session, game.id)
    assert len(snaps) == 1
    assert snaps[0].price_final == 1999
    assert snaps[0].country == "us"
    assert snaps[0].currency == "USD"
    assert game.price_final == 1999
    assert stats["games"] == 1
    assert stats["players"] == 1
    assert stats["prices"] == 1


def test_price_unchanged_does_not_duplicate_snapshot(db_session):
    _create_game(db_session)
    client = FakeStoreClient(details={(620, "us"): _paid(final=1999)})

    first = _run(db_session, client)
    second = _run(db_session, client)

    assert first["prices"] == 1
    assert second["prices"] == 0  # deduped
    assert len(_snapshots(db_session)) == 1


def test_price_change_records_second_snapshot(db_session):
    game = _create_game(db_session)
    client = FakeStoreClient(details={(620, "us"): _paid(final=1999)})
    _run(db_session, client)

    client.details[(620, "us")] = _paid(final=1499, discount=25)
    stats = _run(db_session, client)

    snaps = _snapshots(db_session, game.id)
    assert stats["prices"] == 1
    assert [s.price_final for s in snaps] == [1999, 1499]
    assert game.price_final == 1499
    assert game.discount_percent == 25


def test_free_game_gets_zero_baseline_once(db_session):
    game = _create_game(db_session)
    client = FakeStoreClient(details={(620, "us"): _free()})

    first = _run(db_session, client)
    second = _run(db_session, client)

    assert first["prices"] == 1
    assert second["prices"] == 0
    snaps = _snapshots(db_session, game.id)
    assert len(snaps) == 1
    assert (snaps[0].price_initial, snaps[0].price_final) == (0, 0)


def test_paid_game_without_price_overview_is_skipped(db_session):
    game = _create_game(db_session)
    game.price_final = 1999  # pre-existing display price must survive
    db_session.commit()
    client = FakeStoreClient(details={(620, "us"): _unpriced()})

    stats = _run(db_session, client)

    assert stats["price_skipped"] == 1
    assert stats["prices"] == 0
    assert _snapshots(db_session, game.id) == []
    assert game.price_final == 1999  # untouched


def test_not_available_and_transient_do_not_abort_pass(db_session):
    _create_game(db_session, appid=620, name="Missing")
    _create_game(db_session, appid=570, name="Flaky")
    client = FakeStoreClient(
        details={
            (620, "us"): (AppDetailsOutcome.NOT_AVAILABLE, None),
            (570, "us"): (AppDetailsOutcome.TRANSIENT_ERROR, None),
        }
    )

    stats = _run(db_session, client)

    assert stats["games"] == 2
    assert stats["not_available"] == 1
    assert stats["transient"] == 1
    assert stats["exceptions"] == 0
    assert _snapshots(db_session) == []


# ----------------------------------------------------------------- player counts


def test_player_count_recorded_only_when_available(db_session):
    _create_game(db_session, appid=620)
    _create_game(db_session, appid=570)
    client = FakeStoreClient(
        details=[],
        players={620: 4242},  # 570 missing -> None
    )
    client.default = (AppDetailsOutcome.TRANSIENT_ERROR, None)

    _run(db_session, client)

    rows = db_session.query(PlayerSnapshot).all()
    assert len(rows) == 1
    assert rows[0].player_count == 4242


# ------------------------------------------------------------------------ filters


def test_inactive_and_non_game_rows_are_excluded(db_session):
    _create_game(db_session, appid=620, type="game")
    _create_game(db_session, appid=570, type="dlc")
    _create_game(db_session, appid=440, type="game", is_active=False)
    client = FakeStoreClient(details={})

    stats = _run(db_session, client)

    assert stats["games"] == 1  # only the active game
    assert client.detail_calls == [(620, "us")]


def test_null_type_rows_are_included(db_session):
    _create_game(db_session, appid=620, type=None)
    client = FakeStoreClient(details={})

    stats = _run(db_session, client)

    assert stats["games"] == 1


def test_cap_limits_pass_size(db_session):
    _create_game(db_session, appid=620)
    _create_game(db_session, appid=570)
    client = FakeStoreClient(details={})

    stats = _run(db_session, client, max_games=1)

    assert stats["games"] == 1
    assert len(client.detail_calls) == 1


def test_rotation_prefers_least_recently_snapshotted(db_session):
    old = _create_game(db_session, appid=620, name="Old")
    fresh = _create_game(db_session, appid=570, name="Fresh")
    # fresh has a recent player snapshot, old has none -> old goes first
    db_session.add(
        PlayerSnapshot(
            game_id=fresh.id,
            player_count=1,
            recorded_at=datetime.utcnow(),
        )
    )
    db_session.commit()
    client = FakeStoreClient(details={})

    stats = _run(db_session, client, max_games=1)

    assert stats["games"] == 1
    assert client.player_calls == [old.appid]


# ----------------------------------------------------------------- multi-country


def test_extra_country_gets_own_snapshot_but_not_display_price(db_session, monkeypatch):
    monkeypatch.setattr(record_snapshots, "STEAM_STORE_CC_EXTRA", ["de"])
    game = _create_game(db_session)
    client = FakeStoreClient(
        details={
            (620, "us"): _paid(final=1999, currency="USD"),
            (620, "de"): _paid(final=1999, currency="EUR"),
        }
    )

    stats = _run(db_session, client)

    assert stats["prices"] == 2
    us = _snapshots(db_session, game.id, country="us")
    de = _snapshots(db_session, game.id, country="de")
    assert len(us) == 1 and us[0].currency == "USD"
    assert len(de) == 1 and de[0].currency == "EUR"
    # Display price comes from the primary region only.
    assert game.currency == "USD"
    # Both regions probed for this appid.
    assert (620, "de") in client.detail_calls


def test_extra_country_dedup_is_per_country(db_session, monkeypatch):
    monkeypatch.setattr(record_snapshots, "STEAM_STORE_CC_EXTRA", ["de"])
    _create_game(db_session)
    client = FakeStoreClient(
        details={
            (620, "us"): _paid(final=1999, currency="USD"),
            (620, "de"): _paid(final=1999, currency="EUR"),
        }
    )

    first = _run(db_session, client)
    second = _run(db_session, client)

    assert first["prices"] == 2
    assert second["prices"] == 0
    assert len(_snapshots(db_session)) == 2


# -------------------------------------------------------------------- resilience


def test_one_game_failure_does_not_kill_pass(db_session):
    _create_game(db_session, appid=620)
    _create_game(db_session, appid=570)

    class ExplodingClient(FakeStoreClient):
        def fetch_app_details(self, appid, cc="us"):
            if appid == 620:
                raise RuntimeError("boom")
            return super().fetch_app_details(appid, cc)

    client = ExplodingClient(details={})
    stats = _run(db_session, client)

    assert stats["games"] == 2
    assert stats["exceptions"] == 1
    # The other game still got processed.
    assert (570, "us") in client.detail_calls


# ------------------------------------------------------- progressive hydration


def _full_details(name="Portal 2"):
    return (
        AppDetailsOutcome.FOUND,
        {
            "name": name,
            "type": "game",
            "is_free": False,
            "short_description": "Stored description",
            "price_overview": {
                "initial": 1999,
                "final": 1999,
                "discount_percent": 0,
                "currency": "USD",
            },
            "genres": [{"id": "1", "description": "Action"}],
        },
    )


def test_unverified_game_hydrated_on_found(db_session):
    game = _create_game(db_session, name="Upstream Seed Name", fetch_success=False)
    client = FakeStoreClient(details={(620, "us"): _full_details("Portal 2")})

    stats = _run(db_session, client)

    db_session.expire_all()
    row = db_session.query(Game).filter_by(appid=620).one()
    assert stats["hydrated"] == 1
    assert row.fetch_success is True            # now store-verified
    assert row.name == "Portal 2"               # store name replaced seed name
    assert row.short_description == "Stored description"
    assert row.last_fetched_at is not None
    assert row.is_active is True                # never deactivated
    assert row.price_final == 1999              # display price from store
    # The SAME probe still produced the price snapshot (zero extra requests).
    assert stats["prices"] == 1
    assert len(_snapshots(db_session, row.id)) == 1


def test_verified_game_not_rehydrated(db_session):
    game = _create_game(
        db_session,
        name="Trusted Store Name",
        fetch_success=True,
        short_description="Old description",
    )
    client = FakeStoreClient(details={(620, "us"): _full_details("Different Name")})

    stats = _run(db_session, client)

    db_session.expire_all()
    row = db_session.query(Game).filter_by(appid=620).one()
    assert stats["hydrated"] == 0               # verified rows are not re-hydrated
    assert row.name == "Trusted Store Name"     # existing store data untouched
    assert row.short_description == "Old description"
    assert row.last_fetched_at is not None      # probe recorded for rotation LRU


def test_not_available_rotates_out_and_stays_active(db_session):
    _create_game(db_session, appid=620, name="Storeless", fetch_success=False)
    _create_game(db_session, appid=570, name="Other", fetch_success=False)
    client = FakeStoreClient(
        details={(620, "us"): (AppDetailsOutcome.NOT_AVAILABLE, None)}
    )

    first = _run(db_session, client, max_games=1)
    assert client.detail_calls == [(620, "us")]  # lower id first
    assert first["not_available"] == 1

    second = _run(db_session, client, max_games=1)
    # A's probe timestamp moved it to the back — B is now at the queue head,
    # so store-less rows cannot hog the pass at catalog scale.
    assert client.detail_calls[-1] == (570, "us")

    db_session.expire_all()
    row = db_session.query(Game).filter_by(appid=620).one()
    assert row.fetch_success is False           # NOT rejected as unavailable
    assert row.is_active is True                # NOT deactivated
    assert row.last_fetched_at is not None      # probe recorded (rotates out)


def test_transient_error_changes_nothing_and_is_retried(db_session):
    _create_game(db_session, appid=620, name="Flaky", fetch_success=False)
    client = FakeStoreClient(details={})  # default outcome: TRANSIENT_ERROR

    first = _run(db_session, client, max_games=1)
    second = _run(db_session, client, max_games=1)

    assert first["transient"] == 1
    assert second["transient"] == 1
    # Retried on the very next pass (no state was changed to rotate it away).
    assert client.detail_calls == [(620, "us"), (620, "us")]

    db_session.expire_all()
    row = db_session.query(Game).filter_by(appid=620).one()
    assert row.fetch_success is False           # not permanently rejected
    assert row.is_active is True                # not deactivated
    assert row.last_fetched_at is None          # no state change at all


def test_hydration_never_touches_pics_lifecycle_fields(db_session):
    game = _create_game(db_session, name="Seeded", fetch_success=False)
    game.pics_miss_count = 7
    game.last_seen_at = datetime(2026, 12, 1)
    game.first_discovered_at = datetime(2026, 11, 1)
    game.last_updated_at = datetime(2026, 11, 2)
    db_session.commit()

    client = FakeStoreClient(details={(620, "us"): _full_details("Portal 2")})
    _run(db_session, client)

    db_session.expire_all()
    row = db_session.query(Game).filter_by(appid=620).one()
    assert row.fetch_success is True            # store-verified
    assert row.pics_miss_count == 7             # PICS lifecycle untouched
    assert row.last_seen_at == datetime(2026, 12, 1)
    assert row.first_discovered_at == datetime(2026, 11, 1)
    assert row.last_updated_at == datetime(2026, 11, 2)
    assert row.is_active is True
