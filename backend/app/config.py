"""
Central place for project settings.
Kept simple for now — can be swapped for pydantic-settings/.env later.
"""

import os

DATABASE_FILE = "steam_games.db"

# Steam API
# NOTE: the app-list endpoint lives on the IStoreService interface; the old
# ISteamApps/GetAppList/v2 path no longer exists. The app-details endpoint is
# served unauthenticated from the store API, but the app list requires a
# Steam Web API key (see https://steamcommunity.com/dev/apikey).
STEAM_API_KEY = os.getenv("STEAM_API_KEY", "")
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_APPLIST_URL = "https://api.steampowered.com/IStoreService/GetAppList/v1/"
STEAM_CURRENT_PLAYERS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"

# Be conservative with request pacing to avoid Steam's rate limits.
REQUEST_DELAY_SECONDS = 1.5

# Auth (placeholders — replace with real secrets via environment variables)
JWT_SECRET_KEY = "CHANGE_ME_BEFORE_PRODUCTION"
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 1 day

# Background job intervals (see app/services/scheduler_service.py)
SNAPSHOT_INTERVAL_MINUTES = 15  # how often player counts + prices are recorded
NEW_GAME_SYNC_INTERVAL_HOURS = 6  # how often new Steam games get fetched/inserted

# Anonymous Steam PICS (Product Information Client Service) collector.
# Reuses the keyless collection approach from
# https://github.com/Austrum-lab/steam-appdb/blob/master/dump_applist.py
# (anonymous login -> batched product info probes / change tracking).
STEAM_PICS_BATCH_SIZE = 5000              # appids per PICS product-info request
STEAM_PICS_BATCH_PAUSE_SECONDS = 0.5    # politeness pause between batches
STEAM_PICS_CHECKPOINT_APPIDS = 100_000   # checkpoint cadence while scanning the id space
STEAM_PICS_SCAN_HARD_CEILING = 100_000_000  # safety backstop for auto scans
STEAM_PICS_AUTO_STOP_EMPTY_CHECKPOINTS = 2  # stop after N empty checkpoints (end of id space)
STEAM_PICS_ANONYMOUS_LOGIN_ATTEMPTS = 5  # login attempts before giving up
STEAM_PICS_LOGIN_RETRY_BASE_SECONDS = 5.0  # login backoff base (Steam throttles anonymous logons per IP)
STEAM_PICS_LOGIN_RETRY_MAX_SECONDS = 60.0  # login backoff cap (longer window than request retries)
STEAM_PICS_RETRY_BASE_SECONDS = 2.0     # exponential backoff base for request retries
STEAM_PICS_RETRY_MAX_SECONDS = 30.0     # exponential backoff cap for request retries
STEAM_PICS_REQUEST_ATTEMPTS = 4         # attempts (login / product info / changes) before failing

# Background job intervals for the Anonymous Steam PICS sync (see
# app/services/scheduler_service.py)
STEAM_PICS_SYNC_INTERVAL_HOURS = 2  # how often the PICS incremental sync runs (default)
