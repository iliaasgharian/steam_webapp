"""
Manual one-shot incremental Steam PICS synchronization.

Run with (from the backend directory):
    python -m app.scripts.pics_sync

Uses the existing project conventions: creates a PicsClient (anonymous login),
opens a database session, runs one incremental sync, prints a structured
summary, and always closes the client and database.

Exit codes: 0 = completed, 1 = failed / force_update_required / skipped / error.
"""

import argparse
from typing import Optional

from app.database import SessionLocal
from app.services.pics_client import PicsClient
from app.services.steam_pics_sync import sync_incremental


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run one incremental Steam PICS sync")
    args = parser.parse_args(argv)

    client = PicsClient()
    db = SessionLocal()
    exit_code = 0
    try:
        client.connect()
        result = sync_incremental(db, client)
        print(f"sync status: {result.status}")
        print(f"last_change_number: {result.last_change_number}")
        print(f"processed: {result.processed}")
        print(f"missing: {result.missing}")
        print(
            f"successful_requests: {result.successful_requests}, "
            f"failed_requests: {result.failed_requests}"
        )
        if result.last_error:
            print(f"last_error: {result.last_error}")
        exit_code = 0 if result.status == "completed" else 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"sync error: {exc}")
        exit_code = 1
    finally:
        client.close()
        db.close()

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
