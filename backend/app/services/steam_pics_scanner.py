"""
Initial bootstrap scanner for the Anonymous Steam PICS collector.

Discovers Steam applications through PICS in configurable id-space chunks and
persists them via the shared ``steam_pics_sync`` service, persisting checkpoints
as it goes.

Logical separation of concerns:

- Discovery / fetching: ``app.services.pics_client.PicsClient`` (Phase 2)
- Persistence: ``app.services.steam_pics_sync`` (Phase 3)
- Orchestration: this module (Phase 4)

This module intentionally does NOT implement the periodic incremental sync
(Phase 5) or scheduling (Phase 6).
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.config import (
    STEAM_PICS_AUTO_STOP_EMPTY_CHECKPOINTS,
    STEAM_PICS_CHECKPOINT_APPIDS,
    STEAM_PICS_SCAN_HARD_CEILING,
)
from app.services import steam_pics_sync as sync
from app.services.pics_client import PicsClient, PicsAuthError, PicsRequestError
from app.services.steam_pics_sync import (
    acquire_sync_lock,
    get_or_create_state,
    release_sync_lock,
    save_scan_checkpoint,
    upsert_products,
    utcnow,
)


@dataclass
class ScanResult:
    """Outcome of one bootstrap scan run."""

    status: str  # "completed" | "failed" | "skipped"
    scanned_to: Optional[int]
    processed: int = 0
    failed: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime = field(default_factory=utcnow)
    last_error: Optional[str] = None
    current_batch_start: Optional[int] = None
    current_batch_end: Optional[int] = None
    run_type: str = "bootstrap"


def run_bootstrap_scan(
    client: PicsClient,
    db: Session,
    *,
    scan_to: Optional[int] = None,
    scan_from: Optional[int] = None,
    checkpoint_appids: Optional[int] = None,
) -> ScanResult:
    """
    Run (or resume) the initial bootstrap scan over the Steam id space.

    Args:
        client: PICS client (real or fake in tests).
        db: database session.
        scan_to: inclusive upper id-space ceiling. ``None`` means "auto" (scan
            until two consecutive empty checkpoints, hard-ceilinged).
        scan_from: optional id to start from (defaults to last checkpoint + 1).
        checkpoint_appids: checkpoint cadence (defaults to STEAM_PICS_CHECKPOINT_APPIDS).

    Returns:
        ScanResult with status / progress / counters.
    """
    started_at = utcnow()
    finished_at = started_at
    status = "completed"
    last_error: Optional[str] = None
    processed = 0
    failed = 0
    current_batch_start: Optional[int] = None
    current_batch_end: Optional[int] = None

    ceiling = int(scan_to) if scan_to is not None else int(STEAM_PICS_SCAN_HARD_CEILING)
    effective_checkpoint = int(checkpoint_appids or STEAM_PICS_CHECKPOINT_APPIDS)

    state = get_or_create_state(db)
    confirmed = int(state.scanned_to or 0)
    start = int(scan_from) if scan_from is not None else confirmed + 1

    if not acquire_sync_lock(db):
        # Another run holds the lock — do not touch the lock state here.
        return ScanResult(
            status="skipped",
            scanned_to=int(state.scanned_to or 0),
            run_type="bootstrap",
            started_at=started_at,
            finished_at=utcnow(),
        )

    try:
        # Baseline change number before scanning (mirrors dump_applist.py):
        # nothing may slip between the scan and the next incremental sync.
        changes = client.get_changes_since(1, app_changes=True, package_changes=False)
        baseline = int(getattr(changes, "current_change_number", 1) or 1)
        state.baseline_change_number = baseline
        state.last_change_number = baseline
        state.scan_status = "scanning"
        state.last_run_type = "bootstrap"
        state.scan_started_at = started_at
        state.updated_at = utcnow()
        db.commit()

        empty_streak = 0
        chunk_start = start
        while chunk_start <= ceiling:
            chunk_end = min(chunk_start + effective_checkpoint - 1, ceiling)
            batch = list(range(chunk_start, chunk_end + 1))

            # The batch is not yet confirmed processed — checkpoint stays at the
            # previously confirmed value while the batch is in flight.
            save_scan_checkpoint(
                db,
                confirmed,
                status="scanning",
                run_type="bootstrap",
                current_batch_start=chunk_start,
                current_batch_end=chunk_end,
                successful_requests=client.successful_requests,
                failed_requests=client.failed_requests,
            )

            current_batch_start = chunk_start
            current_batch_end = chunk_end
            products: dict = {}
            batch_failed = False
            try:
                products = client.get_product_info(batch) or {}
                if products:
                    upsert_products(db, products)
                    processed += len(products)
            except Exception as exc:  # noqa: BLE001 - scanner must isolate batch failures
                batch_failed = True
                status = "failed"
                last_error = f"bootstrap batch {chunk_start}-{chunk_end} failed: {exc}"
                failed += 1
                finished_at = utcnow()
                break

            confirmed = chunk_end
            save_scan_checkpoint(
                db,
                confirmed,
                status="scanning",
                run_type="bootstrap",
                current_batch_start=chunk_start,
                current_batch_end=chunk_end,
                successful_requests=client.successful_requests,
                failed_requests=client.failed_requests,
            )

            if products:
                empty_streak = 0
            else:
                empty_streak += 1
            if scan_to is None and empty_streak >= int(STEAM_PICS_AUTO_STOP_EMPTY_CHECKPOINTS):
                status = "completed"
                break
            chunk_start = chunk_end + 1

        successful_requests = int(client.successful_requests)
        failed_requests = int(client.failed_requests)
        finished_at = utcnow()
        final_status = "failed" if status == "failed" else "completed"
        final_scanned_to = int(confirmed)

        save_scan_checkpoint(
            db,
            final_scanned_to,
            status=final_status,
            run_type="bootstrap",
            current_batch_start=None,
            current_batch_end=None,
            successful_requests=successful_requests,
            failed_requests=failed_requests,
        )

        return ScanResult(
            status=final_status,
            scanned_to=final_scanned_to,
            processed=processed,
            failed=failed,
            successful_requests=successful_requests,
            failed_requests=failed_requests,
            started_at=started_at,
            finished_at=finished_at,
            last_error=last_error,
            current_batch_start=current_batch_start,
            current_batch_end=current_batch_end,
            run_type="bootstrap",
        )
    except Exception as exc:  # noqa: BLE001 - release the lock on catastrophic failure
        status = "failed"
        last_error = str(exc)
        return ScanResult(
            status="failed",
            scanned_to=int(state.scanned_to or 0),
            processed=processed,
            failed=failed + 1,
            started_at=started_at,
            finished_at=utcnow(),
            last_error=last_error,
            run_type="bootstrap",
        )
    finally:
        release_sync_lock(db, status=status, error=last_error)
