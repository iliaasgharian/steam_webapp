"""
Incremental sync: fetch details for Steam apps that are not in the database
yet and insert them as new games.

Intended to run periodically (e.g. from a scheduler or cron) once the backend
is up — new Steam releases then get picked up without a full re-fetch.

Run with:
    python -m app.scripts.update_new_games

Store-miss handling:
    Appids whose appdetails probe answers ``success: false`` have no store
    page (hardware, promotional appids, etc.). They are remembered in-process
    for STEAM_STORE_MISS_TTL_HOURS so each cycle doesn't re-probe them
    forever. The cache lives in the scheduler process; a restart re-learns it
    cheaply. Transient errors (timeouts, 429, 5xx) are NOT cached — they are
    retried on the next cycle.
"""

from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app.config import STEAM_STORE_MISS_TTL_HOURS
from app.database import SessionLocal
from app.models.game import Game
from app.services.game_service import upsert_game
from app.services.steam_client import AppDetailsOutcome, SteamClient

# appid -> UTC timestamp of the last "no store page" probe (process-local).
_store_misses: dict[int, datetime] = {}
_MISS_TTL = timedelta(hours=STEAM_STORE_MISS_TTL_HOURS)


def _is_recent_miss(appid: int, now: Optional[datetime] = None) -> bool:
    """True when this appid was probed as store-missing within the TTL."""
    ts = _store_misses.get(appid)
    if ts is None:
        return False
    return (now or datetime.utcnow()) - ts < _MISS_TTL


def _remember_miss(appid: int) -> None:
    _store_misses[appid] = datetime.utcnow()


def _forget_miss(appid: int) -> None:
    _store_misses.pop(appid, None)


def main(client: Optional[SteamClient] = None, db: Optional[Session] = None) -> dict:
    """One incremental pass. Returns a stats dict (printed for the operator)."""
    owns_client = client is None
    owns_db = db is None
    client = client or SteamClient()
    db = db or SessionLocal()

    stats = {
        "listed": 0,
        "new_candidates": 0,
        "inserted": 0,
        "store_missing": 0,
        "transient": 0,
    }

    try:
        try:
            app_list = client.get_app_list()
        except Exception as exc:
            print(f"Failed to fetch the Steam app list: {exc}")
            print(
                "Hint: the Steam app-list endpoint requires a Web API key — "
                "set the STEAM_API_KEY environment variable "
                "(see https://steamcommunity.com/dev/apikey)."
            )
            raise

        stats["listed"] = len(app_list)
        known_appids = {
            appid for (appid,) in db.query(Game.appid).all() if appid is not None
        }
        now = datetime.utcnow()
        new_apps = [
            app
            for app in app_list
            if app["appid"] not in known_appids and not _is_recent_miss(app["appid"], now)
        ]
        stats["new_candidates"] = len(new_apps)
        print(f"{len(new_apps)} new app(s) not yet in the database")

        for i, app in enumerate(new_apps, 1):
            appid = app["appid"]
            outcome, details = client.fetch_app_details(appid)
            if outcome is AppDetailsOutcome.FOUND and details is not None:
                game = upsert_game(db, appid, details)
                _forget_miss(appid)
                if game is not None:
                    stats["inserted"] += 1
            elif outcome is AppDetailsOutcome.NOT_AVAILABLE:
                _remember_miss(appid)
                stats["store_missing"] += 1
            else:
                # Transient failure: do NOT cache, retry on the next cycle.
                stats["transient"] += 1
            if i % 100 == 0:
                print(f"  probed {i}/{len(new_apps)} appid(s)...")

        print(
            f"Update complete. Inserted {stats['inserted']} new game(s); "
            f"{stats['store_missing']} store-missing, {stats['transient']} transient."
        )
        return stats
    finally:
        if owns_db:
            db.close()
        if owns_client:
            client.close()


if __name__ == "__main__":
    main()
