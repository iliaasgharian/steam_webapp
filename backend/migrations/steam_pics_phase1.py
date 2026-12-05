"""Phase 1 — additive schema for the Anonymous Steam PICS collector.

Safe and idempotent: it creates missing tables and adds missing columns with
sensible defaults. It never drops or rewrites a table, and existing rows are
preserved (new columns are backfilled by their SQL defaults).

What it does:
    1. ``Base.metadata.create_all`` creates the ``steam_sync_state`` table
       (and any other missing table) without touching existing ones.
    2. Adds lifecycle columns to ``games``:
           is_active        BOOLEAN NOT NULL DEFAULT TRUE
           last_seen_at     TIMESTAMP
           pics_miss_count  INTEGER NOT NULL DEFAULT 0
    3. Adds ``users.is_admin`` (BOOLEAN NOT NULL DEFAULT FALSE).
    4. Adds persisted progress columns to ``steam_sync_state`` for deployments
       where the table already exists from an earlier build.

Usage (from the ``backend`` directory):
    python -m migrations.steam_pics_phase1

Works against whichever database ``DATABASE_URL`` points to (SQLite by
default, PostgreSQL in production).
"""

from typing import Iterable

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from app import models  # noqa: F401  (registers every table on Base.metadata)
from app.database import DATABASE_URL, Base, engine as default_engine


def _boolean_literals(engine: Engine) -> tuple[str, str]:
    """Return SQL literals for TRUE/FALSE on the active dialect."""
    if engine.dialect.name == "sqlite":
        return "1", "0"
    return "TRUE", "FALSE"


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


def run_migration(engine: Engine | None = None) -> dict[str, list[str]]:
    """Apply the Phase 1 migration. Returns {table: [added columns]}.

    Accepts an explicit engine so tests can run it against a throwaway
    database. Calling it repeatedly is a no-op.
    """
    target = engine or default_engine

    # Create missing tables (notably steam_sync_state). Existing tables are
    # skipped by SQLAlchemy, so no existing schema is altered here.
    Base.metadata.create_all(bind=target)

    true_literal, false_literal = _boolean_literals(target)

    columns: dict[str, Iterable[tuple[str, str]]] = {
        "games": [
            ("is_active", f"BOOLEAN NOT NULL DEFAULT {true_literal}"),
            ("last_seen_at", "TIMESTAMP"),
            ("pics_miss_count", "INTEGER NOT NULL DEFAULT 0"),
            ("first_discovered_at", "TIMESTAMP"),
            ("last_updated_at", "TIMESTAMP"),
        ],
        "users": [
            ("is_admin", f"BOOLEAN NOT NULL DEFAULT {false_literal}"),
        ],
        "steam_sync_state": [
            ("last_run_type", "VARCHAR"),
            ("scan_started_at", "TIMESTAMP"),
            ("current_batch_start", "INTEGER"),
            ("current_batch_end", "INTEGER"),
            ("successful_requests", "INTEGER NOT NULL DEFAULT 0"),
            ("failed_requests", "INTEGER NOT NULL DEFAULT 0"),
        ],
    }

    added: dict[str, list[str]] = {}
    for table, table_columns in columns.items():
        for column, ddl in table_columns:
            if _add_column_if_missing(target, table, column, ddl):
                added.setdefault(table, []).append(column)
    return added


def main() -> None:
    added = run_migration()
    print(f"Phase 1 migration complete (target: {DATABASE_URL})")
    if not added:
        print("Schema already up to date — nothing to do.")
        return
    for table, table_columns in added.items():
        print(f"  {table}: added {', '.join(table_columns)}")


if __name__ == "__main__":
    main()
