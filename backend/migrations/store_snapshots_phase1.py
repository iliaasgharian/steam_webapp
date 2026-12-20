"""Store-API snapshot phase — additive schema for multi-region price history.

Safe and idempotent, following the same pattern as ``steam_pics_phase1``:
it creates missing tables/indexes and adds missing columns with sensible
defaults. It never drops or rewrites a table, and existing rows are preserved.

What it does:
    1. ``Base.metadata.create_all`` creates any missing table without
       touching existing ones (``price_snapshots`` / ``player_snapshots``
       already exist in deployed databases — they are skipped there).
    2. Adds the region discriminator to ``price_snapshots``:
           country VARCHAR NOT NULL DEFAULT 'us'
       Existing rows default to 'us' (the only region recorded so far), so
       historical snapshots keep working and become filterable.
    3. Creates ``ix_player_snapshots_game_recorded`` on
       ``player_snapshots (game_id, recorded_at)`` if missing — matches the
       model so the snapshot rotation query and /players range filters stay
       fast as the table grows. (``CREATE INDEX IF NOT EXISTS`` works on both
       SQLite and PostgreSQL.)

Usage (from the ``backend`` directory):
    python -m migrations.store_snapshots_phase1

Works against whichever database ``DATABASE_URL`` points to (SQLite by
default, PostgreSQL in production).
"""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from app import models  # noqa: F401  (registers every table on Base.metadata)
from app.database import DATABASE_URL, Base, engine as default_engine


def _add_column_if_missing(engine: Engine, table: str, column: str, ddl: str) -> bool:
    """Add ``column`` to ``table`` when absent. Returns True when added."""
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return False
    existing = {col["name"] for col in inspector.get_columns(table)}
    if column in existing:
        return False
    with engine.begin() as connection:
        connection.execute(
            text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl}')
        )
    return True


def _create_index_if_missing(engine: Engine, table: str, index_ddl: str) -> bool:
    """Run ``CREATE INDEX IF NOT EXISTS ...`` when the index is absent."""
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return False
    existing = {ix["name"] for ix in inspector.get_indexes(table)}
    # "CREATE INDEX IF NOT EXISTS <name> ..." -> <name>
    index_name = index_ddl.split("EXISTS", 1)[1].split()[0]
    if index_name in existing:
        return False
    with engine.begin() as connection:
        connection.execute(text(index_ddl))
    return True


def run_migration(engine: Engine | None = None) -> dict[str, list[str]]:
    """Apply the snapshot-phase migration. Returns {object: [changes]}.

    Accepts an explicit engine so tests can run it against a throwaway
    database. Calling it repeatedly is a no-op.
    """
    target = engine or default_engine

    # Create missing tables only — no existing schema is altered here.
    Base.metadata.create_all(bind=target)

    added: dict[str, list[str]] = {}

    if _add_column_if_missing(
        target,
        "price_snapshots",
        "country",
        "VARCHAR NOT NULL DEFAULT 'us'",
    ):
        added.setdefault("price_snapshots", []).append("country")

    if _create_index_if_missing(
        target,
        "player_snapshots",
        "CREATE INDEX IF NOT EXISTS ix_player_snapshots_game_recorded "
        "ON player_snapshots (game_id, recorded_at)",
    ):
        added.setdefault("player_snapshots", []).append(
            "ix_player_snapshots_game_recorded"
        )

    return added


def main() -> None:
    added = run_migration()
    print(f"Store snapshot migration complete (target: {DATABASE_URL})")
    if not added:
        print("Schema already up to date — nothing to do.")
        return
    for table, changes in added.items():
        print(f"  {table}: {', '.join(changes)}")


if __name__ == "__main__":
    main()
