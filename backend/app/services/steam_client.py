"""
Client for the Steam Web API endpoints used to populate and refresh the
games catalog (URLs configured in app/config.py).

Endpoints:
    - IStoreService/GetAppList/v1                     -> every appid + name on Steam (paginated)
    - store.steampowered.com/api/appdetails           -> full metadata per appid, per country code
    - ISteamUserStats/GetNumberOfCurrentPlayers/v1 -> live player count

Transport policy:
    - Every request goes through _request_json(): exponential backoff with
      jitter, honors `Retry-After` on 429, retries 429/5xx/timeouts/malformed
      bodies, and does NOT retry other 4xx responses (they are permanent for
      the given URL/params).
    - Every appdetails probe is paced with REQUEST_DELAY_SECONDS so large
      catalog passes stay inside Steam's rate limits.
    - Per-appid probes return a structured AppDetailsOutcome so callers can
      distinguish "no store page" (permanent) from "request failed"
      (retryable on the next cycle) instead of collapsing both into None.
"""

import logging
import random
import time
from enum import Enum
from typing import Any, Optional

import requests

from app.config import (
    REQUEST_DELAY_SECONDS,
    STEAM_API_KEY,
    STEAM_APPDETAILS_URL,
    STEAM_APPLIST_URL,
    STEAM_CURRENT_PLAYERS_URL,
    STEAM_HTTP_BACKOFF_BASE_SECONDS,
    STEAM_HTTP_BACKOFF_MAX_SECONDS,
    STEAM_HTTP_MAX_ATTEMPTS,
    STEAM_HTTP_RETRY_AFTER_CAP_SECONDS,
)

logger = logging.getLogger(__name__)


class AppDetailsOutcome(Enum):
    """Classification of a single store appdetails probe."""

    FOUND = "found"                      # success: true — details dict returned
    NOT_AVAILABLE = "not_available"      # success: false — no store page for this appid/cc
    TRANSIENT_ERROR = "transient_error"  # HTTP/transport/parse failure after retries


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Seconds from a Retry-After header. HTTP-date form falls back to backoff."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


class SteamClient:
    """Small wrapper around the Steam endpoints we need."""

    # Scripts chunk the app list into groups of this size for progress
    # reporting; details are fetched one appid at a time regardless.
    DETAILS_BATCH_SIZE = 100

    # One page of IStoreService/GetAppList (its documented maximum).
    APP_LIST_PAGE_SIZE = 50000

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()

    # ---------------------------------------------------------------- transport

    def _request_json(
        self,
        url: str,
        *,
        params: Optional[dict] = None,
        timeout: float = 30,
    ) -> Optional[Any]:
        """GET ``url`` and return parsed JSON, retrying transient failures.

        Returns ``None`` when the request never resolved to JSON: a
        non-retryable 4xx, or retries exhausted (network error, 429, 5xx,
        malformed body). Never raises for HTTP transport problems — callers
        classify the ``None`` as a transient error.
        """
        backoff = STEAM_HTTP_BACKOFF_BASE_SECONDS
        for attempt in range(1, STEAM_HTTP_MAX_ATTEMPTS + 1):
            retry_after: Optional[float] = None
            try:
                response = self.session.get(url, params=params, timeout=timeout)
                status = response.status_code
                if status == 429 or status >= 500:
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                    logger.warning(
                        "Steam endpoint returned HTTP %s (attempt %d/%d): %s",
                        status, attempt, STEAM_HTTP_MAX_ATTEMPTS, url,
                    )
                elif 400 <= status < 500:
                    logger.warning(
                        "Steam endpoint returned non-retryable HTTP %s: %s", status, url,
                    )
                    return None
                else:
                    try:
                        return response.json()
                    except ValueError:
                        logger.warning(
                            "Steam endpoint returned malformed JSON (attempt %d/%d): %s",
                            attempt, STEAM_HTTP_MAX_ATTEMPTS, url,
                        )
            except requests.RequestException as exc:
                logger.warning(
                    "Steam request failed with %s (attempt %d/%d): %s",
                    type(exc).__name__, attempt, STEAM_HTTP_MAX_ATTEMPTS, url,
                )

            if attempt >= STEAM_HTTP_MAX_ATTEMPTS:
                break

            if retry_after is not None:
                delay = min(retry_after, STEAM_HTTP_RETRY_AFTER_CAP_SECONDS)
            else:
                delay = backoff * (2 ** (attempt - 1)) * random.uniform(0.8, 1.2)
                delay = min(delay, STEAM_HTTP_BACKOFF_MAX_SECONDS)
            time.sleep(delay)
            backoff = min(backoff * 2, STEAM_HTTP_BACKOFF_MAX_SECONDS)
        return None

    def throttle(self) -> None:
        """Pace calls to the store API (Steam rate-limits aggressive clients)."""
        time.sleep(REQUEST_DELAY_SECONDS)

    # ------------------------------------------------------------------ app list

    def get_app_list(self, max_count: Optional[int] = None) -> list[dict]:
        """
        Fetch the FULL Steam app list, following pagination.

        IStoreService/GetAppList returns at most ``maxcount`` entries per
        call; further pages are requested with ``last_appid`` set to the
        highest appid seen so far. Raises if any page fails, so callers never
        mistake a truncated list for the complete catalog.

        Returns:
            [{"appid": int, "name": str}, ...]  (deduplicated by appid)
        """
        page_size = max_count or self.APP_LIST_PAGE_SIZE
        seen: dict[int, dict] = {}
        last_appid = 0

        while True:
            params: dict[str, Any] = {"maxcount": page_size}
            if STEAM_API_KEY:
                params["key"] = STEAM_API_KEY
            if last_appid:
                params["last_appid"] = last_appid

            payload = self._request_json(STEAM_APPLIST_URL, params=params, timeout=60)
            if payload is None:
                if not seen:
                    raise RuntimeError(
                        "Failed to fetch the Steam app list (see log for details)"
                    )
                # A later page failed: refusing to return a silently
                # truncated catalog is safer than caching half the list.
                raise RuntimeError(
                    f"Steam app list pagination failed after {len(seen)} entries "
                    f"(last_appid={last_appid}); not returning a truncated list"
                )

            response_payload = payload.get("response") if isinstance(payload, dict) else None
            if isinstance(response_payload, dict):
                apps = response_payload.get("apps")
                have_more = response_payload.get("have_more")
            else:
                apps = payload if isinstance(payload, list) else None
                have_more = None
            apps = apps or []
            if not apps:
                break

            page_max = last_appid
            for app in apps:
                if isinstance(app, dict):
                    appid = int(app.get("appid") or app.get("id") or 0)
                    name = app.get("name") or f"Steam App {appid}"
                else:
                    appid = int(app)
                    name = f"Steam App {appid}"
                if appid <= 0:
                    continue
                seen.setdefault(appid, {"appid": appid, "name": name})
                page_max = max(page_max, appid)

            if have_more is False:
                break
            if page_max <= last_appid:
                break  # no progress — defensive stop against a repeating page
            if len(apps) < page_size and have_more is not True:
                break
            last_appid = page_max
            self.throttle()

        return list(seen.values())

    # ----------------------------------------------------------------- app details

    def fetch_app_details(
        self, appid: int, cc: str = "us"
    ) -> tuple[AppDetailsOutcome, Optional[dict]]:
        """
        Probe the store API for one appid in one country and classify the result.

        Returns ``(FOUND, data_dict)`` when the store has a page,
        ``(NOT_AVAILABLE, None)`` when Steam answers ``success: false``
        (no store page for this appid/cc — permanent for now), or
        ``(TRANSIENT_ERROR, None)`` when the request failed after retries.
        Always paces itself with REQUEST_DELAY_SECONDS.
        """
        params = {"appids": appid, "cc": cc, "l": "en"}
        try:
            payload = self._request_json(STEAM_APPDETAILS_URL, params=params, timeout=30)
        finally:
            self.throttle()

        if not isinstance(payload, dict):
            return AppDetailsOutcome.TRANSIENT_ERROR, None

        entry = payload.get(str(appid)) if str(appid) in payload else payload.get(appid)
        if not isinstance(entry, dict) or "success" not in entry:
            # Unexpected shape — treat as transient rather than "no such app".
            return AppDetailsOutcome.TRANSIENT_ERROR, None
        if not entry.get("success"):
            return AppDetailsOutcome.NOT_AVAILABLE, None
        return AppDetailsOutcome.FOUND, entry.get("data") or {}

    def get_app_details(
        self, appids: list[int], cc: str = "us"
    ) -> dict[int, dict]:
        """
        Fetch full store details for a list of appids (convenience wrapper).

        The store API accepts a single appid per request (comma-separated
        batches are rejected with a 400), so each appid is fetched on its own
        and we pace requests ourselves.

        Returns:
            {appid: details_dict} — only appids that resolved with FOUND
            are present (transient failures and store-missing appids are
            skipped, matching the historical behavior).
        """
        found: dict[int, dict] = {}
        for appid in appids:
            outcome, details = self.fetch_app_details(appid, cc=cc)
            if outcome is AppDetailsOutcome.FOUND and details is not None:
                found[appid] = details
        return found

    # -------------------------------------------------------------- player counts

    def get_current_player_count(self, appid: int) -> Optional[int]:
        """
        Current player count for an app, or None when unavailable.

        Returns None (never raises) for HTTP failures after retries and for
        responses whose ``result`` is not OK — callers treat both as "skip".
        """
        payload = self._request_json(
            STEAM_CURRENT_PLAYERS_URL, params={"appid": appid}, timeout=12
        )
        if not isinstance(payload, dict):
            return None
        response_payload = payload.get("response") or {}
        if response_payload.get("result") == 1 and response_payload.get("player_count") is not None:
            return int(response_payload["player_count"])
        return None

    # -------------------------------------------------------------------- utils

    def close(self) -> None:
        """Close the underlying requests session (mainly used by scripts)."""
        self.session.close()
