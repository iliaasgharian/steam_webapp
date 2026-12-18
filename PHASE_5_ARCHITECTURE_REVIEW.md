# Phase 5 Architecture Review

**Date:** 2026-12-12
**Scope:** Full read-only review of the current backend architecture after Phases 1–4.
**Strict scope:** no file modifications, no migrations, no full Steam scan, no Phase 5 implementation.
**Output:** this report only.

---

## 1. Current database schema and relationships

Persistence layer: SQLAlchemy (v2.x) + `Base` from `backend/app/database.py`. Database is
selected by `DATABASE_URL` (defaults to `sqlite:///./steam_games.db`). Production targets
PostgreSQL via docker-compose (`postgresql://...`); the schema code is dialect-aware.

Tables (created via `Base.metadata.create_all` + additive migration `backend/migrations/steam_pics_phase1.py`):

| Table | Purpose |
|---|---|
| `games` | One row per Steam AppID. Columns: `id`, `appid` (unique, indexed), `name`, `type`, `is_free`, `short_description`, `detailed_description`, `header_image`, `release_date`, `is_released`, `price_initial`, `price_final`, `discount_percent`, `currency`, `platforms_windows`, `platforms_mac`, `platforms_linux`, `metacritic_score`, `positive_reviews`, `negative_reviews`, `pc_requirements_min`, `pc_requirements_rec`, `screenshots` (JSON string), `movies` (JSON string), `last_fetched_at`, `fetch_success`, `first_discovered_at`, `last_updated_at`, `is_active`, `last_seen_at`, `pics_miss_count`. |
| `steam_sync_state` | Singleton row (`id=1`): `last_change_number`, `baseline_change_number`, `scanned_to`, `scan_status`, `is_syncing`, `last_sync_at`, `last_error`, `updated_at`, plus Phase 1 progress fields: `last_run_type`, `scan_started_at`, `current_batch_start`, `current_batch_end`, `successful_requests`, `failed_requests`. |
| `users` (+ `search_history`, `favorite_games`, `favorite_genres`) | App accounts, JWT auth, favorites. |
| `genres`, `categories`, `companies` | Entity tables with association tables `game_genres`, `game_categories`, `game_developers`, `game_publishers`. |
| `price_snapshots` | Historical price data per game. |
| `player_snapshots` | Historical concurrent player count data per game. |
| `sales_chart` | Sales history per game. |

Relationships: `Game` ↔ genres/categories/developers/publishers (secondary tables), and
`Game` → price snapshots / player snapshots (cascade delete on player/price snapshots).

### Phase 1 schema additions (implemented)
- `games.is_active` (default `True`), `games.last_seen_at`, `games.pics_miss_count` (default 0).
- `users.is_admin` (default `False`).
- `steam_sync_state` progress fields.
- Migration: `backend/migrations/steam_pics_phase1.py` (additive, idempotent; dialect-aware SQL; no Alembic).

---

## 2. Steam PICS client and synchronization architecture

Implemented so far:

### `backend/app/services/pics_client.py` (Phase 2)
`PicsClient` wrapping `steam` (ValvePython, `steam[client]==1.4.4`):
- `connect()` — `anonymous_login()` with retries (`STEAM_PICS_ANONYMOUS_LOGIN_ATTEMPTS = 5`) and exponential backoff (base 2s, cap 30s).
- `get_product_info(appids)` — batched (`STEAM_PICS_BATCH_SIZE = 5000`, pause `STEAM_PICS_BATCH_PAUSE_SECONDS = 0.5`), per-request retries (`STEAM_PICS_REQUEST_ATTEMPTS = 4`, backoff 2s→30s).
- Returns normalized products: `{appid: {"name": ..., "type": ...}}`; entries without `common.name` are skipped.
- `get_changes_since(change_number, app_changes=True, package_changes=False)`.
- Counters: `successful_requests`, `failed_requests`; logging via module logger; no credentials logged.

### `backend/app/services/steam_pics_sync.py` (Phase 3)
- `get_or_create_state(db)`, `acquire_sync_lock(db)` (atomic `UPDATE ... WHERE is_syncing IS (False OR NULL)`), `release_sync_lock(...)`, `save_scan_checkpoint(...)`, `save_change_number(...)`.
- `upsert_products(db, products)` — dialect-aware (`postgresql.insert` / `sqlite.insert`) with `ON CONFLICT (appid) DO UPDATE`. Idempotent; updates only PICS-owned columns (`name`, `type`, `is_active=True`, `last_seen_at`, `pics_miss_count=0`, `last_updated_at`); `first_discovered_at` is insert-only (never overwritten); unrelated store columns preserved.
- `register_missing(db, appids, miss_threshold=2)` — increments `pics_miss_count`; sets `is_active=False` only at the threshold (2 consecutive misses); never deletes rows.

### `backend/app/services/steam_pics_scanner.py` (Phase 4)
`run_bootstrap_scan(client, db, scan_to=None, scan_from=None, checkpoint_appids=None)`:
1. Acquire DB lock (concurrent-run prevention; skipped if held).
2. Capture baseline change number via `get_changes_since(1)`.
3. Walk id space in chunks of `checkpoint_appids` (default 100 000) from `last_scanned_to + 1` (resume) or explicit `scan_from`.
4. Per batch: save in-flight checkpoint (`scanned_to = chunk_start - 1`, batch range), fetch via `get_product_info`, upsert resolved products.
5. Only after the batch succeeds: advance `scanned_to = chunk_end`.
6. Auto mode stops after 2 consecutive empty checkpoints; hard ceiling 100 000 000.
7. On batch failure: status `failed`, error recorded, checkpoint not advanced, loop stops (safe resume).
8. Final checkpoint saved with status `completed`/`failed`.
- CLI: `python -m app.scripts.pics_scanner --scan-to 100|--scan-to auto [--scan-from N]`.
- Smoke test: `python -m app.scripts.pics_smoke_test [--appids ...]`.

### Legacy pipelines (unchanged, per scope)
- `steam_client.py` — old `IStoreService/GetAppList/v1` (needs `STEAM_API_KEY`), `store.../api/appdetails`, `ISteamUserStats` player counts.
- `game_service.upsert_game` — store-details pipeline (`appdetails` payload → `Game` row + genres/companies).
- `record_snapshots`, `update_new_games`, `fetch_all_games` — existing scheduler/script jobs.

---

## 3. Bootstrap scanner implementation and limitations

Implemented and validated:
- Chunked discovery (default 100 000, configurable), resume from `scanned_to`, per-batch checkpoint commit, idempotent upserts, DB lock, failure isolation (batch-level; individual appid attribution is batch-level), progress counters (`processed`, `failed`, `successful_requests`, `failed_requests`, `scanned_to`), auto-stop heuristic + hard ceiling.
- Real-world limited validation: `--scan-to 100` → 13 products resolved (appids 7, 8, 10, 20, 30, 40, 50, 60, 70, 80, 90, 92, 100), types `game`/`tool`/`config`; resume run → `processed=0`.

Limitations (documented, not changed):
- **Numeric AppID range scanning can miss applications** whose AppIDs fall in unprobed numeric gaps, or that are created later.
- **Two consecutive empty checkpoints** (reference behavior) is a heuristic, not proof of catalog exhaustion; full catalog completeness is unproven.
- Hard ceiling 100 000 000 is a backstop.
- Products unresolved in a batch are silently not inserted during bootstrap (they are not registered as "missing" — miss-threshold deactivation is only used by the incremental sync path, Phase 5 scope).
- No Phase 5 incremental change-number sync yet.

---

## 4. Existing API endpoints and game services

Routers (`backend/app/routers/`), wired in `app/main.py` (with CORS for the Next.js dev server):

- **games** (`/api/games`): list (`GET ""`), detail (`GET /{appid}`), player history (`GET /{appid}/players`).
- **genres_categories**: `GET /api/genres`, `GET /api/categories`.
- **companies**: list, detail, games per company.
- **sales**: list.
- **auth**: register, login, logout (JWT via `get_current_user`).
- **users** (profile-authed): profile, update profile, search history, favorite games (add/remove), favorite genres (add/remove).

Services: `game_service` (appdetails→Game upsert), `steam_client` (legacy store endpoints), `pips_client`/`steam_pics_sync`/`steam_pics_scanner` (new), `auth_service`, `scheduler_service`.

Scheduler jobs (APScheduler, in FastAPI lifespan): `record_snapshots` (every 15 min), `update_new_games` (every 6 h).

---

## 5. Current historical data capabilities

Already in place (untouched by PICS work):
- Price history: `price_snapshots` (Game FK).
- Player count history: `player_snapshots` (Game FK).
- Sales history: `sales_chart`.
- Per-game PICS/store fields: prices, discount, currency, platforms, metacritic/reviews, PC requirements, screenshots, movies, description fields, `last_fetched_at`, `fetch_success`.
- PICS additions: `first_discovered_at`, `last_updated_at`, `is_active`, `last_seen_at`, `pics_miss_count`.

PICS currently only writes basic product identity (`name`, `type`, lifecycle columns); it does not touch store-derived fields (by design).

---

## 6. Missing functionality for a SteamDB-style platform

Implemented: PICS anonymous client, idempotent product upsert, checkpointing, lock, bootstrap scanner, limited validation.

Missing / planned (see Phase 5 plan):
- Incremental change-number sync (`get_changes_since` usage, `last_change_number` advance only after successful commit, `force_full_app_update` handling, removal confirmation via miss threshold).
- Scheduler job for the 2-hour PICS incremental sync (config `STEAM_PICS_SYNC_INTERVAL_HOURS = 2` exists but no job registered).
- Standalone worker / CLI for sync (`python -m app.scripts...`).
- Admin endpoints (`/api/admin/steam-sync/status|run|bootstrap`) — `User.is_admin` was added in Phase 1 but no admin route exists.
- Separate product-type catalogs (games-only vs DLC/tools/demos...) exposed via API; currently all product types are stored in `games` rows with `type`.
- Documentation (backend README) — Phase 7.
- Removal handling end-to-end (missing → `is_active=False` after threshold) is implemented at service level (`register_missing`) but not yet wired into the incremental sync flow.

---

## 7. Potential scalability, reliability, and performance issues

- Scanner: chunk cadence 100 000 (≈ 5000-per-batch PICS calls at 5000/batch), pause 0.5 s between batches; checkpoint per chunk; memory bounded by batch size.
- `upsert_products` loops per appid with one `ON CONFLICT` statement each; single transaction per batch; many commits for very large catalogs (one per batch) — acceptable; could be improved to a true multi-row `ON CONFLICT ... VALUES (...)` set for higher throughput.
- PICS client retries: exponential backoff capped at 30 s; batch failures abort the current batch (checkpoint not advanced) and the scan stops with status `failed` (safe, resumable).
- DB lock: DB-level atomic lock prevents duplicate simultaneous syncs; SQLite has single-writer limitations (tests use fresh per-test DBs).
- Known risk: `datetime.utcnow()` deprecation warnings (pre-existing style); TestClient httpx deprecation warning; protobuf warning (locust plugin) in suite output.

---

## 8. Database migration strategy and PostgreSQL compatibility

- Strategy: lightweight additive Python migrations in `backend/migrations/` (idempotent `ALTER TABLE ... ADD COLUMN` / `create_all`), no Alembic (deliberate, out of scope).
- Dialect handling: SQLite and PostgreSQL column-default literals; upsert dialect branches (`postgresql.insert` / `sqlite.insert` with `on_conflict_do_update(index_elements=["appid"], ...)`).
- PostgreSQL runtime behavior not yet executed (Docker/Postgres unavailable during sandbox validation); the PostgreSQL upsert statement is compile-verified via an automated test.
- Existing DB (`backend/steam_games.db`) required the Phase 1 migration to add missing columns (`first_discovered_at`, `last_updated_at`, etc.) — discovered via real-world limited scan.

---

## 9. Existing test coverage and remaining warnings

Tests (all mocked, no real Steam access in tests):
- Phase 1: `tests/test_steam_sync_models.py` (5 tests) — state registration, defaults, migration idempotency/preservation.
- Phase 2: `tests/test_pics_client.py` (7 tests) — login success/failure, batching/normalization, retry-on-failure, logout.
- Phase 3: `tests/test_steam_pics_sync.py` (7 tests) — idempotent upsert, first_discovery preservation, miss threshold, lock, checkpoint/change-number persistence, rollback, PostgreSQL compile.
- Phase 4: `tests/test_pics_scanner.py` (8 tests) — successful scan, checkpoint persistence, resume, no duplicates, empty catalog, lock skip, batch failure keeps checkpoint, execution limit.
- Pre-existing: test_auth, test_users, test_games, test_game_service, test_genres_categories, test_companies, test_sales.
- Total suite: **67 passed**.

Remaining warnings (non-failing): starlette TestClient deprecation (httpx), `datetime.utcnow()` deprecation (pre-existing), protobuf warning (locust plugin).

---

## Phase 5 Planning

### Objectives
- Implement incremental synchronization using Steam PICS change numbers.
- Handle `force_full_app_update` explicitly (safe recovery path, not silent skip).
- Update/inserted products idempotently; never delete rows; safe removal confirmation via miss threshold.
- Save the new change number only after all updates commit.

### Required database changes
- None new expected; reuse `SteamSyncState` (`last_change_number`, progress counters) and `Game` PICS columns.
- Possibly add a `sync_status` enum-like status values in `scan_status` (reuse existing string values: `idle`, `scanning`, `completed`, `failed`, plus new e.g. `force_update_required`).

### Required services and modules
- Extend `backend/app/services/steam_pics_sync.py` with `sync_incremental(db, client)`:
  1. acquire lock (skip if held),
  2. read `last_change_number`,
  3. `client.get_changes_since(last_change_number)`,
  4. if `force_full_app_update`: record error/status, do not advance change number, return diagnostic result,
  5. for changed appids: resolve products via `client.get_product_info`; upsert resolved; `register_missing` for unresolved (with threshold),
  6. after all commits: `save_change_number(db, changes.current_change_number)`.
- Scheduler wiring: add a job for the incremental sync every `STEAM_PICS_SYNC_INTERVAL_HOURS = 2` (standalone worker preferred; DB lock prevents duplicates).
- CLI (manual): e.g. `python -m app.scripts.pics_sync` (new thin CLI calling `sync_incremental`).
- Status helper reading `SteamSyncState` + DB counts (for later admin endpoint, Phase 6).

### API changes
- Phase 5 should add none (admin endpoints deferred to Phase 6). Optional CLI/service status only.

### Testing strategy
- Mocked fake PICS client: change retrieval, upsert idempotency, CN advance ordering (CN only after commit), force_full_app_update handling, partial resolution/missing handling, lock behavior, rollback on injected DB failure.

### Risks and dependencies
- Change number semantics: `get_changes_since` returns changes since last CN; must not advance CN on partial failure.
- `force_full_app_update` means full rescan required; must not silently skip.
- Removal vs temporary miss distinction (threshold 2) must be preserved.
- Concurrency: lock must be respected across processes.

### Implementation order
1. Extend `steam_pics_sync.py` with `sync_incremental` (+ tests).
2. Scheduler/CLI wiring for manual/periodic sync (Phase 6 scope: keep separate, minimal hook).
3. Documentation (backend README) — Phase 7.
4. Full test suite.

---

**Distinguishing implemented vs planned/missing** (summary):

- ✅ Implemented: PICS client, sync primitives, bootstrap scanner, migrations, models, CLI smoke/scanner, admin-role column (schema only).
- 🔜 Planned (Phase 5): incremental change-number sync, force_full update handling, removal wiring, manual sync CLI, scheduler hook.
- 🔜 Missing (Phase 6/7): admin endpoints, docs, final full-catalog validation.

---

**Report saved as `PHASE_5_ARCHITECTURE_REVIEW.md`.**

Stopping here — **Phase 5 has NOT been implemented.** Awaiting your approval.
