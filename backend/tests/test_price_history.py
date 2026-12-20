"""
Tests for the read API added in Phase 3:
  - GET /api/games/{appid}/price-history (range + country filters)
  - GET /api/games/{appid}/players      (range filter now actually applied)
"""

from datetime import datetime, timedelta

from app.models.game import Game
from app.models.player_snapshot import PlayerSnapshot
from app.models.price_snapshot import PriceSnapshot


def _create_game(db_session, **overrides):
    defaults = dict(appid=620, name="Portal 2", type="game", is_active=True)
    defaults.update(overrides)
    game = Game(**defaults)
    db_session.add(game)
    db_session.commit()
    db_session.refresh(game)
    return game


def _add_price(db_session, game_id, **overrides):
    defaults = dict(
        game_id=game_id,
        price_initial=1999,
        price_final=1999,
        discount_percent=0,
        currency="USD",
        country="us",
        recorded_at=datetime.utcnow(),
    )
    defaults.update(overrides)
    snapshot = PriceSnapshot(**defaults)
    db_session.add(snapshot)
    db_session.commit()
    return snapshot


def _add_player(db_session, game_id, count, recorded_at):
    snapshot = PlayerSnapshot(game_id=game_id, player_count=count, recorded_at=recorded_at)
    db_session.add(snapshot)
    db_session.commit()
    return snapshot


# ---------------------------------------------------------------- price history


def test_price_history_returns_snapshots_ascending(client, db_session):
    game = _create_game(db_session)
    _add_price(db_session, game.id, price_final=1999, recorded_at=datetime.utcnow() - timedelta(days=2))
    _add_price(db_session, game.id, price_final=1499, recorded_at=datetime.utcnow() - timedelta(days=1))

    response = client.get(f"/api/games/{game.appid}/price-history")
    assert response.status_code == 200
    data = response.json()
    assert data["appid"] == 620
    assert data["range"] == "30d"
    assert data["country"] is None
    assert [s["price_final"] for s in data["data"]] == [1999, 1499]
    assert data["data"][0]["country"] == "us"


def test_price_history_range_excludes_old_snapshots(client, db_session):
    game = _create_game(db_session)
    _add_price(db_session, game.id, price_final=1999, recorded_at=datetime.utcnow() - timedelta(days=5))
    _add_price(db_session, game.id, price_final=1499, recorded_at=datetime.utcnow() - timedelta(hours=1))

    response = client.get(f"/api/games/{game.appid}/price-history?range=24h")
    data = response.json()
    assert [s["price_final"] for s in data["data"]] == [1499]


def test_price_history_range_all_includes_everything(client, db_session):
    game = _create_game(db_session)
    _add_price(db_session, game.id, price_final=1999, recorded_at=datetime.utcnow() - timedelta(days=400))
    _add_price(db_session, game.id, price_final=1499, recorded_at=datetime.utcnow() - timedelta(hours=1))

    response = client.get(f"/api/games/{game.appid}/price-history?range=all")
    assert len(response.json()["data"]) == 2


def test_price_history_filters_by_country(client, db_session):
    game = _create_game(db_session)
    _add_price(db_session, game.id, country="us", currency="USD", price_final=1999)
    _add_price(db_session, game.id, country="de", currency="EUR", price_final=1899)

    response = client.get(f"/api/games/{game.appid}/price-history?country=DE")
    data = response.json()
    assert data["country"] == "de"
    assert [s["price_final"] for s in data["data"]] == [1899]
    assert data["data"][0]["currency"] == "EUR"


def test_price_history_unknown_game_404(client, db_session):
    response = client.get("/api/games/999999/price-history")
    assert response.status_code == 404


def test_price_history_invalid_range_422(client, db_session):
    game = _create_game(db_session)
    response = client.get(f"/api/games/{game.appid}/price-history?range=99d")
    assert response.status_code == 422


def test_price_history_empty(client, db_session):
    game = _create_game(db_session)
    response = client.get(f"/api/games/{game.appid}/price-history")
    assert response.status_code == 200
    assert response.json()["data"] == []


# ---------------------------------------------------------------- player history


def test_player_history_range_filters_old_snapshots(client, db_session):
    game = _create_game(db_session)
    _add_player(db_session, game.id, 100, datetime.utcnow() - timedelta(days=3))
    _add_player(db_session, game.id, 200, datetime.utcnow() - timedelta(hours=1))

    response = client.get(f"/api/games/{game.appid}/players?range=24h")
    data = response.json()
    assert data["range"] == "24h"
    assert [s["player_count"] for s in data["data"]] == [200]


def test_player_history_range_all_returns_everything(client, db_session):
    game = _create_game(db_session)
    _add_player(db_session, game.id, 100, datetime.utcnow() - timedelta(days=3))
    _add_player(db_session, game.id, 200, datetime.utcnow() - timedelta(hours=1))

    response = client.get(f"/api/games/{game.appid}/players?range=all")
    assert [s["player_count"] for s in response.json()["data"]] == [100, 200]
