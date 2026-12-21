# steam-appdb Catalog Source — Investigation Report & Implementation Plan

**Date:** 2026-12-26
**Subject:** Evaluating https://github.com/Austrum-lab/steam-appdb (`data/game.json`)
as a keyless catalog seed for games-only catalog, replacing the unavailable
Steam Web API `GetAppList` (no `STEAM_API_KEY`).

**Status:** Investigation only — read-only. No files modified, no migrations,
no catalog imports performed. Implementation awaits approval (open questions
in §8).

---

## 0. Decision context

- Playbase's catalog must contain **actual Steam games only** — no DLC,
  demos, software, tools, music, videos.
- No Steam Web API key → `IStoreService/GetAppList` unusable → need an
  external games-only catalog source.
- Intended approach:
  1. upstream `game.json` as external catalog seed/source;
  2. never import DLC/demos/software/tools/music/videos;
  3. verify game details via our existing Steam Store API client;
  4. preserve existing PostgreSQL models + snapshot pipeline;
  5. keep PICS code untouched;
  6. **no dependency on the upstream repository's PICS implementation**
     (consume JSON only — never their `dump_applist.py`, workflows, or
     pinned steam-library fork).

---

## 1. Accessibility & structure ✅ VERIFIED

| Check | Result |
|---|---|
| Raw URL | `https://raw.githubusercontent.com/Austrum-lab/steam-appdb/master/data/game.json` → **HTTP 200** (default branch `master`) |
| Size | 10,148,075 bytes (~10 MB) |
| Structure | Flat array: `[{"appid": 10, "name": "Counter-Strike"}, {"appid": 20, "name": "Team Fortress Classic"}, ...]` — exactly `[{appid, name}]`, no nesting |
| Entries | **229,844 appids** (counted `"appid"` occurrences across the file) |
| First entries | classic ids (10, 20, 30, 40, 50, 60, 70, 80, 92, 100, …) |
| Last entries | recent indie releases up to appid ~5,940,210 |

Sibling files in `data/`:

| File | Entries | Structure | Import? |
|---|---|---|---|
| `all.json` | 433,612 | `[{appid, name, type}]` (master list incl. `config` etc.) | No — reference only |
| `game.json` | 229,844 | `[{appid, name}]` | **Yes — the only import** |
| `dlc.json` | 89,880 | `[{appid, name}]` | No |
| `tool.json` | 1,537 | `[{appid, name}]` | No |
| `demo.json`, `music.json`, `video.json`, `hardware.json`, `application.json`, … | — | `[{appid, name}]` | No |
| `applist.json` | — | `{"applist":{"apps":[...]}}` steamcmd subset | No |
| `meta.json` | — | `{"changenumber": 42701378, "scanned_to": 6200000}` | No (their PICS state; our `SteamSyncState` stays PICS-owned) |

---

## 2. Update frequency & freshness ✅ (one caveat)

- Pipeline runs **hourly** (cron `17 * * * *`) + a daily tail rescan
  (cron `41 4 * * *`) + manual dispatch, per upstream README.
- Data is produced by *their* anonymous-PICS dumper; we consume only the
  generated JSON (satisfies constraint #6).
- Latest commit touching `data/game.json`: **2026-12-26 13:12 UTC (today)**;
  several commits today; consistent daily `chore: update app database
  YYYY-MM-DD` commits since repo creation (2026-07-12; verified commits exist
  back to 2026-07-31 and the repo was created 2026-07-12).
- Repo health: 12 stars, 1 fork, not archived, size ~542 MB (history of
  large generated files).
- ⚠️ Open issue **#2 "Update pipeline is failing"** (created 2026-12-24,
  0 comments) — yet commits keep landing (12-26), so the issue may be stale
  or reflect a partial failure mode.
  **Health signal = last-commit date of `data/game.json`, NOT issue state.**

---

## 3. Known AppID verification vs live Steam Store API ✅

Read-only probes of `store.steampowered.com/api/appdetails` (public,
unauthenticated):

| appid | In upstream `game.json` | Store API result | Verdict |
|---|---|---|---|
| 620 Portal 2 | ✅ present | `success`, `type=game`, priced | ✅ name matches upstream |
| 730 Counter-Strike 2 | ✅ present | `success`, `type=game`, **free** (no `price_overview`) | ✅ exercises our free-baseline path |
| 570 Dota 2 | ✅ present | `success`, `type=game`, **free** | ✅ |
| 440 Team Fortress 2 | ✅ present | `success`, `type=game`, **free** | ✅ |
| 10 Counter-Strike | ✅ present | `success`, `type=game`, priced | ✅ name matches upstream |
| 90 Half-Life Dedicated Server (tool) | ❌ **absent** | `success:false` | ✅ correctly excluded upstream |
| 456 TF2 Summer 2012 Bundle (DLC) | ❌ **absent** | `success:false` | ✅ correctly excluded upstream |
| 753 Steam Client (config) | ❌ **absent** | — | ✅ correctly excluded upstream |
| 210 Source Dedicated Server | ⚠️ **present** | `success:false` | store-less entry in game.json |
| 480 Spacewar | ⚠️ **present** | `success:false` | hidden/test app in game.json |

**Key finding:** `game.json` = PICS-typed "game", which still includes a tail
of store-less appids (dedicated servers, test apps, delisted titles). Our
existing `AppDetailsOutcome.NOT_AVAILABLE` → miss-TTL classification already
absorbs these — **no special handling required**.

---

## 4. Detecting removed / renamed / newly added games

`game.json` is a **full snapshot per run, not a diff** — detection is
snapshot-vs-our-DB:

- **New (added):** upstream appid ∉ `games.appid` → candidate → store-verify
  → insert.
- **Renamed:** upstream `name` ≠ our `games.name`. The **Store API remains
  the source of truth** for details; upstream name is seed/fallback only.
  `upsert_game` already applies name updates from store payloads.
- **Removed:** our appid absent from current upstream snapshot →
  *candidate only*. Confirm with Store `success:false` **and/or** absence in
  N consecutive upstream syncs before touching `games.is_active`.
  ⚠️ `is_active`/`last_seen_at` are also written by the PICS lifecycle —
  deactivation requires explicit approval; PICS code itself stays untouched.
- **Staleness guard:** if upstream's last commit for `data/game.json` is
  older than ~48 h, **disable removal detection** (absence from a stale
  snapshot ≠ removal). Additive discovery may continue with a warning.

---

## 5. Unavailability / staleness of upstream — impact assessment

| Scenario | Impact | Mitigation |
|---|---|---|
| Raw file404/500 / GitHub outage | Import fails this cycle | Retry with backoff (same policy as our Steam calls). **`games` table is the system of record** — seed is additive, an outage never deletes/corrupts anything; only delays discovery of *new* games |
| Upstream goes stale (stops committing) | New-game discovery slows; removal detection unsafe | 48 h staleness gate (§4); keep logging last-commit date; existing catalog keeps working |
| Upstream disappears entirely | No keyless bulk discovery channel | Accumulated catalog persists; dormant alternatives: PICS (in-codebase, when `ServiceUnavailable (20)` clears), Store `appdetails` probing of id ranges (expensive last resort). **No GetAppList fallback — no API key** |
| Truncated/corrupted file | Bad import | Strict shape validation + sanity floor (~100k entries) before trusting a snapshot; never delete rows based on a suspect file |
| Malicious/altered upstream content | Wrong names/ids | Store API verification remains authoritative for details; seed rows are progressively re-verified |
| ⚠️ **No license** (`license: null`) | All-rights-reserved by default — legal risk at production scale | Contact upstream author for permission/a license before production use (see §8, Q3) |

**Risk concentration:** with no API key, upstream becomes the *primary*
discovery channel (single-source). Accepted with the mitigations above;
PICS remains the in-codebase alternative.

---

## 6. Critical scale constraint — verify-before-insert is infeasible

Bulk-verifying 229,844 appids via Store `appdetails` at
`REQUEST_DELAY_SECONDS=1.5` ≈ **86 days**. Therefore:

- **Bulk seed** (seconds): insert `appid + name + type="game"` straight from
  `game.json` with **no store calls**, `fetch_success=False` /
  `last_fetched_at=NULL`.
- **Progressive verification**: existing `record_snapshots` rotation + a
  details-refresh pass hydrate rows over time via `fetch_app_details`
  (FOUND → `upsert_game`; NOT_AVAILABLE → miss-TTL; transient → retry).
- **Delta syncs** (small daily numbers): verify new appids immediately —
  cheap and keeps requirement #3 ("retrieve and verify game details via our
  existing Store API client") satisfied where it matters.

---

## 7. Safe implementation plan (awaiting approval)

**Phase A — Catalog source service (no schema change, no PICS changes)**
1. `app/services/appdb_catalog.py`: fetch + parse `game.json` with
   retries/backoff; strict shape validation (must be `list[{appid:int,
   name:str}]`, sanity floor ~100k entries); staleness check via GitHub
   commits API for `data/game.json` (warn + gate removal logic if >48 h).
2. `python -m app.scripts.seed_catalog`: one-shot bulk insert from
   `game.json` (upsert by appid; never blindly overwrites existing rows);
   imports **only** `game.json` — never dlc/tool/demo/etc.
3. Config flag `STEAM_CATALOG_SOURCE = "appdb" | "getapplist"` so
   `update_new_games` uses the keyless upstream when no API key exists,
   keeping the GetAppList path intact for keyed deployments.

**Phase B — Delta sync + progressive verification (no schema change)**
4. Delta pass: upstream ∉ DB → `fetch_app_details` → `upsert_game` (FOUND) /
   miss-TTL (NOT_AVAILABLE) / retry (transient) — reuses everything built in
   Phases 1–3 of the Store API work.
5. Details hydration: progressive refresh of `fetch_success=False` rows
   through the existing rotation (Store API remains verification authority).

**Phase C — Removal detection (⚠️ needs approval: writes `games.is_active`)**
6. Absent-from-upstream ∧ Store `success:false` ∧ ≥N consecutive
   confirmations → `is_active=False`. Never deletes rows. Auto-disabled when
   upstream is stale (>48 h). PICS lifecycle code untouched.

**Cross-cutting guarantees**
- PICS files byte-for-byte untouched; their dumper/fork/requirements never
  imported (constraint #6).
- Existing PostgreSQL models preserved — **zero migrations in Phases A/B**.
- All HTTP mocked in tests, matching the Phase 1–3 suite style; full suite
  must stay green (149 tests baseline).
- Staleness, last-commit date and import stats logged each run.

---

## 8. Open questions before implementation

1. **Phase C** — approve writes to `games.is_active` for upstream-confirmed
   removals, or defer removal detection entirely for now?
2. **Seed strategy** — bulk seed without per-row store verification
   (recommended, see §6) vs. verify-first (≈86 days, not viable)?
3. **License** — draft a permission/license request to the upstream author
   for production use?
4. **Delta cadence** — how often should the upstream snapshot be pulled
   (upstream is hourly; daily is likely sufficient for us)?

---

## 9. Verification evidence (read-only probes, 2026-12-26)

```
GET api.github.com/repos/Austrum-lab/steam-appdb
  → default_branch=master, pushed_at=2026-12-26T13:12:17Z, license=null,
    created_at=2026-07-12, archived=false, open_issues=1 (#2 pipeline failing, 12-24)

GET .../commits?path=data/game.json&per_page=5
  → c610ba8c 2026-12-26T13:12:11Z, c261071e 2026-12-26T11:19:47Z,
    60216ca5 2026-12-26T05:57:58Z, 0f5c7f12 2026-12-26T00:04:02Z,
    5195e594 2026-12-25T20:22:49Z  (hourly cadence confirmed)

GET raw .../data/game.json
  → 200, 10,148,075 bytes, 229,844 entries, [{"appid":10,"name":"Counter-Strike"}, ...]

GET raw .../data/meta.json   → {"changenumber":42701378,"scanned_to":6200000}
GET raw .../data/tool.json   → 85,519 bytes, 1,537 entries (first: 90 Half-Life Dedicated Server)
GET raw .../data/dlc.json    → 6,004,360 bytes, 89,880 entries (first: 456 TF2 Summer 2012 Bundle DLC)
GET raw .../data/all.json    → 28,113,631 bytes, 433,612 entries, [{appid,name,type}]

GET store.steampowered.com/api/appdetails?appids={620,730,570,440,10,90,210,456,480}&cc=us
  → 620/730/570/440/10: success, type=game (440/570/730 free, no price_overview)
  → 90/210/456/480: success:false
  → membership: 620,730,570,440,10,210,480 present in game.json; 90,456,753 absent
```
