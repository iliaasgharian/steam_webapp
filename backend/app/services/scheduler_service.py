"""
Background job scheduler that keeps the games database fresh while the
backend is running.

Jobs:
    - record_snapshots: every SNAPSHOT_INTERVAL_MINUTES, fetch current player
      counts + prices for every known game and store history
      (app.scripts.record_snapshots).
    - update_new_games: every NEW_GAME_SYNC_INTERVAL_HOURS, fetch details for
      Steam apps that are not in the database yet and insert them
      (app.scripts.update_new_games).

The jobs call the existing sync scripts, so both share one code path.

Run standalone (e.g. outside FastAPI / for debugging) with:
    python -m app.services.scheduler
"""

import time

from apscheduler.schedulers.background import BackgroundScheduler

from app.config import NEW_GAME_SYNC_INTERVAL_HOURS, SNAPSHOT_INTERVAL_MINUTES
from app.scripts import record_snapshots, update_new_games


scheduler = BackgroundScheduler()


def _record_snapshots_job():
    record_snapshots.main()


def _update_new_games_job():
    update_new_games.main()


def start() -> None:
    """Register and start all background sync jobs."""
    scheduler.add_job(
        _record_snapshots_job,
        trigger="interval",
        minutes=SNAPSHOT_INTERVAL_MINUTES,
        id="record-snapshots",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _update_new_games_job,
        trigger="interval",
        hours=NEW_GAME_SYNC_INTERVAL_HOURS,
        id="update-new-games",
        replace_existing=True,
        max_instances=1,
    )
    if not scheduler.running:
        scheduler.start()


def stop() -> None:
    """Stop the background scheduler."""
    if scheduler.running:
        scheduler.shutdown(wait=False)


def run_forever() -> None:
    """Entry point for running the scheduler standalone."""
    start()
    print("Background scheduler started (snapshot + new-game sync jobs). Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        stop()
        print("Background scheduler stopped.")


if __name__ == "__main__":
    run_forever()
