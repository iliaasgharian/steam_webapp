"""
Manual initial-bootstrap scanner CLI for the Anonymous Steam PICS collector.

Runs the bootstrap scan (id-space walk) against a live anonymous PICS client and
persists results via the shared sync service.

This is a MANUAL tool only — it must never be auto-started from the FastAPI
lifespan (Phase 4 scope).

Usage (from the backend directory):
    python -m app.scripts.pics_scanner --scan-to 100   # limited genuine execution limit
    python -m app.scripts.pics_scanner --scan-to auto  # full bootstrap scan

Exit codes: 0 = completed (or skipped), 1 = failed / error / skipped-run.
"""

import argparse
from typing import Optional

from app.database import SessionLocal
from app.services.pics_client import PicsClient
from app.services.steam_pics_scanner import run_bootstrap_scan


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Anonymous Steam PICS bootstrap scanner (manual)",
    )
    parser.add_argument(
        "--scan-to",
        type=str,
        default="auto",
        help="'auto' to scan until the id space is exhausted, or an integer appid ceiling",
    )
    parser.add_argument(
        "--scan-from",
        type=int,
        default=None,
        help="optional id to start scanning from (default: last checkpoint + 1)",
    )
    args = parser.parse_args()

    scan_to: Optional[int] = None if args.scan_to == "auto" else int(args.scan_to)

    client = PicsClient()
    db = SessionLocal()
    exit_code = 0
    try:
        client.connect()
        result = run_bootstrap_scan(client, db, scan_to=scan_to, scan_from=args.scan_from)
        print(
            f"bootstrap scan finished: status={result.status} scanned_to={result.scanned_to} "
            f"processed={result.processed} failed={result.failed} "
            f"successful_requests={result.successful_requests} failed_requests={result.failed_requests}"
        )
        if result.last_error:
            print(f"last_error: {result.last_error}")
        exit_code = 0 if result.status in ("completed",) else 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"bootstrap scan error: {exc}")
        exit_code = 1
    finally:
        client.close()
        db.close()

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
