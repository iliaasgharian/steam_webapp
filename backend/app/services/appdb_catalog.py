"""
Keyless games-only catalog from the Austrum-lab/steam-appdb snapshot.

Consumes ONLY ``data/game.json`` (``[{"appid": int, "name": str}, ...]``) from
the upstream repository's raw file endpoint. It never touches the upstream
repo's PICS dumper, workflows, requirements, or any other ``data/*.json``
file (dlc / tool / demo / music / video / ...) — this module has no code path
that could import them.

Safety rules enforced here:
    - The snapshot is fully validated BEFORE anything trusts it: top-level
      JSON must be a list, every entry must carry a positive integer appid
      and a non-empty string name, duplicates are resolved deterministically
      (first occurrence in file order wins), and the result must contain at
      least APPDB_MIN_VALID_ENTRIES valid entries — a truncated or corrupt
      file is rejected with a clear error instead of being imported.
    - Freshness (GitHub commits API for data/game.json) is ADVISORY: it is
      logged, and a warning is emitted when older than APPDB_STALE_AFTER_HOURS.
      A stale or failed freshness check never fails the import.
    - Nothing in this module (or its callers) treats absence of an entry as
      evidence that a game was removed: there is deliberately no removal
      semantics here. Callers only ever ADD appids found upstream.
"""

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

from app.config import (
    APPDB_COMMITS_API_URL,
    APPDB_GAME_JSON_URL,
    APPDB_HTTP_BACKOFF_BASE_SECONDS,
    APPDB_HTTP_BACKOFF_MAX_SECONDS,
    APPDB_HTTP_MAX_ATTEMPTS,
    APPDB_HTTP_TIMEOUT_SECONDS,
    APPDB_MIN_VALID_ENTRIES,
    APPDB_STALE_AFTER_HOURS,
)

logger = logging.getLogger(__name__)


class AppdbCatalogError(RuntimeError):
    """The upstream catalog could not be fetched or failed validation."""


@dataclass(frozen=True)
class AppdbCatalog:
    """A validated upstream snapshot (ordered, deduplicated)."""

    entries: list[tuple[int, str]]           # [(appid, name), ...] file order
    fetched_at: datetime                     # when we downloaded the snapshot
    fetched_count: int                       # raw entries in the file
    valid_count: int                         # entries kept (post-validation)
    invalid_count: int                       # entries dropped by validation
    duplicate_count: int                     # duplicate appids dropped
    last_commit_date: Optional[datetime] = None   # upstream commit for data/game.json
    is_stale: bool = False                        # last_commit_date older than threshold

    @property
    def appids(self) -> list[int]:
        return [appid for appid, _ in self.entries]


def _get_text(
    url: str,
    *,
    session: Optional[requests.Session] = None,
    timeout: float = APPDB_HTTP_TIMEOUT_SECONDS,
    attempts: int = APPDB_HTTP_MAX_ATTEMPTS,
) -> str:
    """GET ``url`` as text with retry/backoff. Raises AppdbCatalogError with
    a clear message (URL + cause) when all attempts fail."""
    sess = session or requests.Session()
    backoff = APPDB_HTTP_BACKOFF_BASE_SECONDS
    last_cause = "unknown error"
    for attempt in range(1, attempts + 1):
        try:
            response = sess.get(url, timeout=timeout)
            if response.status_code != 200:
                last_cause = f"HTTP {response.status_code}"
            else:
                return response.text
        except requests.RequestException as exc:
            last_cause = f"{type(exc).__name__}: {exc}"
        if attempt < attempts:
            logger.warning(
                "Upstream fetch failed (attempt %d/%d): %s — %s; retrying in %.1fs",
                attempt, attempts, last_cause, url, backoff,
            )
            time.sleep(backoff)
            backoff = min(backoff * 2, APPDB_HTTP_BACKOFF_MAX_SECONDS)
    raise AppdbCatalogError(
        f"Failed to fetch {url} after {attempts} attempt(s): {last_cause}"
    )


def validate_catalog(payload, min_entries: int = APPDB_MIN_VALID_ENTRIES) -> dict:
    """Validate a decoded game.json payload.

    Returns {"entries": [(appid, name)...], "fetched": int, "valid": int,
    "invalid": int, "duplicates": int}. Raises AppdbCatalogError when the
    payload shape is wrong or the result is suspiciously small (truncation /
    corruption guard) — callers must not write anything on error.
    """
    if not isinstance(payload, list):
        raise AppdbCatalogError(
            f"game.json must be a JSON list, got {type(payload).__name__}"
        )

    entries: list[tuple[int, str]] = []
    seen: set[int] = set()
    invalid = 0
    duplicates = 0

    for item in payload:
        if not isinstance(item, dict):
            invalid += 1
            continue
        appid = item.get("appid")
        name = item.get("name")
        # bool is an int subclass — exclude it explicitly.
        if isinstance(appid, bool) or not isinstance(appid, int) or appid <= 0:
            invalid += 1
            continue
        if not isinstance(name, str) or not name.strip():
            invalid += 1
            continue
        if appid in seen:
            # Deterministic duplicate handling: first occurrence wins.
            duplicates += 1
            continue
        seen.add(appid)
        entries.append((appid, name.strip()))

    if len(entries) < min_entries:
        raise AppdbCatalogError(
            f"game.json validation failed: only {len(entries)} valid entries "
            f"(minimum {min_entries}) — snapshot looks truncated or corrupt; "
            "nothing was imported"
        )

    return {
        "entries": entries,
        "fetched": len(payload),
        "valid": len(entries),
        "invalid": invalid,
        "duplicates": duplicates,
    }


def fetch_last_commit_date(
    session: Optional[requests.Session] = None,
) -> Optional[datetime]:
    """Last commit date for data/game.json via the GitHub commits API.

    Advisory only: returns None (with a warning) on any failure, including
    unauthenticated rate limits — freshness must never block an import.
    """
    try:
        response = (session or requests.Session()).get(
            APPDB_COMMITS_API_URL, timeout=30
        )
        if response.status_code != 200:
            logger.warning(
                "Could not determine upstream freshness: HTTP %s from %s",
                response.status_code, APPDB_COMMITS_API_URL,
            )
            return None
        commits = response.json()
        if not isinstance(commits, list) or not commits:
            logger.warning("Upstream freshness response contained no commits")
            return None
        date_str = commits[0].get("commit", {}).get("committer", {}).get("date")
        if not date_str:
            logger.warning("Upstream freshness response had no committer date")
            return None
        return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except (requests.RequestException, ValueError, AttributeError) as exc:
        logger.warning(
            "Could not determine upstream freshness: %s", exc
        )
        return None


def fetch_catalog(
    *,
    url: str = APPDB_GAME_JSON_URL,
    session: Optional[requests.Session] = None,
    min_entries: int = APPDB_MIN_VALID_ENTRIES,
    check_freshness: bool = True,
) -> AppdbCatalog:
    """Fetch, validate and freshness-check the upstream games-only snapshot.

    Raises AppdbCatalogError when the snapshot cannot be fetched or fails
    validation. Freshness problems only log warnings.
    """
    text = _get_text(url, session=session)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AppdbCatalogError(
            f"game.json from {url} is not valid JSON: {exc} — nothing was imported"
        ) from exc

    result = validate_catalog(payload, min_entries=min_entries)

    last_commit: Optional[datetime] = None
    is_stale = False
    if check_freshness:
        last_commit = fetch_last_commit_date(session=session)
        if last_commit is None:
            logger.warning(
                "Upstream freshness unknown (commits API unavailable); "
                "proceeding with the downloaded snapshot"
            )
        else:
            age = datetime.now(timezone.utc) - last_commit
            is_stale = age > timedelta(hours=APPDB_STALE_AFTER_HOURS)
            if is_stale:
                logger.warning(
                    "Upstream snapshot is STALE: last data/game.json commit %s "
                    "(%.1f h old, threshold %d h). Additive use only — absence "
                    "of entries from a stale snapshot must never be treated as "
                    "evidence that games were removed.",
                    last_commit.isoformat(),
                    age.total_seconds() / 3600,
                    APPDB_STALE_AFTER_HOURS,
                )
            else:
                logger.info(
                    "Upstream snapshot fresh: last data/game.json commit %s "
                    "(%.1f h old)",
                    last_commit.isoformat(),
                    age.total_seconds() / 3600,
                )

    catalog = AppdbCatalog(
        entries=result["entries"],
        fetched_at=datetime.now(timezone.utc),
        fetched_count=result["fetched"],
        valid_count=result["valid"],
        invalid_count=result["invalid"],
        duplicate_count=result["duplicates"],
        last_commit_date=last_commit,
        is_stale=is_stale,
    )
    logger.info(
        "Upstream catalog: %d fetched, %d valid, %d invalid, %d duplicates",
        catalog.fetched_count,
        catalog.valid_count,
        catalog.invalid_count,
        catalog.duplicate_count,
    )
    return catalog
