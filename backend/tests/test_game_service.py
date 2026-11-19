"""
Tests for the Steam game upsert logic (app/services/game_service.py).
"""

import json


def _details(**overrides):
    payload = {
        "name": "Counter-Strike 2",
        "type": "game",
        "is_free": True,
        "short_description": "A fast-paced shooter",
        "detailed_description": "Full description",
        "header_image": "https://example.com/header.jpg",
        "release_date": "2012-08-21",
        "is_released": True,
        "price_overview": {"currency": "USD", "initial_price": 0, "final_price": 0, "discount_percent": 0},
        "metacritic": {"score": 88},
        "reviews": {"positive": 9000, "negative": 1000},
        "genres": [{"id": 4, "description": "Action"}],
        "categories": [{"id": 1, "description": "Single-player"}],
        "developers": [{"name": "Valve"}],
        "publishers": [{"name": "Valve"}],
        "screenshots": [{"url": "https://example.com/shot.jpg"}],
    }
    payload.update(overrides)
    return payload


def test_game_payload_maps_steam_fields():
    from app.services.game_service import game_payload

    data = game_payload(730, _details())

    assert data["appid"] == 730
    assert data["name"] == "Counter-Strike 2"
    assert data["is_free"] is True
    assert data["price_initial"] == 0
    assert data["price_final"] == 0
    assert data["discount_percent"] == 0
    assert data["currency"] == "USD"
    assert data["release_date"] == "2012-08-21"
    assert data["metacritic_score"] == 88
    assert data["positive_reviews"] == 9000
    assert data["negative_reviews"] == 1000
    # Screenshots are stored JSON-encoded, like everywhere else.
    assert json.loads(data["screenshots"]) == ["https://example.com/shot.jpg"]


def test_game_payload_paid_game_price():
    from app.services.game_service import game_payload

    data = game_payload(570, _details(name="Dota 2", is_free=False, price_overview={"currency": "USD", "initial_price": 700, "final_price": 700, "discount_percent": 0}))

    assert data["is_free"] is False
    assert data["price_initial"] == 700
    assert data["price_final"] == 700
    assert data["discount_percent"] == 0


def test_upsert_creates_new_game(db_session):
    from app.services.game_service import upsert_game

    game = upsert_game(db_session, 730, _details())

    assert game is not None
    assert game.appid == 730
    assert game.name == "Counter-Strike 2"
    assert game.fetch_success is True
    assert len(game.genres) == 1
    assert game.genres[0].description == "Action"
    assert len(game.categories) == 1
    assert game.categories[0].description == "Single-player"
    assert len(game.developers) == 1
    assert game.developers[0].name == "Valve"
    assert len(game.publishers) == 1


def test_upsert_updates_existing_game(db_session):
    from app.services.game_service import upsert_game

    first = upsert_game(db_session, 730, _details(is_free=False, price_overview={"currency": "USD", "initial_price": 700, "final_price": 700, "discount_percent": 0}))
    second = upsert_game(db_session, 730, _details())

    assert second.id == first.id
    assert second.price_final == 0
    assert second.is_free is True
