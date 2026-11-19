"""
Client for the Steam Web API endpoints used to populate and refresh the
games catalog (URLs configured in app/config.py).

Endpoints:
    - IStoreService/GetAppList/v1                     -> every appid + name on Steam
    - store.steampowered.com/api/appdetails           -> full metadata per appid
    - ISteamUserStats/GetNumberOfCurrentPlayers/v1 -> live player count

Steam expects clients to pace requests, so every API call is followed by the
configured delay (app.config.REQUEST_DELAY_SECONDS).
"""

import time
from typing import Optional

import requests

from app.config import (
    REQUEST_DELAY_SECONDS,
    STEAM_API_KEY,
    STEAM_APPDETAILS_URL,
    STEAM_APPLIST_URL,
    STEAM_CURRENT_PLAYERS_URL,
)


class SteamClient:
    """Small wrapper around the Steam endpoints we need."""

    # Scripts chunk the app list into groups of this size for progress
    # reporting; details are fetched one appid at a time regardless.
    DETAILS_BATCH_SIZE = 100

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()

    # ------------------------------------------------------------------ app list

    def get_app_list(self) -> list[dict]:
        """
        Fetch the full Steam app list: every appid currently known to the
        store, with its display name.

        Returns:
            [{"appid": int, "name": str}, ...]
        """
        params = {"key": STEAM_API_KEY} if STEAM_API_KEY else None
        response = self.session.get(STEAM_APPLIST_URL, params=params, timeout=60)
        response.raise_for_status()
        payload = response.json().get("response") or {}
        apps = payload.get("apps") if isinstance(payload, dict) else payload
        apps = apps or []
        result: list[dict] = []
        for app in apps:
            if isinstance(app, dict):
                appid = int(app.get("appid") or app.get("id") or 0)
                name = app.get("name") or f"Steam App {appid}"
            else:
                appid = int(app)
                name = f"Steam App {appid}"
            result.append({"appid": appid, "name": name})
        return result

    # ----------------------------------------------------------------- app details

    def get_app_details(self, appids: list[int]) -> dict[int, dict]:
        """
        Fetch full store details for a list of appids.

        The store API accepts a single appid per request (comma-separated
        batches are rejected with a 400), so each appid is fetched on its own
        and we pace requests ourselves.

        Returns:
            {appid: details_dict} — only appids that resolved successfully
            (entry success flag set) are present in the result.
        """
        found: dict[int, dict] = {}
        for appid in appids:
            params = {"appids": appid, "cc": "us", "l": "en"}
            try:
                response = self.session.get(STEAM_APPDETAILS_URL, params=params, timeout=30)
                response.raise_for_status()
                data = response.json().get("data") or {}
                entry = data.get(str(appid)) or data.get(appid) or {}
                if isinstance(entry, dict) and entry.get("success"):
                    found[appid] = entry.get("data") or {}
            except requests.RequestException:
                # Skip appids the API didn't like instead of killing the run.
                continue
            self._throttle()
        return found

    # -------------------------------------------------------------- player counts

    def get_current_player_count(self, appid: int) -> Optional[int]:
        """Current player count for an app, or None if unavailable."""
        response = self.session.get(STEAM_CURRENT_PLAYERS_URL, params={"appid": appid}, timeout=12)
        response.raise_for_status()
        payload = response.json().get("response") or {}
        if payload.get("result") == 1 and payload.get("player_count") is not None:
            return int(payload["player_count"])
        return None

    # -------------------------------------------------------------------- utils

    def close(self) -> None:
        """Close the underlying requests session (mainly used by scripts)."""
        self.session.close()

    def _throttle(self) -> None:
        time.sleep(REQUEST_DELAY_SECONDS)
