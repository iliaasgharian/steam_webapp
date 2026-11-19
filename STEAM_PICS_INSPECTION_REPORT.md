# Anonymous Steam PICS — Codebase Inspection Report

**Project:** `steam_project_scaffold`
**Date:** 2026-11-28
**Status:** Read-only inspection complete. **No files were modified.**
**Prepared for:** Integration of an Anonymous Steam PICS AppID collector into the existing FastAPI + PostgreSQL backend.

---

## 0. Scope & Method

This inspection was performed **without changing any project files**. The following sources were read:

### Project files inspected
- `backend/app/services/steam_client.py`
- `backend/app/models/steam_sync_state.py`
- `backend/app/services/scheduler_service.py`
- `backend/app/config.py`
- `backend/app/models/game.py`
- `backend/app/models/user.py`
- `backend/app/models/__init__.py`
- `backend/app/services/game_service.py`
- `backend/app/services/auth_service.py`
- `backend/app/database.py`
- `backend/create_db.py`
- `backend/app/main.py`
- `backend/app/routers/games.py`
- `backend/app/routers/auth.py`
- `backend/app/routers/users.py`
- `backend/tests/conftest.py`
- `backend/tests/test_game_service.py`
- `backend/requirements.txt`
- `requirements.txt` (root)

### Reference implementation inspected
- `dump_applist.py` from <https://github.com/Austrum-lab/steam-appdb> (master, 158 LOC / 184 lines) — fetched directly from GitHub.

### Environment checked
- Python: **3.12.2** (`.venv`)
- `steam` package: **1.4.4 already installed** in `.venv`
- Database layer: SQLAlchemy with `DATABASE_URL`; defaults to SQLite, PostgreSQL supported
- Migrations: **none** (no Alembic; schema created via `Base.metadata.create_all`)

---

## 1. `steam_client.py` — Fully implemented, but the wrong approach

| Method | Implementation | PICS-compatible? |
|---|---|---|
| `get_app_list()` | Calls `IStoreService/GetAppList/v1` (key-gated) | ❌ Explicitly forbidden by the task |
| `get_app_details()` | Calls `store.steampowered.com/api/appdetails`, one appid per request, `REQUEST_DELAY_SECONDS = 1.5` | ❌ Not PICS |
| `get_current_player_count()` | `ISteamUserStats/GetNumberOfCurrentPlayers/v1` | ✅ Keep (separate system) |
| `_throttle()`, `close()` | Session pacing / cleanup helpers | ✅ Reusable |

**Verdict:** There is **zero PICS functionality** in this file — no `anonymous_login()`, no `get_product_info()`, no `get_changes_since()`. It is the old `IStoreService` + `appdetails` pipeline.

**Recommendation:** Leave this file **untouched** for the existing store-details / player-count pipeline. Add a **new** PICS client beside it.

---

## 2. `steam_sync_state.py` — Model exists, but is dead code

The model already defines the correct columns:

- `last_change_number`
- `baseline_change_number`
- `scanned_to`
- `scan_status`
- `is_syncing`
- `last_sync_at`
- `last_error`
- `updated_at`

**Problems found:**

1. ❌ **Not imported in `backend/app/models/__init__.py`** → `Base.metadata.create_all()` never creates the `steam_sync_state` table.
2. ❌ Never referenced anywhere else in the codebase.
3. ⚠️ `is_syncing` (Boolean) is **not multi-process safe** — two uvicorn workers can both read `False` and start duplicate syncs. Needs an atomic `UPDATE ... WHERE is_syncing = false` (or a PostgreSQL advisory lock).
4. ⚠️ Missing runtime progress fields needed by the status endpoint (current batch, successful/failed request counters, scan start time). These can be added additively.

---

## 3. `scheduler_service.py` — Working; only needs a new job

- Uses APScheduler `BackgroundScheduler`.
- Started from FastAPI `lifespan` (non-blocking ✅).
- Existing jobs: `record_snapshots`, `update_new_games`.
- Uses `max_instances=1`, but that is **per-process only**.

**Missing:**
- A PICS incremental-sync job.
- A **DB-level lock** for multi-worker deployments.
- Note: in a multi-worker deployment every worker would schedule the same job → duplicate syncs. A DB lock (and/or a standalone worker process) is required.

---

## 4. Comparison: `dump_applist.py` vs. current project

| Feature | `dump_applist.py` | Current project | Gap |
|---|---|---|---|
| Anonymous login (5 retries, `EResult.OK`) | ✅ | ❌ | Implement |
| Batched `get_product_info` probe (5000/batch, 0.5 s pause) | ✅ | ❌ | Implement |
| Product type classification (`common.type.lower()`, default `unknown`) | ✅ | ❌ | Implement |
| Change-number tracking (`get_changes_since`) | ✅ | ⚠️ columns only | Implement |
| Baseline change number before first scan | ✅ | ❌ | Implement |
| Checkpointed id-space scan (100k chunks, resume) | ✅ | ⚠️ `scanned_to` column only | Implement |
| `force_full_app_update` handling | ⚠️ warns only | ❌ | Improve (safe recovery) |
| Retry + exponential backoff on requests | ❌ (login only) | ❌ | Add |
| Storage | JSON files (`all.json`, `meta.json`, per-type files) | PostgreSQL models | Adapt to DB |
| Transactional change-number save | ❌ (writes after probe) | ❌ | Improve |
| Removal / inactive handling | ❌ (never deletes) | ❌ | Add safely |
| Progress metrics (elapsed, failures, batch) | ❌ partial | ❌ | Add |
| Multi-process concurrency lock | ❌ (file-based only) | ❌ | Add |

### Good news — already scaffolded

`backend/app/config.py` **already contains all PICS constants**, mirroring `dump_applist.py`:

```python
STEAM_PICS_BATCH_SIZE = 5000
STEAM_PICS_BATCH_PAUSE_SECONDS = 0.5
STEAM_PICS_CHECKPOINT_APPIDS = 100_000
STEAM_PICS_SCAN_HARD_CEILING = 100_000_000
STEAM_PICS_AUTO_STOP_EMPTY_CHECKPOINTS = 2
STEAM_PICS_ANONYMOUS_LOGIN_ATTEMPTS = 5
STEAM_PICS_RETRY_BASE_SECONDS = 2.0
STEAM_PICS_RETRY_MAX_SECONDS = 30.0
STEAM_PICS_SYNC_INTERVAL_HOURS = 2
```

The design work for batching, checkpoints, scan termination and the 2-hour interval is **already done**.

### Other findings

- ✅ `Game` already has: `appid` (unique), `name`, `type`, `first_discovered_at`, `last_updated_at`.
- ❌ `Game` has no `is_active` / `last_seen_at` → needed for safe removal handling (additive columns).
- ✅ `steam==1.4.4` is installed in `.venv` on Python 3.12.2, but **not listed in `requirements.txt`**.
- ❌ **No Alembic / migrations** — project relies on `create_all()`. Existing databases need an additive migration script.
- ❌ **No admin role** — `User` has no `is_admin` / `role`. Admin endpoints need either a new column or an env-based admin allowlist.
- ✅ Tests use SQLite fixtures with a `get_db` dependency override — suitable for mocked PICS tests.

---

## 5. What can be reused (avoid unnecessary work)

| Do not rebuild | Reuse instead |
|---|---|
| Steam details pipeline | `steam_client.get_app_details` + `game_service.upsert_game` — leave untouched |
| Background scheduler | `scheduler_service` + APScheduler |
| Authentication | `get_current_user` JWT dependency (`auth_service.py`) |
| Game table | Existing `Game` model (additive columns only) |
| DB layer | `database.py`, `SessionLocal`, `Base` |
| PICS tuning constants | Already present in `config.py` |
| Product type source | PICS `common.type` (game / tool / dlc / application / music / video / demo / hardware / unknown) |

---

## 6. Missing functionality (implementation backlog)

1. **PICS client**: anonymous login, batched `get_product_info`, `get_changes_since`, retry with exponential backoff, request counters, type normalization.
2. **DB sync service**: bulk upsert (PostgreSQL `ON CONFLICT` + SQLite fallback), checkpoint persistence, transactional change-number save, safe removal handling, progress/status persistence.
3. **Bootstrap scan**: resumable id-space scan using `scanned_to`, checkpoint commits, auto-stop heuristic + hard ceiling, progress reporting.
4. **Incremental sync**: changes since last CN, affected AppIDs, insert/update, missing handling, CN saved only after successful commit, `force_full_app_update` recovery path.
5. **Concurrency control**: atomic DB lock; prevent duplicate simultaneous runs across processes.
6. **CLI commands**: `bootstrap`, `sync`, `status`.
7. **Scheduler job**: 2-hour incremental sync (configurable), non-blocking.
8. **Admin endpoints**: `GET /api/admin/steam-sync/status`, `POST /api/admin/steam-sync/run`, `POST /api/admin/steam-sync/bootstrap`, protected by auth + admin guard.
9. **Schema additions**: `SteamSyncState` registration + progress columns; `Game.is_active`, `Game.last_seen_at`, `Game.pics_miss_count`; `User.is_admin`; additive migration script.
10. **Tests** (mocked Steam): auth success/failure, discovery, classification, insert/update, duplicate prevention, CN tracking, incremental sync, failure recovery, checkpoint recovery, interrupted scan, removal handling, concurrency prevention, transaction safety.
11. **Documentation**: backend README covering PICS, dependencies, env, commands, resume, limitations.

---

## 7. Revised phase estimates

| Phase | Work | Minutes |
|---|---|---|
| 1 | DB foundation: register `SteamSyncState`, add `is_active` / `last_seen_at` / `pics_miss_count`, `is_admin`, additive migration script | 90–150 |
| 2 | PICS client: anonymous login, batched `get_product_info`, retries/backoff, type classification | 240–360 |
| 3 | Sync service: bulk upsert, checkpoint persistence, transactional CN save, removal handling, status/progress | 240–360 |
| 4 | CLI commands: bootstrap scan, incremental sync, status | 120–180 |
| 5 | Scheduler job + multi-process DB lock + admin endpoints | 180–300 |
| 6 | Tests (mocked Steam), ~15 scenarios | 240–360 |
| 7 | Docs + real PICS smoke test + final verification | 150–240 |

**Core total: ~1,260–1,950 minutes**

### Revised estimate (with debugging buffer)

> ## 🕐 ~1,500 – 2,300 minutes (~25–38 hours, ~4–6 working days)
>
> **Single realistic number: ~1,900 minutes (~32 hours).**

### Optional add-ons

| Add-on | Extra time |
|---|---|
| Introduce Alembic properly | +120–240 min |
| Full `is_admin` role system + admin guard | +60–120 min |

---

## 8. Key risks / decisions required before implementation

1. **Admin auth** — no admin concept exists. Choose: add `is_admin` column, or use an `ADMIN_EMAILS` env allowlist. (Recommendation: both — `is_admin` flag with env allowlist fallback for bootstrap.)
2. **Migrations** — no Alembic. Recommendation: a small additive SQL/Python migration script (faster, lower risk) instead of introducing Alembic.
3. **Multi-process scheduler** — recommended architecture: standalone worker (`python -m app.scripts.steam_pics_worker`) + DB lock, rather than running the scan inside every uvicorn worker.
4. **PostgreSQL vs SQLite upsert** — production needs `ON CONFLICT`; tests run on SQLite. Plan a dialect-aware bulk upsert with a merge fallback.
5. **Real network check** — `steam 1.4.4` is installed and expected to work on Python 3.12, but `anonymous_login()` must be smoke-tested against Steam. This sandbox may block Steam traffic.

---

## 9. Conclusion

The scaffold is approximately **35–40% ready**:

- ✅ Model for sync state (needs registration + progress columns)
- ✅ PICS tuning constants
- ✅ Scheduler infrastructure
- ✅ Auth dependencies
- ✅ `Game` model with discovery timestamps

The actual **PICS collector is genuinely missing**. Based on the existing code, the realistic implementation estimate is:

> **~1,900 minutes (~32 hours), with a range of ~1,500–2,300 minutes.**

---

*End of report. No project files were modified during this inspection.*
