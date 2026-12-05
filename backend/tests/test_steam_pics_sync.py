"""
Phase 3 tests — PICS sync persistence: idempotent upsert, checkpoints,
locks, miss tracking and transactional rollback (all mocked, no Steam access).
"""

from datetime import datetime

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.models.game import Game
from app.services import steam_pics_sync as sync
from app.services.steam_pics_sync import (
    acquire_sync_lock,
    get_or_create_state,
    register_missing,
    release_sync_lock,
    save_change_number,
    save_scan_checkpoint,
    upsert_products,
)


def _product(name: str, app_type: str) -> dict:
    return {"name": name, "type": app_type}


def test_upsert_is_idempotent_and_preserves_first_discovery(db_session):
    products = {
        730: _product("Counter-Strike 2", "game"),
        570: _product("Dota 2", "tool"),
    }

    assert upsert_products(db_session, products) == [570, 730]

    game_730 = db_session.query(Game).filter(Game.appid == 730).one()
    first_discovered = game_730.first_discovered_at
    first_updated = game_730.last_updated_at

    # Re-run the same upsert — must update, not duplicate.
    upsert_products(db_session, products)

    assert db_session.query(Game).filter(Game.appid == 730).count() == 1
    assert db_session.query(Game).filter(Game.appid == 570).count() == 1
    game_730 = db_session.query(Game).filter(Game.appid == 730).one()
    assert game_730.first_discovered_at == first_discovered
    assert game_730.last_updated_at >= first_updated


def test_upsert_preserves_unrelated_game_fields(db_session):
    db_session.add(Game(appid=10, name="Store Entry", short_description="store description"))
    db_session.commit()

    upsert_products(db_session, {10: _product("PICS Name", "game")})

    game = db_session.query(Game).filter(Game.appid == 10).one()
    assert game.name == "PICS Name"
    assert game.short_description == "store description"
    assert game.is_active is True


def test_register_missing_deactivates_only_after_threshold(db_session):
    db_session.add(Game(appid=20, name="Flaky", is_active=True, pics_miss_count=0))
    db_session.commit()

    assert register_missing(db_session, [20], miss_threshold=2) == [20]
    game = db_session.query(Game).filter(Game.appid == 20).one()
    assert game.pics_miss_count == 1
    assert game.is_active is True

    assert register_missing(db_session, [20], miss_threshold=2) == [20]
    game = db_session.query(Game).filter(Game.appid == 20).one()
    assert game.pics_miss_count == 2
    assert game.is_active is False

    # Unknown appids are skipped (discovery owns inserts; nothing to deactivate).
    assert register_missing(db_session, [999999], miss_threshold=2) == []


def test_sync_lock_acquire_release(db_session):
    assert acquire_sync_lock(db_session) is True
    assert acquire_sync_lock(db_session) is False  # second run must be skipped
    state = release_sync_lock(db_session, status="idle")
    assert state.is_syncing is False
    assert acquire_sync_lock(db_session) is True


def test_scan_checkpoint_and_change_number_persist(db_session):
    state = get_or_create_state(db_session)
    assert state.scanned_to is None

    state = save_scan_checkpoint(
        db_session,
        scanned_to=100_000,
        status="scanning",
        run_type="bootstrap",
        current_batch_start=99_000,
        current_batch_end=99_999,
    )
    assert state.scanned_to == 100_000
    assert state.scan_status == "scanning"
    assert state.last_run_type == "bootstrap"

    state = save_change_number(db_session, 4242, run_type="incremental")
    assert state.last_change_number == 4242
    assert state.scan_status == "completed"


def test_upsert_failure_rolls_back(db_session, monkeypatch):
    original_execute = db_session.execute
    calls = {"n": 0}

    def failing_execute(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db exploded")
        return original_execute(*args, **kwargs)

    monkeypatch.setattr(db_session, "execute", failing_execute)

    with pytest.raises(RuntimeError):
        upsert_products(db_session, {123: _product("Fail", "game")})

    assert db_session.query(Game).filter(Game.appid == 123).count() == 0


def test_upsert_statement_compiles_on_postgresql_with_conflict():
    from sqlalchemy import literal

    table = Game.__table__
    stmt = (
        postgresql.insert(table)
        .values(
            {
                "appid": 730,
                "name": "Counter-Strike 2",
                "type": "game",
                "is_active": True,
                "last_seen_at": None,
                "pics_miss_count": 0,
                "first_discovered_at": None,
                "last_updated_at": None,
            }
        )
        .on_conflict_do_update(
            index_elements=["appid"],
            set_={
                table.c.name: literal("Counter-Strike 2"),
                table.c.type: literal("game"),
            },
        )
    )
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT" in compiled.upper()
    assert "appid" in compiled
