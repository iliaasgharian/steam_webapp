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

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import literal, or_, update
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from app.services.pics_client import PicsClient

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


@dataclass
class SyncResult:
    """Outcome of one incremental sync run."""

    status: str  # "completed" | "failed" | "force_update_required" | "skipped"
    last_change_number: Optional[int]
    processed: int = 0
    missing: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime = field(default_factory=utcnow)
    last_error: Optional[str] = None


def sync_incremental(db: Session, client: "PicsClient") -> SyncResult:
    """
    Run one incremental PICS synchronization.

    Flow:
    1. Acquire the DB-level sync lock (skip if already held).
    2. Ensure a baseline change number exists (capture it if the bootstrap
       never ran).
    3. Fetch changes since the last persisted change number.
    4. If PICS demands a full update (``force_full_app_update``), do NOT
       advance the change number; report a structured result.
    5. Extract changed appids, resolve product info (client batches internally)
       and upsert resolved products via the idempotent upsert logic.
    6. Register unresolved appids via ``register_missing`` (two-miss threshold,
       never deletes rows).
    7. Only after all writes committed, save the new change number.
    8. Release the lock in every exit path.
    """
    started_at = utcnow()
    status = "completed"
    last_error: Optional[str] = None

    state = get_or_create_state(db)
    if not acquire_sync_lock(db):
        # Another run holds the lock; do not touch its lock state.
        return SyncResult(
            status="skipped",
            last_change_number=state.last_change_number,
            started_at=started_at,
            finished_at=utcnow(),
        )

    try:
        # Ensure a baseline exists (bootstrap may not have run yet).
        if state.last_change_number is None:
            changes = client.get_changes_since(1, app_changes=True, package_changes=False)
            baseline = int(getattr(changes, "current_change_number", 1) or 1)
            save_change_number(db, baseline, run_type="incremental")
            state = get_or_create_state(db)

        last_cn = int(state.last_change_number or 0)

        changes = client.get_changes_since(last_cn, app_changes=True, package_changes=False)

        if getattr(changes, "force_full_app_update", False):
            last_error = (
                "PICS requires a full update (force_full_app_update); "
                "change number was not advanced"
            )
            status = "force_update_required"
            return SyncResult(
                status=status,
                last_change_number=last_cn,
                started_at=started_at,
                finished_at=utcnow(),
                last_error=last_error,
            )

        changed = [int(c.appid) for c in (getattr(changes, "app_changes", None) or [])]
        current_cn = int(getattr(changes, "current_change_number", last_cn) or last_cn)

        if not changed:
            # Nothing changed since the last processed change number.
            save_change_number(db, current_cn, run_type="incremental")
            return SyncResult(
                status="completed",
                last_change_number=current_cn,
                successful_requests=client.successful_requests,
                failed_requests=client.failed_requests,
                started_at=started_at,
                finished_at=utcnow(),
            )

        # Resolve product info for the changed appids (batching handled by the client).
        try:
            products = client.get_product_info(changed) or {}
        except Exception as exc:  # noqa: BLE001 - isolate request failure
            last_error = f"PICS product-info request failed for changed appids {changed}: {exc}"
            status = "failed"
            return SyncResult(
                status=status,
                last_change_number=last_cn,
                last_error=last_error,
                started_at=started_at,
                finished_at=utcnow(),
            )

        # Upsert resolved products (atomic; rolls back on DB error).
        try:
            upsert_products(db, products)
        except Exception as exc:  # noqa: BLE001
            last_error = f"database upsert failed: {exc}"
            status = "failed"
            return SyncResult(
                status=status,
                last_change_number=last_cn,
                last_error=last_error,
                started_at=started_at,
                finished_at=utcnow(),
            )

        processed = len(products)

        # Missing products: changed appids that did not resolve. register_missing
        # only deactivates after the miss threshold; rows are never deleted.
        unresolved = sorted(set(int(a) for a in changed) - set(int(a) for a in products.keys()))
        if unresolved:
            register_missing(db, unresolved, miss_threshold=2)

        # All writes committed; only now advance the change number.
        try:
            save_change_number(db, current_cn, run_type="incremental")
        except Exception as exc:  # noqa: BLE001
            last_error = f"persisting new change number failed: {exc}"
            status = "failed"
            return SyncResult(
                status=status,
                last_change_number=last_cn,
                processed=processed,
                missing=len(unresolved),
                last_error=last_error,
                started_at=started_at,
                finished_at=utcnow(),
            )

        return SyncResult(
            status="completed",
            last_change_number=current_cn,
            processed=processed,
            missing=len(unresolved),
            successful_requests=client.successful_requests,
            failed_requests=client.failed_requests,
            started_at=started_at,
            finished_at=utcnow(),
        )
    finally:
        release_sync_lock(db, status=status, error=last_error)
