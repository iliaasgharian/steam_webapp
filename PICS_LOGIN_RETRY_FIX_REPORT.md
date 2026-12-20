# Persistent Steam PICS Anonymous Login Failures — Diagnosis & Retry Fix

**Date:** 2026-12-19
**Symptom:** Latest runs (with and without VPN) fail before incremental sync:

```text
Anonymous PICS login failed after 5 attempt(s): ... result=EResult.Fail (2)
Anonymous PICS login failed after 5 attempt(s): ... result=EResult.ServiceUnavailable (20)
```

**Scope honored:**
- PICS synchronization algorithm, change-number handling, database records, and
  force-update recovery implementation: **not modified**.
- No repeated live login attempts — diagnosis from source inspection
  (steam 1.4.4) and the previously captured logs only.
- No alternative authentication methods or credentials introduced.
- Follow-up to `PICS_LOGIN_FAILURE_INVESTIGATION_REPORT.md` (earlier round:
  `unknown error` → result-code diagnostics).

---

## Part 1 — Diagnosis (source inspection, no code changes)

### 1.1 What the two result codes mean (steam 1.4.4)

`SteamClient.anonymous_login()` produces these values via three paths:

| Source | Code | Location |
|---|---|---|
| `_pre_login()` → `connect()` returns falsy | `Fail (2)` | `steam/client/__init__.py` `_pre_login` → `steam/core/cm.py:101–159` |
| `wait_msg(ClientLogOnResponse, timeout=30)` gets **no response** | `Fail (2)` | `anonymous_login`: `return EResult(...) if resp else EResult.Fail` |
| Server **replies** `eresult=20` to `ClientLogon` | `ServiceUnavailable (20)` | `CMClient._handle_logon` (cm.py:364–390) |

Key finding: with `retry=0` and `auto_discovery=True` (library defaults),
`CMClient.connect()` **cannot cleanly return `False`** — it either succeeds,
raises, or spins in the bootstrap loop. Therefore, in practice:

- **`Fail (2)` = the CM accepted TCP, secured the channel, received
  `ClientLogon`, and never answered within 30 s** (or explicitly replied `2`).
- **`ServiceUnavailable (20)` = the CM answered and rejected the logon.**

Both occur **after** a successful handshake — neither is a CM-connect failure.

### 1.2 Does each retry reconnect to a fresh CM?

**Conditionally — it depended on the result code:**

| Result | Reconnect behavior (before fix) |
|---|---|
| `ServiceUnavailable (20)` | **Guaranteed fresh CM.** `_handle_logon` runs `mark_bad(current_server_addr)` + `disconnect()` *before* the wrapper sees the result (confirmed in captured log: `Marking ('155.133.224.22', 27017) as Bad.` precedes the warning). Next attempt: `connected=False` → `_pre_login()` → `connect()` → `cycle(cm_servers)` with a fresh shuffle of Good servers only → different endpoint. |
| `Fail (2)`, CM closed the socket | Redial happens, but the CM was **not marked bad**, so the shuffle could re-pick the **same** endpoint (~1/15 per retry with 15 servers). |
| `Fail (2)`, CM held the socket open | **No reconnect at all.** At t=30 s `connected` was still `True` → `_pre_login()` skipped `connect()` and the secure-channel wait → the retry reused the same connection and same CM. |

### 1.3 Are failed CM endpoints marked bad and excluded?

| Failure | Marked bad? | Excluded on later dials? |
|---|---|---|
| `ServiceUnavailable (20)` / `TryAnotherCM (48)` logon | **Yes** (cm.py:367–370) | **Yes** — `CMServerList.__iter__` yields only `quality == Good`, shuffled per call |
| Encrypt-handshake timeout | **Yes** (cm.py:311) | Yes |
| `Fail (2)` logon | **No** (cm.py:388–390: only `EVENT_ERROR` + disconnect) | No — same CM could be re-picked |
| TCP connect failure | **No** — only rotates within the current `connect()` call, ≥5 s apart | No |

Notes established during inspection:

- `CMServerList.bad_timestamp = 300` is declared but **never used** — bad marks
  do not expire; they clear only via `reset_all()` (when *all* are bad) or a
  CM-list refresh.
- Latent library edge case (verified locally, no network): if **all** servers
  are ever bad simultaneously, `__iter__` calls `reset_all()` and yields
  nothing, and `connect()` then crashes with `UnboundLocalError` at cm.py:154
  (`itertools.cycle` over a zero-yield source → loop body never runs).
  Unreachable in practice here (≤5 login attempts vs 15 servers, fresh
  WebAPI bootstrap per run).

### 1.4 Why some failures classified as `cm_connection` vs `anonymous_auth`

Two mechanisms in `_classify_login_failure` (pre-fix):

- **Exceptions** → classified by traceback frame names (`connect` /
  `_recv_messages` → `cm_connection`; `wait_msg` / `send` / `anonymous_login`
  → `anonymous_auth`). Accurate.
- **`ServiceUnavailable (20)`** → “any other server-provided result” rule →
  always `anonymous_auth`. **Correct** — TCP + channel succeeded; the server
  rejected the logon.
- **`Fail (2)`** → checked `pre_state.connected`; if `False` → `cm_connection`.
  **Heuristic defect:** `pre_state.connected` is `False` at the start of *every*
  attempt **by construction** — the previous failed logon disconnected, which is
  exactly why `_pre_login()` reconnects. So **every `Fail (2)` was labeled
  `cm_connection`**, even though (per §1.1) it actually failed at the logon
  stage after a successful connect + secure channel. The label reflected where
  the heuristic looked, not where the failure occurred.

### 1.5 Was the retry/backoff strategy appropriate?

Current (pre-fix): 5 attempts, `min(2·2ⁿ⁻¹, 30)` → **2, 4, 8, 16 s = 30 s total
sleep**.

- Structurally sound: bounded attempts, exponential, capped, one reused client
  (bad marks accumulate), rotates away from `ServiceUnavailable` CMs, no
  credentials.
- **Too tight in duration:** a persistent throttle/load condition (ours
  persisted across VPN *and* no-VPN → likely IP-range or Steam-wide
  anonymous-logon pressure, not one broken CM) typically lasts minutes; a ~30 s
  budget puts all 5 attempts inside the same throttle window.
- **Bursty on fast failures:** `ServiceUnavailable` replies in <1 s, so 5
  attempts could complete in ~30 s wall-clock — a burst of 5 logons from the
  same IP across 5 CMs, which can *sustain* a per-IP throttle.
- No jitter; no differentiation between “this CM stalled → switch now” and
  “server overloaded → wait longer”.

### 1.6 Root-cause summary

1. **`ServiceUnavailable (20)`:** Steam rejects anonymous logon after a fully
   successful handshake — server-side load/throttle. The library already
   rotates away from that CM; failure across *all* CMs *and* across VPN/no-VPN
   means it is not a broken endpoint or one blocked IP.
2. **`Fail (2)`:** logon response never arrived within 30 s — server-side
   stall/drop at the logon stage. The CM was not marked bad → retries could
   reuse the same CM, or even the same still-open connection.
3. **Our wrapper’s contribution was diagnostic, not causal:** the `Fail (2)`
   stage label was wrong (pre-state heuristic), and the backoff budget (30 s)
   was short for this failure class.

---

## Part 2 — Minimal fix (implemented, as approved)

All changes confined to the login path. **No sync/DB/change-number/recovery
changes.**

### 2.1 Files changed

| File | Change |
|---|---|
| `backend/app/config.py` | **+2 lines** — `STEAM_PICS_LOGIN_RETRY_BASE_SECONDS = 5.0`, `STEAM_PICS_LOGIN_RETRY_MAX_SECONDS = 60.0` (login-only; request retries keep 2.0/30.0) |
| `backend/app/services/pics_client.py` | Classification fix, CM rotation, forced disconnect, jittered login backoff, retry-prep log fields |
| `backend/tests/test_pics_client.py` | Fake upgraded (`FakeCMList.mark_bad`, `disconnect()` tracking), classification cases updated, **5 new tests** |

### 2.2 Fix 1 — `Fail (2)` classification corrected

`_classify_login_failure` now uses `post_state["server"]`
(`current_server_addr`, only assigned after a successful dial and not cleared
on disconnect) as connect-phase evidence instead of `pre_state.connected`:

- `Fail` + CM dialed → **`anonymous_auth`** (logon-stage timeout / explicit
  reply — the real-world case)
- `Fail` + no CM ever dialed → **`cm_connection`** (genuine connect failure)
- The spurious `secure_channel` tier for `Fail` was removed: a channel
  handshake timeout returns `TryAnotherCM` (48), handled by its own rule.

### 2.3 Fix 2 — fresh CM guaranteed on every retry

- **`_mark_cm_bad()`** — after a `Fail` reply, the wrapper marks that CM bad
  itself (the library only marks `ServiceUnavailable`/`TryAnotherCM`), so the
  Good-only shuffle cannot redial it. Best-effort; never breaks the loop.
- **`_force_disconnect()`** — if the socket is still open after *any* failed
  attempt (exception or non-OK result), it is closed; otherwise `_pre_login()`
  skips `connect()` and reuses the same CM/connection. No-op when already
  disconnected (the normal `ServiceUnavailable` path).
- Both actions are reported per attempt in the existing log line:
  `..., marked_bad=%s, forced_disconnect=%s` (plus an INFO line naming the
  marked CM). Connection snapshots logged before/after are unchanged.

### 2.4 Fix 3 — longer, jittered login backoff

- New `_login_backoff_delay(attempt, base, cap)`:
  `min(base·2^(attempt-1), cap)` × `uniform(0.8, 1.2)`, hard-clamped at cap.
- Schedule: nominal **5, 10, 20, 40 s**, capped at 60 → **~75 s total** (was
  30 s), ±20 % jitter (module constant `LOGIN_BACKOFF_JITTER = 0.2`).
- Login retries use the new config constants; request retries
  (`get_product_info` / `get_changes_since`) keep 2.0/30.0 — untouched.
- Attempt count unchanged (5).

---

## Part 3 — Tests & results

New/updated tests in `backend/tests/test_pics_client.py`:

1. `test_fail_result_marks_cm_bad_and_forces_disconnect` — `Fail` marks the
   exact CM bad, forces one disconnect, retry succeeds.
2. `test_stale_socket_forced_disconnect_on_non_fail_results` — still-open
   socket after `ServiceUnavailable` is closed; no wrapper `mark_bad` (library
   owns that code).
3. `test_disconnect_not_called_when_already_disconnected` — no spurious
   disconnect when the CM already dropped us.
4. `test_login_backoff_uses_longer_jittered_schedule` — 5/10/20/40/60 nominal,
   ±20 % bounds, never exceeds cap (25 samples per step).
5. `test_connect_sleeps_with_login_backoff_schedule` — `connect()` actually
   sleeps that schedule (patched `time.sleep`), one sleep per retry gap.
6. Updated `test_login_failure_classification_by_result` — post-state evidence:
   `Fail`+no-server → `cm_connection`; `Fail`+server → `anonymous_auth`;
   `TryAnotherCM` → `secure_channel`; `ServiceUnavailable` → `anonymous_auth`.
7. Fake upgraded: `FakeCMList` (list + `mark_bad`, mirrors “bad stays in list”),
   `disconnect()` with call counter; `_make_client` defaults get near-zero
   login backoff so existing tests stay fast.

Commands and results:

```text
python -m pytest backend/tests/test_pics_client.py -q   → 22 passed  (17 → 22)
python -m pytest backend/tests -q                      → 98 passed  (93 → 98)
```

Scope check after the run: `git status` shows only `backend/app/config.py`,
`backend/app/services/pics_client.py`, `backend/tests/test_pics_client.py`
modified (`test_steam_games.db` reverted post-run).

---

## Part 4 — Limitations / not claimed as fixed

- **No live login was attempted this round** (per investigation rule). The
  mocked tests prove classification, CM rotation, forced disconnect, and
  backoff scheduling — **not** that Steam will accept the logon.
- `ServiceUnavailable (20)` / `Fail (2)` are **server-side conditions**. The
  fix makes each retry genuinely fresh and correctly labeled and widens the
  retry window from ~30 s to ~75 s; it cannot make Steam accept an anonymous
  logon it is refusing.
- A successful live anonymous login has **not** been re-established. The next
  real run’s log lines (`marked_bad=`, `forced_disconnect=`, `stage=`,
  `result=`) will confirm the behavior end-to-end; if failures persist with
  `marked_bad=True` and `forced_disconnect=True` across all attempts, the
  remaining cause is purely server-side (throttle window / Steam-side load).
- Unchanged and out of scope: hardcoded 2019 `protocol_version = 65580` /
  `client_package_version = 1561159470` in the library (same values succeeded
  in the earlier smoke test — not implicated).
- Pre-existing `datetime.utcnow()` deprecation warnings are unrelated and
  untouched.

---

*End of report. Companion: `PICS_LOGIN_FAILURE_INVESTIGATION_REPORT.md`
(earlier round — `unknown error` root cause and result-code diagnostics).*
