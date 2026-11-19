"""
Anonymous Steam PICS client.

Thin wrapper around the ValvePython Steam client (steam[client]==1.4.4) that
authenticates anonymously and talks to the Steam Product Information Client
Service (PICS).

No Steam Web API key, no Steam account credentials, no user login — the same
anonymous approach used by the open-source reference implementation:

    https://github.com/Austrum-lab/steam-appdb/blob/master/dump_applist.py

Flow (kept close to the reference implementation):
    anonymous_login() -> get_product_info(apps=[...]) -> {appid: {name, type}}

This module intentionally does NOT perform the id-space bootstrap scan and does
NOT write to the database yet — it returns normalized products / change info so
the sync service can persist them (later phases).

Transport handling: retries with exponential backoff, polite batch pauses,
request counters and structured logging. No credentials ever end up in logs.
"""

import logging
import time
from typing import Any, Callable, Optional

from steam.client import SteamClient
from steam.enums import EResult

from app.config import (
    STEAM_PICS_ANONYMOUS_LOGIN_ATTEMPTS,
    STEAM_PICS_BATCH_SIZE,
    STEAM_PICS_BATCH_PAUSE_SECONDS,
    STEAM_PICS_RETRY_BASE_SECONDS,
    STEAM_PICS_RETRY_MAX_SECONDS,
    STEAM_PICS_REQUEST_ATTEMPTS,
)

logger = logging.getLogger(__name__)


class PicsAuthError(RuntimeError):
    """Anonymous PICS login failed after all configured attempts."""


class PicsRequestError(RuntimeError):
    """A PICS request (login retries aside) failed after all retry attempts."""


class PicsClient:
    """Anonymous PICS client with retries, batching and polite pacing."""

    def __init__(
        self,
        client: Optional[SteamClient] = None,
        *,
        batch_size: int = STEAM_PICS_BATCH_SIZE,
        batch_pause_seconds: float = STEAM_PICS_BATCH_PAUSE_SECONDS,
        login_attempts: int = STEAM_PICS_ANONYMOUS_LOGIN_ATTEMPTS,
        retry_base_seconds: float = STEAM_PICS_RETRY_BASE_SECONDS,
        retry_max_seconds: float = STEAM_PICS_RETRY_MAX_SECONDS,
        request_attempts: int = STEAM_PICS_REQUEST_ATTEMPTS,
    ) -> None:
        # Injectable for tests; owns a real client when omitted.
        self._client = client
        self._owns_client = client is None
        self._batch_size = batch_size
        self._batch_pause_seconds = batch_pause_seconds
        self._login_attempts = login_attempts
        self._retry_base_seconds = retry_base_seconds
        self._retry_max_seconds = retry_max_seconds
        self._request_attempts = request_attempts

        self.successful_requests = 0
        self.failed_requests = 0
        self.last_login_error: Optional[str] = None

    # ------------------------------------------------------------------ access

    @property
    def client(self) -> SteamClient:
        if self._client is None:
            raise RuntimeError("PicsClient is not connected — call connect() first")
        return self._client

    # -------------------------------------------------------------------- auth

    def connect(self) -> None:
        """Anonymous login to Steam PICS with retries and exponential backoff."""
        if self._client is None:
            self._client = SteamClient()

        result = None
        last_error: Optional[Exception] = None

        for attempt in range(1, self._login_attempts + 1):
            try:
                result = self._client.anonymous_login()
                break
            except Exception as exc:  # transport/login errors must be retried
                last_error = exc
                self.failed_requests += 1
                logger.warning(
                    "Anonymous PICS login attempt %d/%d failed: %s",
                    attempt,
                    self._login_attempts,
                    exc,
                )
                if attempt < self._login_attempts:
                    delay = min(
                        self._retry_base_seconds * (2 ** (attempt - 1)),
                        self._retry_max_seconds,
                    )
                    time.sleep(delay)

        if result != EResult.OK:
            self.last_login_error = str(last_error) if last_error is not None else "unknown error"
            raise PicsAuthError(
                f"Anonymous PICS login failed after {self._login_attempts} attempt(s): {self.last_login_error}"
            )

        self.successful_requests += 1
        self.last_login_error = None
        logger.info("Anonymous PICS login succeeded")

    # ------------------------------------------------------------- product info

    def get_product_info(self, appids: list[int]) -> dict[int, dict]:
        """
        Fetch normalized product info for the given appids, in batches.

        Returns:
            {appid: {"name": str, "type": str}} — entries without a name are skipped.
        """
        ids: list[int] = []
        for appid in appids or []:
            try:
                value = int(appid)
            except (ValueError, TypeError):
                continue
            if value:
                ids.append(value)

        products: dict[int, dict] = {}
        for start in range(0, len(ids), self._batch_size):
            batch = ids[start : start + self._batch_size]
            info = self._get_product_info_with_retry(batch)
            products.update(info)
            if batch:
                time.sleep(self._batch_pause_seconds)
        return products

    def _get_product_info_with_retry(self, batch: list[int]) -> dict[int, dict]:
        last_error: Optional[Exception] = None
        for attempt in range(1, self._request_attempts + 1):
            try:
                data: Any = self._client.get_product_info(apps=batch) or {}
                apps_map = data.get("apps") or {} if isinstance(data, dict) else {}
                products = self._normalize_batch(apps_map)
                self.successful_requests += 1
                return products
            except Exception as exc:
                last_error = exc
                self.failed_requests += 1
                logger.warning(
                    "PICS get_product_info failed for batch %s (attempt %d/%d): %s",
                    batch,
                    attempt,
                    self._request_attempts,
                    exc,
                )
                if attempt < self._request_attempts:
                    delay = min(
                        self._retry_base_seconds * (2 ** (attempt - 1)),
                        self._retry_max_seconds,
                    )
                    time.sleep(delay)
        raise PicsRequestError(
            f"PICS get_product_info failed after {self._request_attempts} attempt(s) for batch {batch}: {last_error}"
        )

    @staticmethod
    def _normalize_batch(apps_map: Optional[dict]) -> dict[int, dict]:
        products: dict[int, dict] = {}
        for appid, entry in (apps_map or {}).items():
            product = PicsClient._normalize_product(entry)
            if product is None:
                continue
            products[int(appid)] = product
        return products

    @staticmethod
    def _normalize_product(entry: Optional[dict]) -> Optional[dict]:
        if not isinstance(entry, dict):
            return None
        common = entry.get("common") or {}
        name = common.get("name")
        if not name:
            return None
        return {"name": str(name), "type": str(common.get("type") or "unknown").lower()}

    # --------------------------------------------------------------- changes

    def get_changes_since(
        self,
        change_number: int,
        *,
        app_changes: bool = True,
        package_changes: bool = False,
    ) -> Any:
        """Fetch product changes since a PICS change number."""
        return self._call_with_retry(
            lambda: self._client.get_changes_since(
                change_number, app_changes=app_changes, package_changes=package_changes
            )
        )

    def _call_with_retry(self, fn: Callable[[], Any]) -> Any:
        last_error: Optional[Exception] = None
        for attempt in range(1, self._request_attempts + 1):
            try:
                result = fn()
                self.successful_requests += 1
                return result
            except Exception as exc:
                last_error = exc
                self.failed_requests += 1
                logger.warning(
                    "PICS request failed (attempt %d/%d): %s", attempt, self._request_attempts, exc
                )
                if attempt < self._request_attempts:
                    delay = min(
                        self._retry_base_seconds * (2 ** (attempt - 1)),
                        self._retry_max_seconds,
                    )
                    time.sleep(delay)
        raise PicsRequestError(f"PICS request failed after {self._request_attempts} attempt(s): {last_error}")

    # ------------------------------------------------------------------ utils

    def close(self) -> None:
        """Logout/shutdown the underlying Steam client session."""
        client = self._client
        if client is not None:
            try:
                client.logout()
            except Exception:
                logger.exception("Error during PICS client logout")
        self._client = None

    def __enter__(self) -> "PicsClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
