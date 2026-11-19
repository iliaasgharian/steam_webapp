"""
Incremental sync: fetch details for Steam apps that are not in the database
yet and insert them as new games.

Intended to run periodically (e.g. from a scheduler or cron) once the backend
is up — new Steam releases then get picked up without a full re-fetch.

Run with:
    python -m app.scripts.update_new_games
"""
from app.database import SessionLocal
from app.models.game import Game
from app.services.game_service import upsert_game
from app.services.steam_client import SteamClient


def main() -> None:
    client = SteamClient()
    db = SessionLocal()
    try:
        try:
            app_list = client.get_app_list()
        except Exception as exc:
            print(f"Failed to fetch the Steam app list: {exc}")
            print("Hint: the Steam app-list endpoint requires a Web API key — set the STEAM_API_KEY environment variable (see https://steamcommunity.com/dev/apikey).")
            raise
        known_appids = {appid for (appid,) in db.query(Game.appid).all() if appid is not None}
        new_apps = [app for app in app_list if app["appid"] not in known_appids]
        print(f"{len(new_apps)} new app(s) not yet in the database")

        fetched_new = 0
        for i in range(0, len(new_apps), client.DETAILS_BATCH_SIZE):
            batch = new_apps[i : i + client.DETAILS_BATCH_SIZE]
            details_by_appid = client.get_app_details([app["appid"] for app in batch])
            for app in batch:
                details = details_by_appid.get(app["appid"])
                if details is None:
                    continue
                game = upsert_game(db, app["appid"], details)
                if game is not None:
                    fetched_new += 1

        print(f"Update complete. Fetched and inserted {fetched_new} new game(s).")
    finally:
        db.close()
        client.close()


if __name__ == "__main__":
    main()
