"""
Tests for app/scripts/seed_catalog.py — insert-only idempotent bulk seeding,
dry-run, verified-row preservation, validation-before-write, batch failure
rollback, and PICS state untouched.

No network: the AppdbCatalog is injected (or the fetcher is patched).
"""

from datetime import datetime

from app.models.game import Game
from app.models.steam_sync_state import SteamSyncState
from app.scripts import seed_catalog
from app.services.appdb_catalog import AppdbCatalog, AppdbCatalogError


def _catalog(entries, *, invalid=0, duplicates=0, stale=False):
    return AppdbCatalog(
        entries=list(entries),
        fetched_at=datetime.utcnow(),
        fetched_count=len(entries) + invalid + duplicates,
        valid_count=len(entries),
        invalid_count=invalid,
        duplicate_count=duplicates,
        last_commit_date=None,
        is_stale=stale,
    )


def _run(db, catalog, **kwargs):
    return seed_catalog.main([], db=db, catalog=catalog, **kwargs)


def _count(db):
    return db.query(Game).count()


# -------------------------------------------------------------------- dry run


def test_dry_run_writes_nothing(db_session, capsys):
    code = _run(db_session, _catalog([(620, "Portal 2"), (730, "CS2")]), dry_run=True)

    assert code == 0
    assert _count(db_session) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "would-insert=2" in out


# --------------------------------------------------------------------- insert


def test_seed_inserts_unverified_rows(db_session):
    code = _run(db_session, _catalog([(620, "Portal 2"), (730, "CS2")]))

    assert code == 0
    assert _count(db_session) == 2
    row = db_session.query(Game).filter(Game.appid == 620).one()
    assert row.name == "Portal 2"
    assert row.type == "game"
    assert row.fetch_success is False        # imported, not store-verified
    assert row.last_fetched_at is not None   # seed marker
    assert row.price_final is None           # no invented prices
    assert row.is_active is True
    assert row.pics_miss_count == 0


def test_seed_summary_counts(db_session, capsys):
    _run(db_session, _catalog([(620, "A"), (730, "B")], invalid=3, duplicates=1))

    out = capsys.readouterr().out
    assert "fetched=6" in out   # 2 valid + 3 invalid + 1 duplicate
    assert "valid=2" in out
    assert "inserted=2" in out
    assert "already-existing=0" in out
    assert "skipped=4" in out
    assert "failed=0" in out


# ----------------------------------------------------------------- idempotency


def test_repeated_seed_creates_no_duplicates(db_session):
    cat = _catalog([(620, "Portal 2"), (730, "CS2"), (440, "TF2")])

    first = _run(db_session, cat)
    second = _run(db_session, cat)

    assert first == 0 and second == 0
    assert _count(db_session) == 3
    appids = [a for (a,) in db_session.query(Game.appid).all()]
    assert sorted(appids) == [440, 620, 730]


def test_second_seed_reports_already_existing(db_session, capsys):
    _run(db_session, _catalog([(620, "Portal 2")]))
    capsys.readouterr()

    _run(db_session, _catalog([(620, "Portal 2"), (730, "CS2")]))

    out = capsys.readouterr().out
    assert "inserted=1" in out
    assert "already-existing=1" in out


# ------------------------------------------------------- existing rows preserved


def test_seed_never_touches_existing_rows(db_session):
    existing = Game(
        appid=620,
        name="Store Verified Name",
        type="game",
        price_final=1999,
        currency="USD",
        fetch_success=True,
        last_fetched_at=datetime(2026, 1, 1),
        is_active=False,          # PICS lifecycle
        pics_miss_count=5,        # PICS lifecycle
        last_seen_at=datetime(2026, 2, 2),
    )
    db_session.add(existing)
    db_session.commit()

    # Upstream disagrees on the name and offers a second, new appid.
    code = _run(db_session, _catalog([(620, "Upstream Different Name"), (570, "Dota 2")]))

    assert code == 0
    assert _count(db_session) == 2

    db_session.expire_all()
    row = db_session.query(Game).filter(Game.appid == 620).one()
    assert row.name == "Store Verified Name"       # upstream name NOT applied
    assert row.price_final == 1999                 # store data preserved
    assert row.fetch_success is True               # verified state preserved
    assert row.last_fetched_at == datetime(2026, 1, 1)
    assert row.is_active is False                  # PICS lifecycle untouched
    assert row.pics_miss_count == 5
    assert row.last_seen_at == datetime(2026, 2, 2)


# ------------------------------------------------------------ safety on errors


def test_invalid_source_causes_zero_writes(db_session, capsys, monkeypatch):
    def _boom(**kwargs):
        raise AppdbCatalogError("game.json validation failed: only 3 valid entries")

    monkeypatch.setattr("app.services.appdb_catalog.fetch_catalog", _boom)

    code = seed_catalog.main([], db=db_session, catalog=None)

    assert code == 1
    assert _count(db_session) == 0
    assert "Catalog source rejected" in capsys.readouterr().out


def test_batch_failure_rolls_back_and_reports(db_session, capsys, monkeypatch):
    calls = {"n": 0}
    real_insert = seed_catalog._insert_batch

    def flaky_insert(db, batch, now):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated disk failure")
        return real_insert(db, batch, now)

    monkeypatch.setattr(seed_catalog, "_insert_batch", flaky_insert)

    entries = [(620, "A"), (730, "B"), (440, "C")]
    code = _run(db_session, _catalog(entries), batch_size=1)

    assert code == 1
    out = capsys.readouterr().out
    assert "Seed FAILED" in out
    assert "idempotent" in out
    # Only the first (committed) batch is present; batch 2 rolled back,
    # batch 3 never attempted.
    assert _count(db_session) == 1
    assert db_session.query(Game).one().appid == 620

    # Re-running without the failure completes the job without duplicates.
    code2 = _run(db_session, _catalog(entries), batch_size=1)
    assert code2 == 0
    assert _count(db_session) == 3


def test_seed_does_not_touch_pics_state(db_session):
    state = SteamSyncState(
        id=1,
        last_change_number=41869382,
        baseline_change_number=41000000,
        scanned_to=6000000,
        scan_status="idle",
        is_syncing=False,
    )
    db_session.add(state)
    db_session.commit()

    _run(db_session, _catalog([(620, "Portal 2")]))

    db_session.expire_all()
    row = db_session.query(SteamSyncState).one()
    assert row.last_change_number == 41869382
    assert row.baseline_change_number == 41000000
    assert row.scanned_to == 6000000
    assert row.scan_status == "idle"
    assert row.is_syncing is False
