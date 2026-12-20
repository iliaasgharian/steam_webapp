# Store API Phase 1–3 Implementation Report

**Date:** 2026-12-26
**Scope:** Reduce dependency on anonymous Steam PICS login by adopting the
Steam Store API (game details / regional pricing) and the Current Players API
(player counts), with resilient HTTP handling, snapshot history in PostgreSQL,
and PICS kept intact as an optional future data source.

**Status:** Phases 1–3 implemented and tested. Full suite **149 passed**
(baseline 98 → +51 new tests). Migration executed against the dev database.
Phase 4 (multi-country expansion, retention, PICS re-enablement) undecided.

**Approval:** User approved "Phases 1–3, US/USD primary" before any code was
written. The plan itself was reviewed first; no files were modified during the
inspection phase.

---

## 1. Constraints honored

- PICS code untouched byte-for-byte: `pics_client.py`, `steam_pics_sync.py`,
  `steam_pics_scanner.py`, and the `pics_sync` / `pics_scanner` /
  `pics_smoke_test` CLIs. No scheduler job added for PICS.
- PICS synchronization algorithm, change-number handling, database records and
  recovery implementation unchanged. `SteamSyncState.last_change_number`
  remains owned exclusively by PICS; the store path never writes it.
- No new tables. Exactly **one additive column** (`price_snapshots.country`)
  and **one additive index** (`player_snapshots (game_id, recorded_at)`).
- Scheduler intervals unchanged (`record_snapshots` 15 min,
  `update_new_games` 6 h).
- No live Steam API calls were made during development; all tests mock HTTP.

---

## 2. Existing architecture summary (what was reused)

| Layer | Existing asset | Reused how |
|---|---|---|
| Models | `games` (price columns in cents, `type`, `is_active`, `fetch_success`, `last_fetched_at`), `price_snapshots`, `player_snapshots`, `steam_sync_state` | All kept; snapshots tables gained only the `country` column / composite index |
| API client | `SteamClient` (GetAppList, appdetails, GetNumberOfCurrentPlayers) | Rewritten internals; public `get_app_list` / `get_app_details` signatures preserved so `fetch_all_games.py` still works |
| Business logic | `game_service.upsert_game`, `_extract_price` | Unchanged; `record_snapshots` now calls `_extract_price` so one parser serves both paths |
| Scripts | `fetch_all_games`, `update_new_games`, `record_snapshots` | `update_new_games` + `record_snapshots` rewritten; `fetch_all_games` untouched |
| Scheduler | APScheduler, 2 jobs, started from FastAPI lifespan | Untouched — jobs call the same `main()` entry points |
| Migrations | Hand-rolled idempotent pattern (`migrations/steam_pics_phase1.py`) | New `migrations/store_snapshots_phase1.py` follows it exactly |
| Read API | `/api/games`, `/{appid}`, `/{appid}/players` | Added `/{appid}/price-history`; fixed the `/players` range filter |
| Tests | conftest throwaway SQLite, `unittest.mock`, no `requests-mock` dependency | Same patterns; HTTP fakes hand-rolled |

### Known gaps found during inspection (now addressed)

1. `get_app_list()` did not paginate — `IStoreService/GetAppList` caps a page
   at 50 000 entries (`maxcount`), so a full catalog fetch was likely
   truncated **silently**.
2. `SteamClient` had no retry/429/timeout handling; `RequestException` was
   swallowed per appid with no distinction between "no store page" (permanent)
   and "request failed" (retryable).
3. `record_snapshots.py` used raw `requests` (duplicate code path), iterated
   **every** row with no type/active filter, no rotation cap, and no
   free/missing-price handling.
4. At `REQUEST_DELAY_SECONDS=1.5` and 2 requests/game (≈3 s/game), a 15-min
   window fits only **~300 games** — a 50 k+ catalog would take days per full
   pass. Rotation + cap fixes this.
5. `update_new_games` re-probed the same unresolvable appids every cycle.
6. `GET /{appid}/players` accepted a `range` param but never applied it.
7. No price-history endpoint existed (`PriceSnapshot` was imported in
   `games.py` but unused).

---

## 3. Phase 1 — API client hardening

**Files:** `backend/app/services/steam_client.py` (rewritten),
`backend/app/config.py` (new constants).

### Transport policy

Every request goes through `_request_json()`:

- Exponential backoff with ±20 % jitter (`STEAM_HTTP_BACKOFF_BASE_SECONDS=1.0`,
  cap `60.0`), max **4 attempts** (`STEAM_HTTP_MAX_ATTEMPTS`).
- **429**: honors the `Retry-After` header, capped at
  `STEAM_HTTP_RETRY_AFTER_CAP_SECONDS=120.0` (HTTP-date form falls back to
  backoff).
- **5xx / timeout / connection error / malformed JSON**: retried.
- **Other 4xx**: *not* retried (permanent for those URL/params) — returns
  `None` immediately with one warning.
- Never raises for transport problems; callers classify the `None`.

### Structured per-appid outcome

```python
class AppDetailsOutcome(Enum):
    FOUND = "found"                      # success: true  -> details dict
    NOT_AVAILABLE = "not_available"      # success: false -> no store page (permanent)
    TRANSIENT_ERROR = "transient_error"  # failed after retries (retry next cycle)
```

`fetch_app_details(appid, cc="us") -> (outcome, data|None)` also treats a
payload **without** a `success` key as transient — an unexpected shape must
never be mistaken for "no such app".

### Pagination

`get_app_list(max_count=50000)` follows `last_appid` pages, deduplicates by
appid, and **raises `RuntimeError` if any page fails** rather than returning a
silently truncated catalog (both on first-page failure and mid-pagination
failure).

### Backward compatibility

- `get_app_details(list[int], cc="us") -> dict[int, dict]` kept as a
  convenience wrapper returning `FOUND` entries only — `fetch_all_games.py`
  unchanged.
- `get_current_player_count(appid) -> int | None` now returns `None` on
  failure/`result != 1` instead of raising (callers already treated both as
  "skip").

---

## 4. Phase 2 — snapshot pipeline

**Files:** `backend/app/scripts/record_snapshots.py` (rewritten),
`backend/app/models/price_snapshot.py`, `backend/app/models/player_snapshot.py`,
`backend/migrations/store_snapshots_phase1.py` (new),
`backend/app/config.py`.

### Rotation and scale

- `_rotation_query()` selects active games whose type is in
  `SNAPSHOT_GAME_TYPES=("game",)` **or NULL** (PICS-only rows, assumed games),
  ordered by **oldest last player-snapshot first**, capped at
  `SNAPSHOT_MAX_GAMES_PER_PASS=300`.
- A large catalog is therefore covered over several 15-min intervals instead
  of overrunning one window; dropped work (crash/rollback) is naturally redone
  because rotation keys off the snapshots themselves.
- Commits batch every `COMMIT_EVERY=50` processed games; one failing game is
  caught, counted (`exceptions`), rolled back and cannot kill the pass.

### Price semantics

| Case | Snapshot row | `games.price_*` |
|---|---|---|
| `price_overview` present | `(initial, final, discount, currency)` deduped per `(game_id, country)` | Updated **only** for the primary region (`STEAM_STORE_PRIMARY_CC="us"`) |
| Free game, no `price_overview` | one-off baseline `(0, 0, 0, currency=NULL)` | untouched |
| Paid game, no `price_overview` | none (`price_skipped` counter) | untouched — no invented prices |
| `success: false` | none (`not_available` counter) | untouched |
| Transient error | none (`transient` counter) | untouched |

Multi-country: one probe per entry in `[STEAM_STORE_PRIMARY_CC,
*STEAM_STORE_CC_EXTRA]` (deduped, lowercased). Extra countries get their own
snapshot rows but never write `games.price_*`.

### Migration — executed

```
$ python -m migrations.store_snapshots_phase1      # from backend/
Store snapshot migration complete (target: sqlite:///./steam_games.db)
  price_snapshots: country
  player_snapshots: ix_player_snapshots_game_recorded

$ (second run)
Schema already up to date — nothing to do.
```

- `price_snapshots.country VARCHAR NOT NULL DEFAULT 'us'` — existing rows
  backfilled with `'us'` (the only region recorded so far).
- `ix_player_snapshots_game_recorded (game_id, recorded_at)` — matches the
  model, speeds up both the rotation query and range filters.
- Additive + idempotent; existing data verified (13 games preserved).

---

## 5. Phase 3 — catalog maintenance and read API

**Files:** `backend/app/scripts/update_new_games.py` (rewritten),
`backend/app/routers/games.py`, `backend/app/schemas/game.py`.

### Miss-TTL cache

- `_store_misses: dict[appid, timestamp]` (process-local, module-level).
- Appids answered `success: false` are remembered for
  `STEAM_STORE_MISS_TTL_HOURS=168` (7 days) so each 6-h cycle stops
  re-probing appids that have no store page.
- **Transient failures are deliberately not cached** — they retry next cycle.
- A later `FOUND` clears the entry. Restart re-learns the cache cheaply
  (bounded waste, no migration).

### Read API

- **New** `GET /api/games/{appid}/price-history?range=24h|7d|30d|all&country=us`
  — ascending order, `country` filters one region (case-insensitive), returns
  `PriceSnapshotOut` (`recorded_at`, prices, `currency`, `country`).
- **Fixed** `GET /api/games/{appid}/players?range=...` — the window is now
  actually applied (`24h`/`7d`/`30d` cutoffs, `all` uncapped) via the shared
  `_range_cutoff()` helper.

---

## 6. Data flow (as implemented)

```text
[Catalog — every 6 h, update_new_games]
  GetAppList (paginated, key) ──► diff vs games.appid ──► new appids
      └─► fetch_app_details(appid):
            FOUND           ──► upsert_game() → games + genres/categories/companies
            NOT_AVAILABLE   ──► miss-TTL cache (no row, re-probe after 7 days)
            TRANSIENT       ──► not cached, retried next cycle

[Snapshots — every 15 min, record_snapshots]  (rotation: oldest first, cap 300)
  for each active game (type='game' or NULL):
      GetNumberOfCurrentPlayers ── result==1 ──► PlayerSnapshot insert
      appdetails (primary cc [+ each extra cc]):
          price_overview      ──► dedup (game_id, country) → PriceSnapshot on change
          primary cc          ──► also refreshes games.price_*
          free, no overview   ──► one-off (0,0,0) baseline
          paid, no overview   ──► skipped (price_skipped)
          429/5xx/timeout     ──► retried inline, then counted (transient)

[Reads]
  GET /api/games                 ──► games (primary-cc display price)
  GET /api/games/{appid}         ──► game detail
  GET /api/games/{appid}/players ──► player_snapshots (range applied)
  GET /api/games/{appid}/price-history ──► price_snapshots (range + country)

[PICS — untouched, manual CLI only, optional future enrichment]
  python -m app.scripts.pics_sync | pics_scanner ──► SteamSyncState / upsert_products
```

---

## 7. Test results

**Full suite: 149 passed** (was 98; +51). No live network in any test.

| File | Tests | Covers |
|---|---|---|
| `test_steam_client.py` | 20 | 429 + `Retry-After` honored & capped, 5xx/timeout/malformed-JSON retries, no retry on 4xx, attempt counts, jitter range, `NOT_AVAILABLE` vs transient classification, cc parameter, app-list pagination + truncation refusal, player-count result codes |
| `test_record_snapshots.py` | 14 | snapshot written + `games.*` updated, dedup on unchanged price, price change appends, free baseline once, unpriced paid skipped (display price preserved), NOT_AVAILABLE/transient don't abort, players recorded only when available, type/is_active/NULL-type filters, cap, rotation order, per-country snapshots & dedup, one-game failure isolation |
| `test_update_new_games.py` | 6 | insert on FOUND, known appid not probed, miss cached & not re-probed, transient retried next cycle, TTL expiry clears miss, cache isolation between tests |
| `test_price_history.py` | 9 | ascending order, `range` cutoffs, `range=all`, `country` filter, 404/422, empty result, `/players` range applied (old excluded) |
| `test_store_snapshots_migration.py` | 2 | legacy DB gains `country` + index, existing rows preserved/backfilled, idempotent re-run, fresh-DB path |

All remaining warnings are the pre-existing `datetime.utcnow()` deprecation
notes (project-wide, unrelated to this change).

---

## 8. Risks and limitations (accepted / open)

| # | Item | Status |
|---|---|---|
| 1 | **Scale:** 300 games/pass at ~3 s/game ≈ full 15-min window | Mitigated by rotation + cap; raise `SNAPSHOT_MAX_GAMES_PER_PASS` only if pacing allows |
| 2 | **`STEAM_API_KEY` required** for GetAppList; not set in this shell | **Open prerequisite** — docker-compose already passes `${STEAM_API_KEY}` |
| 3 | GetAppList 50 k truncation | Fixed (pagination + refusal to return partial lists); verify real count on first keyed run |
| 4 | 429/IP throttling if pacing too aggressive | Backoff + `Retry-After` + cap; pacing unchanged at 1.5 s |
| 5 | `success:false` vs transient conflation | Fixed by three-way outcome; miss cache resets on process restart (bounded waste) |
| 6 | VAT differs per `cc`; JPY has no minor units; no FX conversion | Amounts stored exactly as Steam reports them per region — cross-country comparison is not currency-normalized |
| 7 | Free games have no `price_overview` | One-off zero baseline; history stays flat unless the game goes paid (captured as a change) |
| 8 | Player-table growth (~96 rows/day/game at 15-min cadence) | Rotation already reduces effective frequency for large catalogs; retention job left to Phase 4 |
| 9 | `games.price_*` is single-currency (primary region only) | By design; multi-region history lives in `price_snapshots.country` |
| 10 | PICS login still failing server-side (`ServiceUnavailable (20)`) | Store path replaces its catalog role; PICS re-enablement remains a guarded Phase 4 decision |
| 11 | `/players` range now narrows responses (was silently "all") | Behavior change, but the param was already documented — old default `24h` unchanged |
| 12 | Miss cache is in-memory (lost on restart) | Accepted: re-learning costs one cycle; a tiny table remains a Phase 4 option if it ever matters |

---

## 9. Files changed

**Modified (8):**
- `backend/app/config.py` — `STEAM_STORE_PRIMARY_CC`, `STEAM_STORE_CC_EXTRA`, HTTP retry knobs, `SNAPSHOT_MAX_GAMES_PER_PASS`, `SNAPSHOT_GAME_TYPES`, `STEAM_STORE_MISS_TTL_HOURS`
- `backend/app/services/steam_client.py` — retry transport, outcomes, pagination, `cc`
- `backend/app/scripts/record_snapshots.py` — rotation, filters, dedup, free/missing handling
- `backend/app/scripts/update_new_games.py` — miss-TTL cache, outcomes
- `backend/app/models/price_snapshot.py` — `country` column
- `backend/app/models/player_snapshot.py` — composite index
- `backend/app/routers/games.py` — `/price-history` endpoint, `/players` range
- `backend/app/schemas/game.py` — `PriceSnapshotOut`, `PriceHistoryResponse`

**Added (6):**
- `backend/migrations/store_snapshots_phase1.py` (executed, idempotent)
- `backend/tests/test_steam_client.py`
- `backend/tests/test_record_snapshots.py`
- `backend/tests/test_update_new_games.py`
- `backend/tests/test_price_history.py`
- `backend/tests/test_store_snapshots_migration.py`

**Untouched:** all PICS services/CLIs, `fetch_all_games.py`, `game_service.py`,
`scheduler_service.py`, `main.py`, `docker-compose.yml`, all other routers and
models.

---

## 10. Phase 4 options (not started, each independently decidable)

1. Extra-country tracking (`STEAM_STORE_CC_EXTRA=["de","gb",...]`) — more
   appdetails requests per game per pass; rate-limit pressure scales linearly.
2. Snapshot retention/downsampling job (DELETE-only, no schema change).
3. Stale-details refresh job for `games.last_fetched_at` older than N days.
4. `type='game'` filter on `GET /api/games` (behavior change — DLC rows would
   otherwise appear if a backfill created them).
5. PICS re-enablement as guarded enrichment (rename/new-app detection via
   change numbers) once `ServiceUnavailable (20)` clears.
6. Tiny `store_miss` table if the in-memory TTL cache ever proves insufficient.

## 11. How to run

```bash
# from backend/
export STEAM_API_KEY=...            # required for the app list
python -m migrations.store_snapshots_phase1   # already run once; idempotent
python -m app.scripts.update_new_games        # catalog delta (6-h job)
python -m app.scripts.record_snapshots        # snapshot pass (15-min job)
python -m pytest ../backend/tests -q          # 149 passed
```

PICS remains available as manual CLIs (`python -m app.scripts.pics_sync`,
`python -m app.scripts.pics_scanner`) and is intentionally not scheduled.
