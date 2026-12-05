"""
Database synchronization logic for the Anonymous Steam PICS collector.

Persistence primitives used by the later phases (bootstrap scan, incremental
change-number sync, standalone worker, admin endpoints):

- Sync-state helpers: singleton state row, atomic sync lock, checkpoint save,
  change-number save.
- Idempotent product upsert into the ``games`` table via PostgreSQL/SQLite
  ``ON CONFLICT`` on ``appid``.
- PICS miss tracking: a product is only marked inactive after the configured
  number of consecutive misses; rows are never deleted.

Transactions: every mutating helper performs its writes inside a single
transaction and rolls back on error. The caller (later phases) persists the
change number only after all upserts for a change batch have committed
successfully.
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import literal, or_, update
from sqlalchemy.orm import Session

from app.models.game import Game
from app.models.steam_sync_state import SteamSyncState


SYNC_STATE_ID = 1


def utcnow() -> datetime:
    return datetime.utcnow()


def get_or_create_state(db: Session) -> SteamSyncState:
    """Return the singleton sync-state row, creating it when missing."""
    state = db.query(SteamSyncState).filter(SteamSyncState.id == SYNC_STATE_ID).one_or_none()
    if state is None:
        state = SteamSyncState(id=SYNC_STATE_ID)
        db.add(state)
        db.commit()
        db.refresh(state)
    return state


def acquire_sync_lock(db: Session) -> bool:
    """Atomically set the singleton sync state to ``is_syncing``.

    Returns True when the lock was acquired, False when another sync run holds
    it (caller should skip).
    """
    state = get_or_create_state(db)
    db.commit()

    stmt = (
        update(SteamSyncState)
        .where(SteamSyncState.id == SYNC_STATE_ID)
        .where(or_(SteamSyncState.is_syncing.is_(False), SteamSyncState.is_syncing.is_(None)))
        .values(is_syncing=True, updated_at=utcnow())
    )
    result = db.execute(stmt)
    db.commit()
    return bool(result.rowcount > 0)


def release_sync_lock(
    db: Session,
    status: str = "idle",
    error: Optional[str] = None,
) -> SteamSyncState:
    """Release the sync lock and record the terminal status / error."""
    state = get_or_create_state(db)
    state.is_syncing = False
    state.scan_status = status
    state.last_error = error
    state.updated_at = utcnow()
    db.commit()
    return state


def save_scan_checkpoint(
    db: Session,
    scanned_to: int,
    *,
    status: str = "scanning",
    run_type: str = "bootstrap",
    current_batch_start: Optional[int] = None,
    current_batch_end: Optional[int] = None,
    successful_requests: Optional[int] = None,
    failed_requests: Optional[int] = None,
) -> SteamSyncState:
    """Persist the current scan checkpoint + progress counters."""
    state = get_or_create_state(db)
    state.scanned_to = scanned_to
    state.scan_status = status
    state.last_run_type = run_type
    state.scan_started_at = state.scan_started_at or utcnow()
    state.current_batch_start = current_batch_start
    state.current_batch_end = current_batch_end
    if successful_requests is not None:
        state.successful_requests = successful_requests
    if failed_requests is not None:
        state.failed_requests = failed_requests
    state.updated_at = utcnow()
    db.commit()
    return state


def save_change_number(db: Session, change_number: int, *, run_type: str = "incremental") -> SteamSyncState:
    """Persist the last successfully processed PICS change number."""
    state = get_or_create_state(db)
    state.last_change_number = change_number
    state.baseline_change_number = state.baseline_change_number or change_number
    state.last_run_type = run_type
    state.scan_status = "completed"
    state.last_sync_at = utcnow()
    state.updated_at = utcnow()
    db.commit()
    return state


def upsert_products(db: Session, products: dict[int, dict]) -> list[int]:
    """
    Idempotent upsert of PICS products into the ``games`` table.

    - Re-running with the same appids must not create duplicate records (ON
      CONFLICT on ``games.appid``).
    - ``first_discovered_at`` is insert-only: it is never overwritten on
      updates, so discovery history is preserved.
    - Only the PICS-owned columns are updated; store-derived columns
      (short_description, prices, screenshots, ...) are left untouched.

    Writes run in a single transaction; on error the transaction is rolled back
    and nothing is persisted.
    """
    table = Game.__table__
    now = utcnow()

    processed: list[int] = []
    try:
        for appid in sorted(products):
            product = products.get(appid) or {}
            name = str(product.get("name") or f"Steam App {appid}")
            app_type = str(product.get("type") or "unknown")

            row = {
                "appid": int(appid),
                "name": name,
                "type": app_type,
                "is_active": True,
                "last_seen_at": now,
                "pics_miss_count": 0,
                "first_discovered_at": now,
                "last_updated_at": now,
            }

            if db.bind.dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as pg_insert

                stmt = pg_insert(table).values(row).on_conflict_do_update(
                    index_elements=["appid"],
                    set_={
                        table.c.name: literal(name),
                        table.c.type: literal(app_type),
                        table.c.is_active: literal(True),
                        table.c.last_seen_at: literal(now),
                        table.c.pics_miss_count: literal(0),
                        table.c.last_updated_at: literal(now),
                    },
                )
            else:
                from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                stmt = sqlite_insert(table).values(row).on_conflict_do_update(
                    index_elements=["appid"],
                    set_={
                        table.c.name: literal(name),
                        table.c.type: literal(app_type),
                        table.c.is_active: literal(True),
                        table.c.last_seen_at: literal(now),
                        table.c.pics_miss_count: literal(0),
                        table.c.last_updated_at: literal(now),
                    },
                )

            db.execute(stmt)
            processed.append(int(appid))

        db.commit()
    except Exception:
        db.rollback()
        raise

    return processed


def register_missing(db: Session, appids: list[int], miss_threshold: int = 2) -> list[int]:
    """
    Track products that were missing from a PICS response.

    A product is only marked inactive once it has missed `miss_threshold`
    consecutive PICS responses; a single miss never deactivates anything.
    Unknown appids (not yet in the catalog) are skipped — discovery owns inserts.
    Rows are never deleted.
    """
    missing: list[int] = []
    for appid in appids:
        game = db.query(Game).filter(Game.appid == int(appid)).first()
        if game is None:
            continue
        game.pics_miss_count = int(game.pics_miss_count or 0) + 1
        if int(game.pics_miss_count) >= int(miss_threshold):
            game.is_active = False
        missing.append(int(appid))
    db.commit()
    return missing
