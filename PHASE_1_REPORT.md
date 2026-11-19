# Phase 1 Report — Database Foundation & Additive Migration

**Date:** 2026-11-28
**Phase:** 1 of 7 — Database foundation and migrations.

---

## Goal

Prepare the database layer required by the upcoming Anonymous Steam PICS collector, using an
**additive, idempotent migration** (no Alembic — kept out of scope deliberately).

---

## Changed files

| File | Change |
|---|---|
| `backend/app/models/steam_sync_state.py` | Added persisted progress fields: `last_run_type`, `scan_started_at`, `current_batch_start`, `current_batch_end`, `successful_requests`, `failed_requests` (removed unused import). |
| `backend/app/models/game.py` | Added PICS lifecycle fields: `is_active` (default `True`), `last_seen_at` (nullable), `pics_miss_count` (default `0`). |
| `backend/app/models/user.py` | Added `is_admin` (default `False`, `NOT NULL`) — required by the Phase 6 admin endpoints; added now to avoid a second migration. |
| `backend/app/models/__init__.py` | Registered `SteamSyncState` so `Base.metadata.create_all()` creates the table. |
| `backend/migrations/__init__.py` | New — migrations package marker. |
| `backend/migrations/steam_pics_phase1.py` | New — idempotent additive migration (`run_migration(engine)`, `main()`). |
| `backend/tests/test_steam_sync_models.py` | New — Phase 1 tests. |

## Not changed
- No existing game, price, player, or details logic was touched.
- No existing tables or rows were altered or dropped.

## Database changes
- New table: `steam_sync_state` (created via `create_all` + add-if-missing).
- `games`: + `is_active`, `last_seen_at`, `pics_miss_count`.
- `users`: + `is_admin`.
- `steam_sync_state` (if pre-existing): + `last_run_type`, `scan_started_at`, `current_batch_start`, `current_batch_end`, `successful_requests`, `failed_requests`.

## Migration behaviour
- Additive only (`ALTER TABLE ... ADD COLUMN` when missing).
- Idempotent (second run adds nothing).
- Preserves existing rows (new columns backfilled via SQL defaults; existing rows keep `is_active=True`, `pics_miss_count=0`).

## Tests run (Phase 1)
```
backend/tests/test_steam_sync_models.py -v
5 passed
```

## Full backend suite
```
backend -m pytest -q
45 passed
```

## Result
Phase 1 complete. Database foundation for PICS collection is in place; **no scan has been started**.

---

**Next step (Phase 2):** Anonymous PICS client + real connection test. Confirmed ready to proceed.
