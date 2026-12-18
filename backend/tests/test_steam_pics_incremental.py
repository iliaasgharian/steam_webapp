"""
Phase 5 tests — incremental PICS synchronization (all mocked, no real Steam access).
"""

from types import SimpleNamespace

import pytest

from app.models.game import Game
from app.services import steam_pics_sync as sync_module
from app.services.steam_pics_sync import (
    acquire_sync_lock,
    get_or_create_state,
    release_sync_lock,
    save_change_number,
    sync_incremental,
)


class FakeChanges:
    def __init__(self, app_changes, current_change_number, force_full_app_update=False):
        # Accept plain ints or objects with an `appid` attribute.
        self.app_changes = [
            c if hasattr(c, "appid") else SimpleNamespace(appid=c)
            for c in (app_changes or [])
        ]
        self.current_change_number = current_change_number
        self.force_full_app_update = force_full_app_update


class FakeSyncClient:
    """Mock PICS client for incremental sync tests."""

    def __init__(self, changes, lookup=None, fail_product_info=False):
        self.changes = changes
        self.lookup = lookup or (lambda batch: {})
        self.fail_product_info = fail_product_info
        self.successful_requests = 0
        self.failed_requests = 0
        self.requested_since = []

    def get_changes_since(self, change_number, *, app_changes=True, package_changes=False):
        self.requested_since.append(int(change_number))
        return self.changes

    def get_product_info(self, appids):
        if self.fail_product_info:
            raise RuntimeError("product info unavailable")
        return dict(self.lookup(appids) or {})


def _product(appid):
    return {"name": f"Game {appid}", "type": "game"}


def _all_products(appids):
    return {a: _product(a) for a in appids}


# 1. Successful incremental synchronization
def test_successful_incremental_sync(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    fake = FakeSyncClient(
        FakeChanges(app_changes=[200, 300], current_change_number=250),
        lookup=lambda batch: _all_products(batch),
    )

    result = sync_incremental(db_session, fake)

    assert result.status == "completed"
    assert result.last_change_number == 250
    assert result.processed == 2
    assert result.missing == 0
    state = get_or_create_state(db_session)
    assert state.last_change_number == 250
    assert db_session.query(Game).filter(Game.appid.in_([200, 300])).count() == 2


# 2. Empty change set
def test_empty_change_set(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    fake = FakeSyncClient(FakeChanges(app_changes=[], current_change_number=100))

    result = sync_incremental(db_session, fake)

    assert result.status == "completed"
    assert result.processed == 0
    state = get_or_create_state(db_session)
    assert state.last_change_number == 100


# 3. Multiple changed appids, one missing
def test_multiple_changed_appids_with_missing(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    for appid in (200, 300, 400):
        db_session.add(Game(appid=appid, name=f"Seed {appid}"))
    db_session.commit()

    fake = FakeSyncClient(
        FakeChanges(app_changes=[200, 300, 400], current_change_number=250),
        lookup=lambda batch: {a: _product(a) for a in batch if a != 400},
    )

    result = sync_incremental(db_session, fake)

    assert result.status == "completed"
    assert result.processed == 2
    assert result.missing == 1
    game400 = db_session.query(Game).filter(Game.appid == 400).one()
    assert game400.pics_miss_count == 1
    assert game400.is_active is True  # threshold (2) not reached yet


# 4. Idempotent repeated execution
def test_idempotent_repeated_execution(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    fake = FakeSyncClient(
        FakeChanges(app_changes=[200], current_change_number=101),
        lookup=lambda batch: _all_products(batch),
    )

    result1 = sync_incremental(db_session, fake)
    result2 = sync_incremental(db_session, fake)

    assert result1.status == "completed"
    assert result2.status == "completed"
    assert db_session.query(Game).filter(Game.appid == 200).count() == 1


# 5. Change number saved only after successful commits
def test_change_number_saved_only_after_successful_commits(db_session, monkeypatch):
    save_change_number(db_session, 100, run_type="incremental")

    def fail_save(*args, **kwargs):
        raise RuntimeError("change number save failed")

    monkeypatch.setattr(sync_module, "save_change_number", fail_save)
    fake = FakeSyncClient(
        FakeChanges(app_changes=[200], current_change_number=101),
        lookup=lambda batch: _all_products(batch),
    )

    result = sync_incremental(db_session, fake)

    assert result.status == "failed"
    assert result.last_error is not None
    assert "change number" in result.last_error
    # Product upsert succeeded, but the change number was NOT advanced.
    state = get_or_create_state(db_session)
    assert state.last_change_number == 100
    assert db_session.query(Game).filter(Game.appid == 200).count() == 1


# 6. Product-info request failure
def test_product_info_request_failure(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    fake = FakeSyncClient(
        FakeChanges(app_changes=[200], current_change_number=101),
        fail_product_info=True,
    )

    result = sync_incremental(db_session, fake)

    assert result.status == "failed"
    assert result.last_error is not None
    assert "product-info" in result.last_error
    state = get_or_create_state(db_session)
    assert state.last_change_number == 100
    assert db_session.query(Game).count() == 0


# 7. Database exception and rollback (upsert fails)
def test_database_exception_rolls_back_and_keeps_change_number(db_session, monkeypatch):
    save_change_number(db_session, 100, run_type="incremental")
    fake = FakeSyncClient(
        FakeChanges(app_changes=[200], current_change_number=101),
        lookup=lambda batch: _all_products(batch),
    )

    def fail_upsert(*args, **kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(sync_module, "upsert_products", fail_upsert)

    result = sync_incremental(db_session, fake)

    assert result.status == "failed"
    state = get_or_create_state(db_session)
    assert state.last_change_number == 100
    assert db_session.query(Game).filter(Game.appid == 200).count() == 0


# 8. force_full_app_update recovery
def test_force_full_app_update_without_app_changes_advances_change_number(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    fake = FakeSyncClient(
        FakeChanges(app_changes=[], current_change_number=150, force_full_app_update=True)
    )

    result = sync_incremental(db_session, fake)

    assert result.status == "completed"
    assert result.last_change_number == 150
    state = get_or_create_state(db_session)
    assert state.last_change_number == 150


def test_force_full_app_update_recovers_and_processes_full_change_list(db_session, monkeypatch):
    save_change_number(db_session, 100, run_type="incremental")
    db_session.add(Game(appid=999, name="Unrelated"))
    db_session.add(
        Game(
            appid=200,
            name="Seed 200",
            short_description="store description",
            price_final=1999,
            header_image="store.png",
        )
    )
    db_session.commit()

    # Recovery must reuse the changes feed only; the numeric bootstrap scan
    # must not run during a force update.
    monkeypatch.setattr(
        "app.services.steam_pics_scanner.run_bootstrap_scan",
        lambda *args, **kwargs: pytest.fail("bootstrap scan must not run during force recovery"),
    )

    fake = FakeSyncClient(
        FakeChanges(app_changes=[200, 300], current_change_number=250, force_full_app_update=True),
        lookup=lambda batch: _all_products(batch),
    )

    result = sync_incremental(db_session, fake)

    assert result.status == "completed"
    assert result.last_change_number == 250
    assert result.processed == 2
    assert result.missing == 0
    assert fake.requested_since == [100]  # one changes request, no rescan
    state = get_or_create_state(db_session)
    assert state.last_change_number == 250
    assert db_session.query(Game).filter(Game.appid.in_([200, 300])).count() == 2
    assert db_session.query(Game).filter(Game.appid == 999).count() == 1

    game200 = db_session.query(Game).filter(Game.appid == 200).one()
    assert game200.short_description == "store description"
    assert game200.price_final == 1999
    assert game200.header_image == "store.png"


def test_force_recovery_is_resumable_after_request_failure(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    changes = FakeChanges(app_changes=[200], current_change_number=250, force_full_app_update=True)

    first = FakeSyncClient(changes, fail_product_info=True)
    first_result = sync_incremental(db_session, first)
    assert first_result.status == "failed"
    assert get_or_create_state(db_session).last_change_number == 100
    assert db_session.query(Game).filter(Game.appid == 200).count() == 0

    second = FakeSyncClient(changes, lookup=lambda batch: _all_products(batch))
    second_result = sync_incremental(db_session, second)
    assert second_result.status == "completed"
    assert get_or_create_state(db_session).last_change_number == 250
    assert db_session.query(Game).filter(Game.appid == 200).count() == 1


def test_force_recovery_database_failure_keeps_change_number(db_session, monkeypatch):
    save_change_number(db_session, 100, run_type="incremental")
    fake = FakeSyncClient(
        FakeChanges(app_changes=[200], current_change_number=250, force_full_app_update=True),
        lookup=lambda batch: _all_products(batch),
    )

    def fail_upsert(*args, **kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(sync_module, "upsert_products", fail_upsert)

    result = sync_incremental(db_session, fake)

    assert result.status == "failed"
    assert result.last_error is not None
    state = get_or_create_state(db_session)
    assert state.last_change_number == 100
    assert db_session.query(Game).filter(Game.appid == 200).count() == 0


def test_force_recovery_is_idempotent(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    fake = FakeSyncClient(
        FakeChanges(app_changes=[200], current_change_number=250, force_full_app_update=True),
        lookup=lambda batch: _all_products(batch),
    )

    first_result = sync_incremental(db_session, fake)
    second_result = sync_incremental(db_session, fake)

    assert first_result.status == "completed"
    assert second_result.status == "completed"
    assert get_or_create_state(db_session).last_change_number == 250
    assert db_session.query(Game).filter(Game.appid == 200).count() == 1


# 9. Lock already held
def test_lock_already_held(db_session):
    acquire_sync_lock(db_session)
    try:
        fake = FakeSyncClient(FakeChanges(app_changes=[200], current_change_number=101))
        result = sync_incremental(db_session, fake)
        assert result.status == "skipped"
    finally:
        release_sync_lock(db_session, status="idle")


# 10. Missing product handling and two-miss threshold
def test_missing_product_two_miss_threshold(db_session):
    save_change_number(db_session, 100, run_type="incremental")
    for appid in (200, 201):
        db_session.add(Game(appid=appid, name=f"Seed {appid}"))
    db_session.commit()

    changes = FakeChanges(app_changes=[200, 201], current_change_number=250)
    fake = FakeSyncClient(changes, lookup=lambda batch: _all_products([a for a in batch if a == 200]))

    result = sync_incremental(db_session, fake)
    assert result.status == "completed"
    assert result.missing == 1
    game201 = db_session.query(Game).filter(Game.appid == 201).one()
    assert game201.pics_miss_count == 1
    assert game201.is_active is True

    # Second run with the same (still-missing) change set reaches the threshold.
    result2 = sync_incremental(db_session, fake)
    assert result2.status == "completed"
    game201 = db_session.query(Game).filter(Game.appid == 201).one()
    assert game201.pics_miss_count == 2
    assert game201.is_active is False


# 11. Partial batch failure without incorrect deactivation
def test_partial_failure_does_not_change_missing_tracking(db_session, monkeypatch):
    save_change_number(db_session, 100, run_type="incremental")
    db_session.add(Game(appid=201, name="Seed 201"))
    db_session.commit()

    fake = FakeSyncClient(
        FakeChanges(app_changes=[200, 201], current_change_number=250),
        lookup=lambda batch: _all_products([a for a in batch if a == 200]),
    )

    def fail_upsert(*args, **kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(sync_module, "upsert_products", fail_upsert)

    result = sync_incremental(db_session, fake)

    assert result.status == "failed"
    game201 = db_session.query(Game).filter(Game.appid == 201).one()
    assert game201.pics_miss_count == 0  # no incorrect deactivation
    assert game201.is_active is True
    state = get_or_create_state(db_session)
    assert state.last_change_number == 100


# 12. Client cleanup on every exit path (thin CLI closes the client in finally)
def test_cli_closes_client_on_exit_paths(monkeypatch, db_session):
    import app.scripts.pics_sync as ppsync

    class FakeEmptyClient:
        def __init__(self):
            self.closed = False
            self.successful_requests = 0
            self.failed_requests = 0

        def connect(self):
            pass

        def close(self):
            self.closed = True

        def get_changes_since(self, change_number, *, app_changes=True, package_changes=False):
            return SimpleNamespace(
                app_changes=[],
                current_change_number=change_number,
                force_full_app_update=False,
            )

    fake_client = FakeEmptyClient()
    monkeypatch.setattr(ppsync, "PicsClient", lambda: fake_client)
    monkeypatch.setattr(ppsync, "SessionLocal", lambda: db_session)

    exit_code = ppsync.main([])

    assert exit_code == 0
    assert fake_client.closed is True
