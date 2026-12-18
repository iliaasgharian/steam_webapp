# Phase 5 Implementation Report — Steam PICS Incremental Synchronization

**Date:** 2026-12-12
**Phase:** 5 of 7. Scope: incremental change-number sync only; bootstrap scanner, scheduler, admin endpoints, and documentation intentionally untouched (Phases 4/6/7).

## Files created and modified

| File | Change |
|---|---|
| `backend/app/services/steam_pics_sync.py` | **Modified** — added `SyncResult` dataclass and `sync_incremental(db, client)` |
| `backend/app/scripts/pics_sync.py` | **New** — manual CLI (`python -m app.scripts.pics_sync`) |
| `backend/tests/test_steam_pics_incremental.py` | **New** — 16 mocked tests |

No other files were modified. No migrations, no scheduler, no admin endpoints.

## Synchronization flow (`sync_incremental`)

1. **Acquire lock** (atomic DB lock). If already held → result `status="skipped"`, no processing.
2. **Ensure baseline**: if `last_change_number is None`, capture baseline via `get_changes_since(1)` and persist it.
3. **Fetch changes** since `last_change_number` via `client.get_changes_since(last_cn, app_changes=True, package_changes=False)`.
4. **`force_full_app_update`**: the same response already carries the full app-change list; process it like a normal response and advance the change number only after the writes commit.
5. **Empty change set**: nothing changed → advance change number to `current_change_number`, status `completed`.
6. **Resolve product info** for changed appids via `client.get_product_info(changed)` (client batches + retries).
7. **Upsert resolved products** via existing idempotent `upsert_products` (ON CONFLICT on `appid`; `first_discovered_at` insert-only; store fields preserved).
8. **Missing handling**: unresolved changed appids go through `register_missing` (two-miss threshold; rows never deleted; never deactivates on a single miss).
9. **Advance change number** via `save_change_number(db, current_cn)` only after all writes committed.
10. Lock released in every exit path (`finally: release_sync_lock`).

## Change Number safety guarantees

- The change number is advanced only after all upserts, miss registrations and the change-number save have committed.
- If product-info retrieval fails, or the upsert fails (exception → rollback), the change number is **not** advanced; status `failed`, `last_error` set.
- Re-running after a failure re-processes the same changes; upserts are idempotent, so no duplicates or data loss.

## force_full_app_update behavior

- Detected from the changes response.
- The response is treated as a full update: its `app_changes` list is processed through the normal resolve → upsert → missing-registration path.
- No second changes request and no bootstrap numeric scan; the force-flagged response already contains the full change list.
- `last_change_number` advances to `current_change_number` only after all writes commit.
- On a request or database failure the change number stays unchanged, so the recovery is resumable on the next run.

## Missing product handling

- Unresolved changed appids are passed to `register_missing` with the existing two-miss threshold (`miss_threshold=2`).
- A single miss never deactivates; deactivation requires two consecutive misses.
- Rows are never deleted.

## Tests added and results

`backend/tests/test_steam_pics_incremental.py` (16 tests):
1. Successful incremental synchronization
2. Empty change set
3. Multiple changed appids with one missing
4. Idempotent repeated execution
5. Change number saved only after successful commits (cn save failure simulated)
6. Product-info request failure
7. Database exception and rollback (upsert failure)
8. force_full_app_update without app changes advances the change number
9. force_full_app_update recovery processes the full change list
10. force recovery is resumable after a request failure
11. force recovery keeps the change number on database failure
12. force recovery is idempotent
13. Lock already held
14. Missing product handling / two-miss threshold
15. Partial failure does not change missing tracking
16. CLI closes client on exit paths

**Phase 5 tests: 16 passed. Full backend suite: 83 passed, 0 failed.**

## Known limitations and unresolved risks

- A corrected real-PICS probe timed out in this environment, so the force-flagged response shape was confirmed from the stored real change number plus upstream ValvePython/steamctl handling rather than a fresh live probe.
- Product attribution is batch-level: if a batch upsert fails, individual appids are not identified (documented design decision).
- A potentially huge full catalog sync was not run against the real database.
- `datetime.utcnow()` deprecation warnings are pre-existing style.

## Manual commands (from `backend/`)

```
python -m app.scripts.pics_sync
```
Exit codes: 0 = completed; 1 = failed / skipped / error.

---

**Phase 5 complete. Saved as `PHASE_5_IMPLEMENTATION_REPORT.md`.**

Stopping here — **Phase 6 (worker, scheduler job, admin endpoints) has NOT been started.** Awaiting your approval.