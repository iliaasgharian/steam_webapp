"""
Singleton state row that tracks the progress of the Anonymous Steam PICS
AppID collection: the incremental change number, the bootstrap baseline, the
scan checkpoint and the current sync status.

Only one row is ever used (id = 1). It is created on first use and reused
for the lifetime of the deployment.
"""

from sqlalchemy import Column, Integer, String, DateTime, Boolean
from app.database import Base


class SteamSyncState(Base):
    __tablename__ = "steam_sync_state"

    id = Column(Integer, primary_key=True, nullable=False)

    # Last PICS change number successfully processed by the incremental sync.
    last_change_number = Column(Integer, nullable=True)
    # Change number captured when the initial bootstrap scan started — used as
    # the baseline for subsequent incremental syncs.
    baseline_change_number = Column(Integer, nullable=True)

    # Highest appid confirmed scanned during the bootstrap scan (checkpoint).
    scanned_to = Column(Integer, nullable=True)

    # Scan / sync status: idle, scanning, syncing, completed, failed, skipped.
    scan_status = Column(String, nullable=True)

    # DB-level lock so two sync runs (e.g. scheduler + manual admin trigger)
    # never overlap.
    is_syncing = Column(Boolean, default=False)

    last_sync_at = Column(DateTime, nullable=True)
    last_error = Column(String, nullable=True)
    updated_at = Column(DateTime, nullable=True)

    # Current-run progress, persisted so the status endpoint returns accurate
    # data even when the sync runs in a different process (standalone worker).
    last_run_type = Column(String, nullable=True)  # "bootstrap" | "incremental"
    scan_started_at = Column(DateTime, nullable=True)
    current_batch_start = Column(Integer, nullable=True)
    current_batch_end = Column(Integer, nullable=True)
    successful_requests = Column(Integer, default=0)
    failed_requests = Column(Integer, default=0)
