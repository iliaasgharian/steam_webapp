"""Phase 1 tests: schema additions and the additive migration.

These tests do not touch Steam and do not scan any app ids.
"""

from datetime import datetime

from sqlalchemy import create_engine, inspect, text


def test_steam_sync_state_is_registered():
    """The model must be imported so create_all() actually creates the table."""
    from app import models  # noqa: F401
    from app.database import Base

    assert "steam_sync_state" in Base.metadata.tables


def test_game_pics_lifecycle_columns_default(db_session):
    from app.models.game import Game

    game = Game(appid=990001, name="PICS Test Game")
    db_session.add(game)
    db_session.commit()
    db_session.refresh(game)

    assert game.is_active is True
    assert game.pics_miss_count == 0
    assert game.last_seen_at is None


def test_user_is_admin_defaults_false(db_session):
    from app.models.user import User

    user = User(
        email="pics-admin@example.com",
        password_hash="x",
        created_at=datetime.utcnow(),
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    assert user.is_admin is False


def test_steam_sync_state_progress_defaults(db_session):
    from app.models.steam_sync_state import SteamSyncState

    state = SteamSyncState(id=1)
    db_session.add(state)
    db_session.commit()
    db_session.refresh(state)

    assert state.is_syncing is False
    assert state.successful_requests == 0
    assert state.failed_requests == 0
    assert state.last_change_number is None
    assert state.scan_status is None


def test_migration_adds_columns_and_preserves_existing_rows(tmp_path):
    """Simulate an older database and verify the migration is safe + idempotent."""
    from migrations.steam_pics_phase1 import run_migration

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")

    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE games ("
            "id INTEGER PRIMARY KEY, "
            "appid INTEGER UNIQUE NOT NULL, "
            "name VARCHAR NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO games (appid, name) VALUES (730, 'Counter-Strike 2')"
        ))
        conn.execute(text(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY, "
            "email VARCHAR UNIQUE NOT NULL, "
            "password_hash VARCHAR NOT NULL, "
            "created_at DATETIME NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO users (email, password_hash, created_at) "
            "VALUES ('legacy@example.com', 'hash', CURRENT_TIMESTAMP)"
        ))

    first_run = run_migration(engine)
    second_run = run_migration(engine)

    assert "games" in first_run
    assert "users" in first_run
    assert second_run == {}, "migration must be idempotent"

    inspector = inspect(engine)
    game_columns = {col["name"] for col in inspector.get_columns("games")}
    user_columns = {col["name"] for col in inspector.get_columns("users")}
    assert {"is_active", "last_seen_at", "pics_miss_count"} <= game_columns
    assert "is_admin" in user_columns
    assert "steam_sync_state" in inspector.get_table_names()

    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT appid, name, is_active, pics_miss_count FROM games"
        )).one()
        assert row.appid == 730
        assert row.name == "Counter-Strike 2"
        assert bool(row.is_active) is True
        assert row.pics_miss_count == 0

        user_row = conn.execute(text("SELECT email, is_admin FROM users")).one()
        assert user_row.email == "legacy@example.com"
        assert bool(user_row.is_admin) is False
