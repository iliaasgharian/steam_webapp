"""
Bulk-seed the games catalog from the upstream games-only snapshot
(data/game.json of Austrum-lab/steam-appdb).

Run with (from the backend directory):
    python -m app.scripts.seed_catalog --dry-run     # preview, writes nothing
    python -m app.scripts.seed_catalog               # insert missing appids
    python -m app.scripts.seed_catalog --batch-size 1000

Safety guarantees:
    - The snapshot is fetched and FULLY validated by appdb_catalog before
      any database write happens; an invalid/truncated/corrupt source
      results in zero writes.
    - Only INSERTs rows for appids not already present. An existing row is
      never updated: verified Store-derived data, prices, descriptions,
      is_active and every PICS lifecycle field (last_seen_at,
      pics_miss_count, first_discovered_at, last_updated_at) stay exactly
      as they are. Upstream names are never written over store names.
    - Imported rows are marked unverified: type="game", fetch_success=False,
      last_fetched_at=seed time, prices NULL. Progressive hydration through
      the snapshot pipeline replaces them with verified Store data later.
    - Rows are inserted in committed batches; a failure rolls back the
      in-flight batch, leaving only complete batches behind — and because
      seeding is idempotent, re-running finishes the job without duplicates.
    - Nothing here ever deletes or deactivates a game, and PICS-owned state
      (steam_sync_state) is not touched.

Exit codes: 0 = completed, 1 = failed / source rejected.
"""

import argparse
import sys
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.config import SEED_BATCH_SIZE
from app.database import SessionLocal
from app.models.game import Game
from app.services import appdb_catalog
from app.services.appdb_catalog import AppdbCatalog, AppdbCatalogError


def _insert_batch(db: Session, batch: list[tuple[int, str]], now: datetime) -> int:
    """Insert one batch of (appid, name) rows and commit it."""
    for appid, name in batch:
        db.add(
            Game(
                appid=appid,
                name=name,
                type="game",
                fetch_success=False,   # imported, not yet store-verified
                last_fetched_at=now,   # seed marker (rotation LRU)
            )
        )
    db.commit()
    return len(batch)


def main(
    argv: Optional[list[str]] = None,
    *,
    dry_run: bool = False,
    batch_size: Optional[int] = None,
    db: Optional[Session] = None,
    catalog: Optional[AppdbCatalog] = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Seed the games catalog from the upstream games-only snapshot"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and validate, report what would happen, write nothing",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help=f"rows per committed batch (default {SEED_BATCH_SIZE})",
    )
    args = parser.parse_args(argv)
    dry_run = dry_run or args.dry_run
    size = args.batch_size or batch_size or SEED_BATCH_SIZE

    owns_db = db is None
    db = db or SessionLocal()

    summary = {
        "fetched": 0,
        "valid": 0,
        "skipped": 0,
        "already-existing": 0,
        "inserted": 0,
        "failed": 0,
    }

    try:
        # 1) Fetch + validate BEFORE any write (invalid source => zero writes).
        try:
            source = catalog or appdb_catalog.fetch_catalog()
        except AppdbCatalogError as exc:
            print(f"Catalog source rejected: {exc}")
            summary["failed"] = 1
            return 1

        summary["fetched"] = source.fetched_count
        summary["valid"] = source.valid_count
        summary["skipped"] = source.invalid_count + source.duplicate_count

        # 2) Diff against the database (insert-only; existing rows untouched).
        existing = {
            appid for (appid,) in db.query(Game.appid).all() if appid is not None
        }
        missing = [
            entry for entry in source.entries if entry[0] not in existing
        ]
        summary["already-existing"] = source.valid_count - len(missing)

        if dry_run:
            print(
                "DRY RUN — no rows written. "
                f"fetched={summary['fetched']} valid={summary['valid']} "
                f"would-insert={len(missing)} "
                f"already-existing={summary['already-existing']} "
                f"skipped={summary['skipped']}"
            )
            return 0

        # 3) Insert missing appids in committed batches (idempotent).
        now = datetime.utcnow()
        for start in range(0, len(missing), size):
            batch = missing[start : start + size]
            try:
                summary["inserted"] += _insert_batch(db, batch, now)
            except Exception as exc:  # noqa: BLE001 - report and stop cleanly
                db.rollback()
                summary["failed"] = len(batch)
                print(
                    f"Seed FAILED at batch starting at index {start} "
                    f"({len(batch)} rows): {type(exc).__name__}: {exc}"
                )
                print(
                    "Committed batches remain valid; re-run the seed to finish "
                    "(it is idempotent)."
                )
                _print_summary(summary)
                return 1

        _print_summary(summary)
        return 0
    finally:
        if owns_db:
            db.close()


def _print_summary(summary: dict) -> None:
    print(
        "Seed summary: "
        f"fetched={summary['fetched']} valid={summary['valid']} "
        f"inserted={summary['inserted']} "
        f"already-existing={summary['already-existing']} "
        f"skipped={summary['skipped']} failed={summary['failed']}"
    )


if __name__ == "__main__":
    sys.exit(main())
