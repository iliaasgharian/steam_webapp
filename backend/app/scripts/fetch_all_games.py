"""
One-time full sync: fetch every game on Steam via the API and store it in
the database.

Run with:
    python -m app.scripts.fetch_all_games

This walks the full Steam app list, pulls details for each appid in batches
(respecting Steam's rate limits) and upserts every game into the catalog.
"""
from app.database import SessionLocal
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
        print(f"Steam app list returned {len(app_list)} entries — fetching details for all of them")

        processed = 0
        skipped = 0
        for i in range(0, len(app_list), client.DETAILS_BATCH_SIZE):
            batch = app_list[i : i + client.DETAILS_BATCH_SIZE]
            details_by_appid = client.get_app_details([app["appid"] for app in batch])
            for app in batch:
                details = details_by_appid.get(app["appid"])
                if details is None:
                    skipped += 1
                    print(f"  No details returned for {app['name']} (appid {app['appid']}) — skipping")
                    continue
                game = upsert_game(db, app["appid"], details)
                if game is not None:
                    processed += 1
            done = min(i + client.DETAILS_BATCH_SIZE, len(app_list))
            print(f"Progress: {done}/{len(app_list)} appids processed")

        print(f"Fetch complete. Stored/updated {processed} game(s); skipped {skipped} without details.")
    finally:
        db.close()
        client.close()


if __name__ == "__main__":
    main()
