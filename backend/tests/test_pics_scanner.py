"""
Phase 4 tests — initial bootstrap scanner (all mocked, no real Steam access).
"""

from types import SimpleNamespace

from app.models.game import Game
from app.services import steam_pics_sync as sync
from app.services.steam_pics_scanner import ScanResult, run_bootstrap_scan
from app.services.steam_pics_sync import acquire_sync_lock, get_or_create_state, release_sync_lock


class FakeScanClient:
    """Mock PICS client for scanner tests: optional per-batch lookup + failures."""

    def __init__(self, lookup=None, fail_batches=()) -> None:
        self.lookup = lookup or (lambda batch: {a: {"name": f"Game {a}", "type": "game"} for a in batch})
        self.calls: list[list[int]] = []
        self.successful_requests = 0
        self.failed_requests = 0
        self.fail_batches = set(fail_batches)

    def get_product_info(self, appids):
        batch = list(appids or [])
        self.calls.append(batch)
        if tuple(batch) in self.fail_batches:
            self.failed_requests += 1
            raise RuntimeError("simulated transient failure")
        products = dict(self.lookup(batch))
        self.successful_requests += 1
        return products

    def get_changes_since(self, change_number, *, app_changes=True, package_changes=False):
        return SimpleNamespace(
            app_changes=[],
            current_change_number=change_number or 7,
            force_full_app_update=False,
        )


def test_bootstrap_scan_successful_small_range(db_session):
    fake = FakeScanClient()
    result = run_bootstrap_scan(fake, db_session, scan_to=5, checkpoint_appids=2)

    assert isinstance(result, ScanResult)
    assert result.status == "completed"
    assert result.scanned_to == 5
    assert result.processed == 5
    assert result.failed == 0
    assert result.successful_requests == 3
    assert result.failed_requests == 0
    assert result.last_error is None
    assert result.run_type == "bootstrap"


def test_bootstrap_scan_persists_completed_checkpoint(db_session):
    fake = FakeScanClient()
    result = run_bootstrap_scan(fake, db_session, scan_to=5, checkpoint_appids=2)

    state = get_or_create_state(db_session)
    assert state.scanned_to == 5
    assert state.scan_status == "completed"
    assert state.last_run_type == "bootstrap"
    assert result.status == "completed"


def test_bootstrap_scan_resumes_after_interruption(db_session):
    # First run: batch [3,4] fails -> checkpoint must stop at 2 (not advance).
    fake_fail = FakeScanClient(fail_batches={(3, 4)})
    result = run_bootstrap_scan(fake_fail, db_session, scan_to=5, checkpoint_appids=2)
    assert result.status == "failed"
    assert result.scanned_to == 2
    assert result.last_error is not None
    assert result.failed == 1

    # Resume from checkpoint (scanned_to + 1) -> batches [3,4] then [5] succeed.
    fake_ok = FakeScanClient()
    result = run_bootstrap_scan(fake_ok, db_session, scan_to=5, scan_from=3, checkpoint_appids=2)
    assert result.status == "completed"
    assert result.scanned_to == 5
    assert result.failed == 0


def test_bootstrap_scan_no_duplicates_for_existing_records(db_session):
    db_session.add(Game(appid=1, name="Store Name", short_description="store description"))
    db_session.commit()

    fake = FakeScanClient()
    result = run_bootstrap_scan(fake, db_session, scan_to=2, checkpoint_appids=2)

    assert result.status == "completed"
    game = db_session.query(Game).filter(Game.appid == 1).one()
    assert game.name == "Game 1"
    assert game.short_description == "store description"
    assert db_session.query(Game).filter(Game.appid == 1).count() == 1


def test_bootstrap_scan_empty_catalog(db_session):
    fake = FakeScanClient(lookup=lambda batch: {})
    result = run_bootstrap_scan(fake, db_session, scan_to=3, checkpoint_appids=2)

    assert result.status == "completed"
    assert result.processed == 0
    assert result.scanned_to == 3
    assert result.failed == 0


def test_bootstrap_scan_lock_prevents_concurrent_run(db_session):
    assert acquire_sync_lock(db_session) is True
    try:
        fake = FakeScanClient()
        result = run_bootstrap_scan(fake, db_session, scan_to=5, checkpoint_appids=2)
        assert result.status == "skipped"
    finally:
        release_sync_lock(db_session, status="idle")


def test_bootstrap_scan_batch_failure_keeps_checkpoint_and_rolls_back(db_session):
    fake = FakeScanClient(fail_batches={(1, 2)})
    result = run_bootstrap_scan(fake, db_session, scan_to=5, checkpoint_appids=2)

    assert result.status == "failed"
    assert result.scanned_to == 0
    assert result.failed == 1
    # Nothing from the failed batch was persisted.
    assert db_session.query(Game).count() == 0


def test_bootstrap_scan_respects_execution_limit(db_session):
    fake = FakeScanClient()
    result = run_bootstrap_scan(fake, db_session, scan_to=3, checkpoint_appids=2)

    assert result.status == "completed"
    assert result.scanned_to == 3
    # Batches probed must stay within the requested ceiling.
    assert max((max(batch) for batch in fake.calls if batch), default=0) <= 3
    assert fake.calls[-1] == [3]
