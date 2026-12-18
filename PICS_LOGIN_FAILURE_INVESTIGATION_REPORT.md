# Anonymous PICS Login Failure — Investigation Report

**Date:** 2026-12-19
**Scope:** Login diagnostics only. The PICS sync algorithm, change-number
handling, database records, and force-update recovery implementation were **not**
modified. No full catalog scan was performed.

---

## 1. Reported symptom

The latest real execution failed before incremental synchronization started:

```text
Anonymous PICS login failed after 5 attempt(s): unknown error
```

Previously, the same code path had authenticated anonymously and retrieved
product information for AppIDs 730, 570, 440, and 400.

---

## 2. Root cause — established

The misleading message had two separate causes in `PicsClient.connect()`
(`backend/app/services/pics_client.py`):

1. **Non-OK results were never recorded.**
   `SteamClient.anonymous_login()` *returns* an `EResult` for most failures; it
   does not raise. The wrapper only assigned `last_error` inside `except`, so a
   non-OK result left `last_error = None` and the final message fell back to
   `unknown error`, discarding the actual result code.

2. **Non-OK results broke the retry loop.**
   The loop executed `break` after *any* return from `anonymous_login()`,
   including non-OK results. A non-OK result was therefore never retried, and
   the message claiming "after 5 attempt(s)" could be emitted after only one
   real attempt.

### Live evidence

A fresh diagnostic against the live endpoint with the installed package
(`steam==1.4.4`) reproduced and identified the actual failure:

| Stage | Observed |
|---|---|
| CM connection | ✅ succeeded — `155.133.224.22:27017`, 15 CM servers discovered via `ISteamDirectory/GetCMList` |
| Secure-channel setup | ✅ succeeded — `ChannelEncryptRequest/Response/Result`, event `channel_secured` |
| Anonymous authentication | ❌ failed — `ClientLogon` sent, `ClientLogOnResponse` received with **`EResult.ServiceUnavailable (20)`**; server then dropped the connection |

The original execution did not record the result code; the live diagnostic
supplied it. The failure is therefore **server-side service unavailability
during anonymous authentication**, not a CM-connect or handshake failure, and
not a credentials problem (anonymous login uses no credentials).

### `anonymous_login()` implementation (installed package)

Source: `.venv/Lib/site-packages/steam/client/__init__.py` (steam 1.4.4)

1. `_pre_login()` — ensures CM connection (`connect()`) and secure channel
   (`wait_event(EVENT_CHANNEL_SECURED, timeout=10)`).
   - connect failure → returns `EResult.Fail`
   - handshake timeout → returns `EResult.TryAnotherCM`
2. Sends `EMsg.ClientLogon` with an anonymous SteamID
   (`type='AnonUser', universe='Public'`).
3. Waits 30s for `EMsg.ClientLogOnResponse`.
4. Returns `EResult(resp.body.eresult)` if a response arrives, otherwise
   `EResult.Fail`.

Only transport/protocol errors raise exceptions; server answers come back as
`EResult` values.

---

## 3. Files changed

| File | Change |
|---|---|
| `backend/app/services/pics_client.py` | **Modified** — stage classification, connection snapshots, result-code logging, non-OK retry, detailed final error |
| `backend/tests/test_pics_client.py` | **Modified** — 10 new tests for classification, retry diagnostics, traceback logging, secret-free logging |

No other files were modified. No scheduler, sync, change-number, recovery, or
database code was touched.

---

## 4. Diagnostics added

### Safe connection snapshot (`_connection_snapshot`)

Logged fields (never secrets):

- `connected`, `channel_secured`, `logged_on`, `connecting`
- `current_server_addr` (CM server address)
- number of known CM servers

Never logged: passwords, login keys, tokens, access tokens, session IDs,
channel keys, sentry data, or any credential material. Anonymous login has no
credentials, and none are read or emitted by this code path.

### Failure-stage classification (`_classify_login_failure`)

| Stage | Detection |
|---|---|
| `cm_connection` | exception frames in `connect` / `_recv_messages`, or `EResult.Fail` while `connected=False` |
| `secure_channel` | exception frames in `wait_event` / `_pre_login`, or `EResult.TryAnotherCM`, or `EResult.Fail` while `channel_secured=False` |
| `anonymous_auth` | exception frames in `wait_msg` / `send` / `anonymous_login`, `EResult.Fail` after a secured channel, or any other server-provided `EResult` |
| `unknown` | no result and no classifiable exception |

### Per-attempt logging

- **Exception path:** `logger.exception(...)` — preserves exception class and
  full traceback, plus stage and connection state before/after.
- **Non-OK result path:** `logger.warning(...)` — preserves
  `ResultName (code)`, stage, and connection state before/after.
- Non-OK results now count as failed attempts and are retried with the existing
  exponential backoff (`retry_base_seconds`, `retry_max_seconds`).

### Final error message

`PicsAuthError` / `last_login_error` now include:

```text
stage=<stage>, result=<ResultName (code)>, attempts=<made>/<configured>,
connection=<connection state>, error=<exception or "no exception">
```

The literal `unknown error` fallback is gone; a missing result is reported as
`no result`.

---

## 5. Tests and results

`backend/tests/test_pics_client.py` (17 tests, 10 new):

1. Connect success sends anonymous login *(existing)*
2. Connect failure raises after max attempts *(existing)*
3. Failure classification by result (5 parametrized cases) **new**
4. Failure classification by exception traceback stage **new**
5. Non-OK result is retried and logged with result code **new**
6. Final error preserves result code, stage, attempt count **new**
7. Exception class and full traceback are logged **new**
8. Diagnostics contain no credentials/tokens **new**
9–13. Product-info batching/normalization/retries *(existing)*
14. Changes-since passthrough *(existing)*
15. Close logs out injected client *(existing)*
16–17. (see full file for remaining existing cases)

Commands and results:

```text
python -m pytest backend/tests/test_pics_client.py -q   → 17 passed
python -m pytest backend/tests -q                      → 93 passed
```

---

## 6. Live verification of the new diagnostics

One live run of the updated wrapper (1 attempt, no sleep) produced:

```text
WARNING app.services.pics_client: Anonymous PICS login attempt 1/1 returned
ServiceUnavailable (20) (stage=anonymous_auth,
connection_before=connected=False, channel_secured=False, logged_on=False,
connecting=False, server=None, cm_servers=0,
connection_after=connected=False, channel_secured=False, logged_on=False,
connecting=False, server=('155.133.227.34', 27017), cm_servers=15)

PicsAuthError: Anonymous PICS login failed after 1 attempt(s):
stage=anonymous_auth, result=ServiceUnavailable (20), attempts=1/1,
connection=connected=False, ... server=('155.133.227.34', 27017), cm_servers=15,
error=no exception
```

This confirms the real result code, stage, connection status, and attempt count
are now preserved end-to-end.

---

## 7. Limitations / not claimed as fixed

- **The login still fails.** Steam is returning `EResult.ServiceUnavailable
  (20)`. This change fixes *diagnosis and retry behavior*; it does not make the
  Steam-side condition succeed.
- Mocked tests validate classification and logging, not real Steam
  availability. The live wrapper run confirms the diagnostics only — a
  successful live anonymous login has **not** been re-established.
- The original failing run's exact per-attempt result code was never logged;
  the `ServiceUnavailable (20)` value comes from a fresh reproduction of the
  same failure mode, not from the original log.
- `EResult.ServiceUnavailable` is a server-side condition (transient load,
  CM-side rejection, or rate limiting). Mitigation is retry/backoff with
  logging — already in place — plus re-running when Steam recovers.
- Pre-existing `datetime.utcnow()` deprecation warnings are unrelated and
  untouched.

---

*End of report.*
