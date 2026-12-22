# AppDB Catalog Integration — Implementation Report (Phases A + B)

Date: 2026-12-26 · Baseline: 149 tests → **181 tests passing (32 new)**

## What was implemented

### Phase A — catalog source
- **`backend/app/services/appdb_catalog.py` (new)**
  - Fetches only `https://raw.githubusercontent.com/Austrum-lab/steam-appdb/master/data/game.json` (10 MB, `[{appid, name}]`).
  - HTTP timeout (60 s), 3 attempts, exponential backoff (1 s → 15 s), `AppdbCatalogError` with URL + cause.
  - Validation before anything trusts the data: top-level list, positive **int** appid (bools excluded), non-empty string name, **first-occurrence-wins** duplicate handling, floor of **100,000** valid entries (truncation/corruption guard).
  - Freshness via GitHub commits API (`path=data/game.json`): logged, **warning when >48 h old**; failure of the freshness check is advisory only (import proceeds, warning logged).
  - Stale/invalid source is never removal evidence — the module has no removal semantics at all.
- **`backend/app/scripts/seed_catalog.py` (new)**
  - `--dry-run`, `--batch-size` (default 500), idempotent **insert-only** upsert batches.
  - Existing rows are never updated: verified names/prices/descriptions, `is_active`, and all PICS lifecycle fields (`last_seen_at`, `pics_miss_count`, `first_discovered_at`, `last_updated_at`) stay untouched; upstream names are never written over store names.
  - New rows: `type="game"`, `fetch_success=False`, `last_fetched_at=seed time`, prices NULL (progressive hydration fills them later).
  - Validate-before-write (invalid source ⇒ zero writes); per-batch commit with rollback of the in-flight batch on failure; summary: `fetched / valid / inserted / already-existing / skipped / failed`.
- **`backend/app/config.py` (edit)** — `STEAM_CATALOG_SOURCE` (default `appdb`; set `getapplist` when a Web API key exists), `APPDB_GAME_JSON_URL`, `APPDB_COMMITS_API_URL`, `APPDB_STALE_AFTER_HOURS=48`, `APPDB_MIN_VALID_ENTRIES=100_000`, HTTP knobs, `SEED_BATCH_SIZE=500`.

### Phase B — delta sync
- **`backend/app/scripts/update_new_games.py` (edit)**
  - `_discover_app_list()`: `appdb` (default, keyless) or `getapplist` (existing keyed path intact).
  - Upstream appids absent from DB → verified with the existing `fetch_app_details` (retries/429/Retry-After/pacing intact):
    - **FOUND** → `upsert_game` (store data authoritative; upstream name never written)
    - **NOT_AVAILABLE** → existing miss-TTL cache
    - **TRANSIENT_ERROR** → not cached, retried next cycle
  - Additive only: no removal/deactivation path exists; a stale upstream just logs its warning.
  - Source fetch failure aborts before any write.

### Phase B — progressive hydration
- **`backend/app/scripts/record_snapshots.py` (edit)**
  - On the **primary-country FOUND probe**, rows with `fetch_success` falsy (seeded/unverified) are fully hydrated via `upsert_game` — **the same `appdetails` request as the price probe, zero extra requests or pacing**. Already-verified rows are never re-hydrated (price probe only).
  - Rotation now orders by store-probe LRU (`coalesce(last_fetched_at, epoch)` → last player snapshot → id). Every successful or NOT_AVAILABLE probe bumps `last_fetched_at`, so store-less rows rotate to the back instead of permanently occupying the pass head (without this, ≥300 never-hydrated rows would stall hydration at 229k scale). TRANSIENT changes **no state** (stays at the head for immediate retry).
  - Free-game zero-baseline and missing-price (`price_skipped`) behavior preserved; NOT_AVAILABLE/TRANSIENT never deactivate or reject; `is_active`/PICS fields are never written here.
  - New stat `hydrated` in the pass log.

## Files changed

| File | Status |
|---|---|
| `backend/app/config.py` | modified (+22) |
| `backend/app/services/appdb_catalog.py` | **new** |
| `backend/app/scripts/seed_catalog.py` | **new** |
| `backend/app/scripts/update_new_games.py` | modified (+38) |
| `backend/app/scripts/record_snapshots.py` | modified (+68) |
| `backend/tests/test_appdb_catalog.py` | **new** (14 tests) |
| `backend/tests/test_seed_catalog.py` | **new** (9 tests) |
| `backend/tests/test_update_new_games.py` | modified (+4 tests) |
| `backend/tests/test_record_snapshots.py` | modified (+5 tests) |

**Untouched (verified via `git status`):** all PICS files (`pics_client.py`, `steam_pics_sync.py`, `steam_sync_models.py`, `steam_game_service.py`, `dump_applist.py`), `game_service.py`, all models, **zero migrations**, scheduler intervals (15 min / 6 h), routers, `fetch_all_games.py`.

## Tests added (32)

- `test_appdb_catalog.py` (14): valid parse, non-list/malformed JSON rejection, invalid entries skipped (bad appids, empty names, non-dicts), duplicates first-wins deterministic, truncation floor, retry-then-success, clear failure after attempts, stale-source warning (advisory), fresh source, freshness-failure advisory, freshness skippable.
- `test_seed_catalog.py` (9): dry-run writes nothing, unverified row shape, summary counts, repeat-seed no duplicates, second-seed already-existing counts, verified/existing row fully preserved (incl. PICS fields), invalid source ⇒ zero writes, batch failure ⇒ rollback + report + clean idempotent re-run, `steam_sync_state` untouched.
- `test_update_new_games.py` (+4): appdb discovery inserts store-verified rows (upstream name never used), removed-from-upstream game stays active/untouched, stale upstream is additive-only, source failure aborts cleanly.
- `test_record_snapshots.py` (+5): unverified → hydrated on FOUND (same request still writes the price snapshot), verified rows not re-hydrated, NOT_AVAILABLE rotates out but stays active/unverified, TRANSIENT changes nothing and retries next pass, hydration never touches PICS lifecycle fields.

## Test results

```
python -m pytest backend/tests -q
181 passed, 364 warnings in 71.97s        # 149 baseline + 32 new
```
All warnings are pre-existing `datetime.utcnow()` deprecations. `test_steam_games.db` reverted after runs.

## Rotation math (recalculated against the implementation)

- 229,844 ÷ 300 per pass = 766.15 → **767 passes × 15 min = 191.75 h ≈ 8.0 days** — the 767-pass / 8-day estimate is **correct**.
- Per pass: 300 games × (1 player + 1 price probe) × 1.5 s pacing = 900 s = exactly the 15-min window. Adding network RTT, real passes take ~17–19 min and the scheduler skips overlapping runs — total work is invariant, so a full cycle is realistically **≈9 days**, whatever the cap.
- One `appdetails` probe per appid = 229,844 × 1.5 s ≈ **4.0 days** of pure request time. The earlier **86-day figure was an arithmetic error**; hydration reuses the price probe, so full metadata hydration completes inside the same rotation with **zero extra requests**.
- The seed itself makes no store requests: ~460 batches of 500 → seconds to minutes.

## Exact commands

```bash
# 1) Backup (before any real import)
cp backend/steam_games.db backend/steam_games.backup-$(date +%Y%m%d).db
# PostgreSQL deployments:  pg_dump "$DATABASE_URL" > backup.sql

# 2) Dry run — fetch + validate upstream, write nothing
cd backend
python -m app.scripts.seed_catalog --dry-run

# 3) Seed (idempotent; safe to re-run after interruption)
python -m app.scripts.seed_catalog

# 4) Delta sync (also the scheduled 6h job; add-only)
python -m app.scripts.update_new_games

# 5) Verification
python -c "import sqlite3; c=sqlite3.connect('steam_games.db'); print('rows', c.execute('select count(*) from games').fetchone()[0]); print('unverified', c.execute('select count(*) from games where fetch_success=0').fetchone()[0]); print('active games', c.execute(\"select count(*) from games where is_active=1 and type='game'\").fetchone()[0]); print('pics state', c.execute('select last_change_number, scanned_to from steam_sync_state').fetchall())"
python -m pytest ../backend/tests -q   # from repo root: python -m pytest backend/tests -q
git status --short                     # expect only the 9 files above
```
No live 229k import and no live hydration were executed during implementation.

## Remaining risks

1. **No license on upstream `steam-appdb`** — legal risk for production use; contact the author (draft request recommended in the investigation report §8.3) before going live.
2. **Single-source discovery** — without `STEAM_API_KEY` the upstream snapshot is the only new-appid channel; an upstream outage halts *discovery only* (existing catalog, snapshots and API keep working; validation floor + 48 h stale warning guard integrity).
3. **Rotation ordering change** — store-probe LRU added as primary key; all 149 pre-existing tests pass, but real-scale behavior (229k rows) should be observed on the first passes after a real seed.
4. **`last_fetched_at` semantics broadened** — now "last store appdetails probe (successful or store-missing)"; a future Phase-4 stale-details refresh must not read it as "full details fetched".
5. **Hydration window** — ~8–9 days until every seeded row has verified name/description/price; until then most rows show seed names and NULL prices (by design).
6. **GitHub commits API is unauthenticated** (60 req/h/IP) — heavy manual testing can make freshness "unknown"; advisory only, never blocks.
7. **Store-less rows are re-probed once per full rotation** (by design, LRU) — bounded cost, no deactivation ever results.
