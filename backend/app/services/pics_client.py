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
import random
import time
from typing import Any, Callable, Optional

from steam.client import SteamClient
from steam.enums import EResult

from app.config import (
    STEAM_PICS_ANONYMOUS_LOGIN_ATTEMPTS,
    STEAM_PICS_BATCH_SIZE,
    STEAM_PICS_BATCH_PAUSE_SECONDS,
    STEAM_PICS_LOGIN_RETRY_BASE_SECONDS,
    STEAM_PICS_LOGIN_RETRY_MAX_SECONDS,
    STEAM_PICS_RETRY_BASE_SECONDS,
    STEAM_PICS_RETRY_MAX_SECONDS,
    STEAM_PICS_REQUEST_ATTEMPTS,
)

logger = logging.getLogger(__name__)

LOGIN_STAGE_CM_CONNECTION = "cm_connection"
LOGIN_STAGE_SECURE_CHANNEL = "secure_channel"
LOGIN_STAGE_ANONYMOUS_AUTH = "anonymous_auth"
LOGIN_STAGE_UNKNOWN = "unknown"

LOGIN_BACKOFF_JITTER = 0.2  # ±20% jitter on login backoff delays


def _connection_snapshot(client: Any) -> dict[str, Any]:
    """Capture connection state safe for logging (never secrets)."""
    cm_servers = getattr(client, "cm_servers", None)
    try:
        cm_server_count: Optional[int] = len(cm_servers) if cm_servers is not None else 0
    except Exception:  # noqa: BLE001 - diagnostic only
        cm_server_count = None
    return {
        "connected": bool(getattr(client, "connected", False)),
        "channel_secured": bool(getattr(client, "channel_secured", False)),
        "logged_on": bool(getattr(client, "logged_on", False)),
        "connecting": bool(getattr(client, "_connecting", False)),
        "server": getattr(client, "current_server_addr", None),
        "cm_servers": cm_server_count,
    }


def _format_connection(snapshot: dict[str, Any]) -> str:
    return (
        f"connected={snapshot['connected']}, "
        f"channel_secured={snapshot['channel_secured']}, "
        f"logged_on={snapshot['logged_on']}, "
        f"connecting={snapshot['connecting']}, "
        f"server={snapshot['server']!r}, "
        f"cm_servers={snapshot['cm_servers']}"
    )


def _format_login_result(result: Any) -> str:
    if result is None:
        return "None"
    try:
        return f"{result.name} ({int(result)})"
    except Exception:  # noqa: BLE001 - unknown/non-enum value
        return repr(result)


def _login_backoff_delay(attempt: int, base: float, cap: float) -> float:
    """Exponential backoff with ±jitter for login retries.

    Login retries use a longer, jittered schedule than request retries:
    Steam throttles anonymous logons per IP, so a short un-jittered burst
    tends to stay inside (and sustain) a single throttle window.
    """
    delay = min(base * (2 ** (attempt - 1)), cap)
    jittered = delay * random.uniform(1.0 - LOGIN_BACKOFF_JITTER, 1.0 + LOGIN_BACKOFF_JITTER)
    return min(jittered, cap)


def _classify_login_failure(
    pre_state: dict[str, Any],
    post_state: dict[str, Any],
    result: Any,
    exc: Optional[BaseException],
) -> str:
    """Classify where an anonymous login failure occurred.

    ``anonymous_login()`` returns an ``EResult`` for most failures and only
    raises for transport/protocol errors, so both paths are classified.
    """
    if exc is not None:
        frame_names: list[str] = []
        tb = getattr(exc, "__traceback__", None)
        while tb is not None:
            frame_names.append(tb.tb_frame.f_code.co_name)
            tb = tb.tb_next
        if any(name in {"connect", "_recv_messages"} for name in frame_names):
            return LOGIN_STAGE_CM_CONNECTION
        if any(name in {"wait_event", "_pre_login"} for name in frame_names):
            return LOGIN_STAGE_SECURE_CHANNEL
        if any(name in {"wait_msg", "send", "anonymous_login"} for name in frame_names):
            return LOGIN_STAGE_ANONYMOUS_AUTH
        return LOGIN_STAGE_UNKNOWN

    if result is None:
        return LOGIN_STAGE_UNKNOWN
    if result == EResult.TryAnotherCM:
        # _pre_login() returns TryAnotherCM when the secure channel handshake
        # does not complete within its timeout.
        return LOGIN_STAGE_SECURE_CHANNEL
    if result == EResult.Fail:
        # With retry=0, CMClient.connect() either succeeds or raises, so a
        # Fail result means the logon stage produced no usable reply (30s
        # wait_msg timeout or an explicit Fail) AFTER the CM connection and
        # secure channel succeeded. Only a client that never dialed a CM
        # failed at connect time. pre_state.connected is False at the start
        # of every attempt by construction (the previous failure
        # disconnected), so it is not evidence of a connect failure here.
        if not post_state.get("server"):
            return LOGIN_STAGE_CM_CONNECTION
        return LOGIN_STAGE_ANONYMOUS_AUTH
    # Any other server-provided result is an anonymous-authentication outcome.
    return LOGIN_STAGE_ANONYMOUS_AUTH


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
        login_retry_base_seconds: float = STEAM_PICS_LOGIN_RETRY_BASE_SECONDS,
        login_retry_max_seconds: float = STEAM_PICS_LOGIN_RETRY_MAX_SECONDS,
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
        self._login_retry_base_seconds = login_retry_base_seconds
        self._login_retry_max_seconds = login_retry_max_seconds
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
        """Anonymous login to Steam PICS with retries and exponential backoff.

        ``anonymous_login()`` returns an ``EResult`` for most failures instead of
        raising. Non-OK results are therefore treated as failed attempts, logged
        with their result code and failure stage, and retried. Between attempts
        the client excludes a CM that stalled at the logon stage (``Fail``) and
        closes any still-open socket, so every retry dials a fresh CM. Login
        backoff is exponential with ±jitter on a longer schedule than request
        retries. The final error preserves the last result code, stage and
        connection status.
        """
        if self._client is None:
            self._client = SteamClient()

        result: Any = None
        last_error: Optional[BaseException] = None
        attempts_made = 0
        last_stage = LOGIN_STAGE_UNKNOWN
        last_connection: dict[str, Any] = _connection_snapshot(self._client)

        for attempt in range(1, self._login_attempts + 1):
            attempts_made = attempt
            pre_state = _connection_snapshot(self._client)
            try:
                result = self._client.anonymous_login()
            except Exception as exc:  # transport/login errors must be retried
                last_error = exc
                self.failed_requests += 1
                post_state = _connection_snapshot(self._client)
                last_stage = _classify_login_failure(pre_state, post_state, None, exc)
                last_connection = post_state
                forced_disconnect = self._force_disconnect(post_state)
                logger.exception(
                    "Anonymous PICS login attempt %d/%d raised %s (stage=%s, "
                    "connection_before=%s, connection_after=%s, "
                    "forced_disconnect=%s)",
                    attempt,
                    self._login_attempts,
                    type(exc).__name__,
                    last_stage,
                    _format_connection(pre_state),
                    _format_connection(post_state),
                    forced_disconnect,
                )
                if attempt < self._login_attempts:
                    time.sleep(
                        _login_backoff_delay(
                            attempt,
                            self._login_retry_base_seconds,
                            self._login_retry_max_seconds,
                        )
                    )
                continue

            if result == EResult.OK:
                break

            # Non-OK EResult: record it and retry like an exception so the real
            # result code is preserved instead of being reported as unknown.
            self.failed_requests += 1
            post_state = _connection_snapshot(self._client)
            last_error = None
            last_stage = _classify_login_failure(pre_state, post_state, result, None)
            last_connection = post_state
            # A Fail reply means this CM stalled at the logon stage: exclude it
            # (mirrors the library's own ServiceUnavailable/TryAnotherCM policy)
            # and close any still-open socket so the next attempt dials fresh.
            marked_bad = False
            if result == EResult.Fail and post_state.get("server"):
                marked_bad = self._mark_cm_bad(post_state["server"])
            forced_disconnect = self._force_disconnect(post_state)
            logger.warning(
                "Anonymous PICS login attempt %d/%d returned %s (stage=%s, "
                "connection_before=%s, connection_after=%s, marked_bad=%s, "
                "forced_disconnect=%s)",
                attempt,
                self._login_attempts,
                _format_login_result(result),
                last_stage,
                _format_connection(pre_state),
                _format_connection(post_state),
                marked_bad,
                forced_disconnect,
            )
            if attempt < self._login_attempts:
                time.sleep(
                    _login_backoff_delay(
                        attempt,
                        self._login_retry_base_seconds,
                        self._login_retry_max_seconds,
                    )
                )

        if result != EResult.OK:
            if last_error is not None:
                error_part = f"{type(last_error).__name__}: {last_error}"
            elif result is None:
                error_part = "no result"
            else:
                error_part = "no exception"
            self.last_login_error = (
                f"stage={last_stage}, result={_format_login_result(result)}, "
                f"attempts={attempts_made}/{self._login_attempts}, "
                f"connection={_format_connection(last_connection)}, "
                f"error={error_part}"
            )
            raise PicsAuthError(
                f"Anonymous PICS login failed after {attempts_made} attempt(s): "
                f"{self.last_login_error}"
            )

        self.successful_requests += 1
        self.last_login_error = None
        logger.info("Anonymous PICS login succeeded")

    # ------------------------------------------------------- login retry helpers

    def _mark_cm_bad(self, server_addr: Any) -> bool:
        """Best-effort: exclude a CM that stalled at the logon stage.

        The library already marks CMs bad for ``ServiceUnavailable`` /
        ``TryAnotherCM``; ``Fail`` replies are not marked there, which allowed
        the next retry to redial the same endpoint.
        """
        cm_servers = getattr(self._client, "cm_servers", None)
        mark_bad = getattr(cm_servers, "mark_bad", None)
        if not callable(mark_bad) or server_addr is None:
            return False
        try:
            mark_bad(server_addr)
        except Exception:  # noqa: BLE001 - rotation is best-effort
            logger.debug("Could not mark CM %r as bad", server_addr, exc_info=True)
            return False
        logger.info("Marked CM %r as bad after logon-stage failure", server_addr)
        return True

    def _force_disconnect(self, snapshot: dict[str, Any]) -> bool:
        """Best-effort: close a still-open socket so the next attempt dials fresh.

        After a logon timeout the CM may keep the connection open; without
        this, ``_pre_login()`` skips ``connect()`` and reuses the same CM.
        """
        if not snapshot.get("connected"):
            return False
        disconnect = getattr(self._client, "disconnect", None)
        if not callable(disconnect):
            return False
        try:
            disconnect()
        except Exception:  # noqa: BLE001 - cleanup is best-effort
            logger.debug("Forced disconnect before login retry failed", exc_info=True)
            return False
        return True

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
