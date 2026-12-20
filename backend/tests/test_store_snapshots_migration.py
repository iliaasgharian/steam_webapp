"""
Tests for migrations/store_snapshots_phase1.py — additive column + index,
existing rows preserved, idempotent re-runs.
"""

from sqlalchemy import create_engine, inspect, text


def _make_legacy_db(tmp_path):
    """Older schema: price_snapshots without `country`, player_snapshots
    without the composite index."""
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_snapshots.db'}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE games ("
            "id INTEGER PRIMARY KEY, "
            "appid INTEGER UNIQUE NOT NULL, "
            "name VARCHAR NOT NULL)"
        ))
        conn.execute(text("INSERT INTO games (appid, name) VALUES (620, 'Portal 2')"))
        conn.execute(text(
            "CREATE TABLE price_snapshots ("
            "id INTEGER PRIMARY KEY, "
            "game_id INTEGER NOT NULL, "
            "price_initial INTEGER, "
            "price_final INTEGER, "
            "discount_percent INTEGER, "
            "currency VARCHAR, "
            "recorded_at DATETIME NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO price_snapshots "
            "(game_id, price_initial, price_final, discount_percent, currency, recorded_at) "
            "VALUES (1, 1999, 1999, 0, 'USD', '2026-01-01 00:00:00')"
        ))
        conn.execute(text(
            "CREATE TABLE player_snapshots ("
            "id INTEGER PRIMARY KEY, "
            "game_id INTEGER NOT NULL, "
            "player_count INTEGER NOT NULL, "
            "recorded_at DATETIME NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO player_snapshots (game_id, player_count, recorded_at) "
            "VALUES (1, 100, '2026-01-01 00:00:00')"
        ))
    return engine


def test_migration_adds_country_and_index_preserving_rows(tmp_path):
    from migrations.store_snapshots_phase1 import run_migration

    engine = _make_legacy_db(tmp_path)

    first_run = run_migration(engine)
    second_run = run_migration(engine)

    assert "price_snapshots" in first_run
    assert "country" in first_run["price_snapshots"]
    assert "player_snapshots" in first_run
    assert "ix_player_snapshots_game_recorded" in first_run["player_snapshots"]
    assert second_run == {}, "migration must be idempotent"

    inspector = inspect(engine)
    price_columns = {col["name"] for col in inspector.get_columns("price_snapshots")}
    assert "country" in price_columns
    indexes = {ix["name"] for ix in inspector.get_indexes("player_snapshots")}
    assert "ix_player_snapshots_game_recorded" in indexes

    # Existing row preserved and backfilled with the default region.
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT price_final, currency, country FROM price_snapshots"
        )).one()
        assert row.price_final == 1999
        assert row.currency == "USD"
        assert row.country == "us"

        player_row = conn.execute(text(
            "SELECT player_count FROM player_snapshots"
        )).one()
        assert player_row.player_count == 100


def test_migration_creates_missing_tables_on_fresh_db(tmp_path):
    from migrations.store_snapshots_phase1 import run_migration

    engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    run_migration(engine)

    tables = set(inspect(engine).get_table_names())
    assert {"price_snapshots", "player_snapshots"} <= tables

    # Fresh tables come from Base.metadata, so they include `country` and
    # the composite index already — a second run is a no-op.
    assert run_migration(engine) == {}
