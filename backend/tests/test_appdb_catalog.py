"""
Tests for app/services/appdb_catalog.py — fetch retries, strict validation,
deterministic duplicate handling, the truncation floor, and advisory
freshness/staleness reporting.

No network: a scripted session routes by URL.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

from app.services.appdb_catalog import (
    AppdbCatalogError,
    fetch_catalog,
    validate_catalog,
)


class FakeResponse:
    def __init__(self, status_code=200, text="", payload=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload

    def json(self):
        return self._payload


class RoutingSession:
    """Routes GETs by URL substring; each route pops until its last response."""

    def __init__(self, routes):
        self.routes = {key: list(responses) for key, responses in routes.items()}
        self.calls = []

    def get(self, url, timeout=None, params=None):
        self.calls.append(url)
        for key, responses in self.routes.items():
            if key in url:
                if len(responses) > 1:
                    return responses.pop(0)
                return responses[0]
        raise AssertionError(f"unexpected URL requested: {url}")


def _entries_json(entries):
    return json.dumps([{"appid": a, "name": n} for a, n in entries])


def _fresh_commit_date(hours_ago=1.0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def _session(entries, commit_date="fresh", game_status=200, commit_status=200,
             game_text=None):
    # NOTE: route keys must be mutually exclusive — the commits API URL also
    # contains the literal "data/game.json", so match on hosts instead.
    routes = {
        "raw.githubusercontent": [
            FakeResponse(
                status_code=game_status,
                text=game_text if game_text is not None else _entries_json(entries),
            )
        ],
        "api.github.com": [
            FakeResponse(
                status_code=commit_status,
                payload=[{"commit": {"committer": {"date": _fresh_commit_date(1.0)}}}]
                if commit_date == "fresh"
                else [{"commit": {"committer": {"date": _fresh_commit_date(72.0)}}}],
            )
        ],
    }
    return RoutingSession(routes)


# ------------------------------------------------------------------ validation


def test_validate_catalog_accepts_valid_entries():
    result = validate_catalog(
        [{"appid": 620, "name": "Portal 2"}, {"appid": 730, "name": "CS2"}],
        min_entries=2,
    )
    assert result["entries"] == [(620, "Portal 2"), (730, "CS2")]
    assert result["valid"] == 2
    assert result["invalid"] == 0
    assert result["duplicates"] == 0


def test_validate_catalog_rejects_non_list():
    with pytest.raises(AppdbCatalogError, match="must be a JSON list"):
        validate_catalog({"appid": 620}, min_entries=1)


def test_validate_catalog_skips_invalid_entries():
    payload = [
        {"appid": 620, "name": "Portal 2"},   # valid
        {"appid": 0, "name": "Zero"},          # non-positive
        {"appid": -5, "name": "Negative"},     # non-positive
        {"appid": "730", "name": "String id"}, # not an int
        {"appid": True, "name": "Bool id"},    # bool is not an appid
        {"appid": 440},                        # missing name
        {"appid": 570, "name": ""},            # empty name
        {"appid": 571, "name": "   "},         # whitespace name
        "not-a-dict",                          # not an object
        {"appid": 999, "name": "Valid 2"},     # valid
    ]
    result = validate_catalog(payload, min_entries=2)
    assert result["entries"] == [(620, "Portal 2"), (999, "Valid 2")]
    assert result["fetched"] == 10
    assert result["valid"] == 2
    assert result["invalid"] == 8


def test_validate_catalog_duplicates_first_wins_deterministically():
    payload = [
        {"appid": 620, "name": "First"},
        {"appid": 620, "name": "Second"},
        {"appid": 620, "name": "Third"},
        {"appid": 730, "name": "CS2"},
    ]
    first = validate_catalog(payload, min_entries=2)
    second = validate_catalog(payload, min_entries=2)
    assert first["entries"] == [(620, "First"), (730, "CS2")]
    assert first["duplicates"] == 2
    # Deterministic: identical output on every run.
    assert second["entries"] == first["entries"]


def test_validate_catalog_rejects_truncated_snapshot():
    with pytest.raises(AppdbCatalogError, match="truncated or corrupt"):
        validate_catalog(
            [{"appid": 1, "name": "A"}, {"appid": 2, "name": "B"}],
            min_entries=100_000,
        )


def test_validate_catalog_rejects_when_only_invalid_remain():
    with pytest.raises(AppdbCatalogError, match="only 0 valid entries"):
        validate_catalog([{"appid": 0, "name": ""}], min_entries=1)


# ---------------------------------------------------------------------- fetch


def test_fetch_catalog_parses_and_counts():
    session = _session([(620, "Portal 2"), (730, "CS2"), (440, "TF2")])
    catalog = fetch_catalog(session=session, min_entries=3)

    assert catalog.entries == [(620, "Portal 2"), (730, "CS2"), (440, "TF2")]
    assert catalog.fetched_count == 3
    assert catalog.valid_count == 3
    assert catalog.invalid_count == 0
    assert catalog.duplicate_count == 0
    assert catalog.is_stale is False
    assert catalog.last_commit_date is not None
    assert [a for a in catalog.appids] == [620, 730, 440]


def test_fetch_catalog_retries_transient_failures():
    session = RoutingSession({
        "raw.githubusercontent": [
            FakeResponse(status_code=500),
            FakeResponse(status_code=200, text=_entries_json([(1, "A"), (2, "B")])),
        ],
        "api.github.com": [
            FakeResponse(payload=[{"commit": {"committer": {"date": _fresh_commit_date()}}}])
        ],
    })
    with mock.patch("app.services.appdb_catalog.time.sleep"):
        catalog = fetch_catalog(session=session, min_entries=2)
    assert catalog.valid_count == 2
    assert len([c for c in session.calls if "raw.githubusercontent" in c]) == 2


def test_fetch_catalog_fails_with_clear_error():
    session = RoutingSession({
        "raw.githubusercontent": [FakeResponse(status_code=404)],
    })
    with mock.patch("app.services.appdb_catalog.time.sleep"):
        with pytest.raises(AppdbCatalogError) as excinfo:
            fetch_catalog(session=session, min_entries=1, check_freshness=False)
    message = str(excinfo.value)
    assert "data/game.json" in message
    assert "HTTP 404" in message
    assert "after 3 attempt(s)" in message  # APPDB_HTTP_MAX_ATTEMPTS


def test_fetch_catalog_rejects_malformed_json():
    session = _session([], game_text="{not json")
    with pytest.raises(AppdbCatalogError, match="not valid JSON"):
        fetch_catalog(session=session, min_entries=1, check_freshness=False)


# ------------------------------------------------------------------ freshness


def test_stale_source_warns_but_still_returns(caplog):
    session = _session([(620, "Portal 2")], commit_date="stale")
    with caplog.at_level(logging.WARNING, logger="app.services.appdb_catalog"):
        catalog = fetch_catalog(session=session, min_entries=1)

    assert catalog.is_stale is True
    assert catalog.valid_count == 1  # advisory only — never blocks
    stale_warnings = [r for r in caplog.records if "STALE" in r.message]
    assert stale_warnings, "expected a staleness warning"
    assert "never be treated as" in stale_warnings[0].message  # no-removal note


def test_fresh_source_not_flagged(caplog):
    session = _session([(620, "Portal 2")], commit_date="fresh")
    with caplog.at_level(logging.WARNING, logger="app.services.appdb_catalog"):
        catalog = fetch_catalog(session=session, min_entries=1)
    assert catalog.is_stale is False
    assert not [r for r in caplog.records if "STALE" in r.message]


def test_freshness_failure_is_advisory(caplog):
    session = RoutingSession({
        "raw.githubusercontent": [FakeResponse(text=_entries_json([(620, "Portal 2")]))],
        "api.github.com": [FakeResponse(status_code=403)],
    })
    with caplog.at_level(logging.WARNING, logger="app.services.appdb_catalog"):
        catalog = fetch_catalog(session=session, min_entries=1)

    # Import still succeeds; freshness is unknown, not fatal.
    assert catalog.last_commit_date is None
    assert catalog.is_stale is False
    assert catalog.valid_count == 1
    assert [r for r in caplog.records if "freshness" in r.message.lower()]


def test_freshness_check_can_be_skipped():
    session = _session([(620, "Portal 2")])
    catalog = fetch_catalog(session=session, min_entries=1, check_freshness=False)
    assert catalog.last_commit_date is None
    assert not [c for c in session.calls if "commits" in c]
