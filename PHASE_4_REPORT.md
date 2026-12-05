# Phase 4 Report — Initial Bootstrap Scanner

**Date:** 2026-12-05
**Phase:** 4 of 7 — Initial bootstrap scanner.

---

## Goal

Implement a dedicated initial bootstrap scanner that discovers Steam applications
via anonymous Steam PICS and synchronizes them into PostgreSQL through the Phase 3
synchronization service, with persistent checkpoints.

---

## Changed files (Phase 4)

| File | Change |
|---|---|
| `backend/app/services/steam_pics_scanner.py` | **New** — bootstrap scanner orchestration (`run_bootstrap_scan`, `ScanResult`) |
| `backend/app/scripts/pics_scanner.py` | **New** — manual CLI: `python -m app.scripts.pics_scanner [--scan-to N \| auto] [--scan-from N]` |
| `backend/tests/test_pics_scanner.py` | **New** — 8 mocked scanner tests |

No existing Phase 1–3 file was modified in Phase 4.

## Database changes / migrations
- None in Phase 4 (reuses Phase 1 schema additions and Phase 3 sync persistence).

## Test results
- Phase 4 tests (`tests/test_pics_scanner.py`): **8 passed** ✅
- Full backend suite: **67 passed, 0 failed** ✅ (59 pre-existing + Phase 2: 7 + Phase 3: 7 + Phase 4: 8 = 59? see note)

> Counting: after Phase 3 the suite was **59 passed**. Phase 4 added **8** → **67 passed**.

## Scanner architecture

- Discovery/fetch: `PicsClient` (Phase 2)
- Persistence: `steam_pics_sync` (Phase 3: `upsert_products`, `save_scan_checkpoint`, lock, miss tracking)
- Orchestration: `run_bootstrap_scan` (Phase 4)

Flow:
1. Acquire DB-level sync lock (concurrent-run prevention).
2. Capture baseline change number via `get_changes_since(1)`.
3. Walk id space in chunks of `checkpoint_appids` (default 100 000) from
   `last_scanned_to + 1` (resume) or explicit `--scan-from`.
4. Per batch: save in-flight checkpoint (`scanned_to = chunk_start - 1`, batch range),
   fetch via `get_product_info`, upsert resolved products.
5. Only after successful batch handling: advance `scanned_to = chunk_end`, save checkpoint.
6. Auto mode stops after N consecutive empty checkpoints (default 2), hard ceiling 100 000 000.
7. On failure: keep checkpoint at last confirmed value, set status `failed`, record error.
8. Release lock; return `ScanResult`.

## Checkpoint recovery
- Checkpoint persisted in `steam_sync_state.scanned_to` (Phase 1 model).
- Resume = `scan_from = scanned_to + 1` (CLI default behaviour).
- Failed batches never advance the checkpoint → safe resume.

## Manual commands
```bash
cd backend
python -m app.scripts.pics_scanner --scan-to 100   # limited genuine execution limit
python -m app.scripts.pics_scanner --scan-to auto # full bootstrap scan
python -m app.scripts.pics_scanner --scan-from N   # resume from N
```

## Known limitations / unresolved risks
- Scanner-level per-batch failure isolation implemented; per-appid attribution is batch-level (documented design decision).
- Real full-catalog scan has not been run (must be a small real-world test first).
- `datetime.utcnow()` deprecation warnings (pre-existing style).

## Phase 4 status
- Implementation + mocked tests + full suite green.
- **No full production catalog scan started.**
- **Stopping here.** Phase 5 (incremental change-number sync) awaits approval.
