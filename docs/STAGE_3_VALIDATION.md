# Stage 3 Validation Report

> **Status:** Automated tests and physical-device E2E validation complete on
> **Infinix X6815B** (`0788731237162842`, Android 12, ARM64). Final
> **Status:** Automated suites, independent security audit (`PASS` — 0 Critical,
> 0 High, 0 Medium, 2 Low), and physical-device Stage 1+2+3 E2E validation
> passed on Infinix X6815B (`0788731237162842`). Physical USB cable
> unplug/replug and device-side RSA revocation remain pending human checks.

## Scope

Stage 3 covers:

- Authenticated coordinator WebSocket hardening (`WS /api/v1/ws/worker/{node_id}`):
  query-param token rejection (`4401 token_in_query_forbidden`),
  `Authorization: Bearer` header-only auth, distinct `4401` close reasons
  (`invalid_authentication`, `session_expired`, `session_revoked`,
  `access_revoked`, `node_access_denied`), per-connection rate limiting
  (`1008 rate_limit_exceeded`), duplicate `message_id` rejection
  (`duplicate_message`, bounded 128-entry tracker), payload size cap
  (`1009 message_too_large`), mid-connection session re-validation, idle
  timeout (`1000`), protocol mismatch (`4406`), supersede handling (`4001`),
  and session-renewal invalidation. Legacy Milestone 1 space-separated timeout
  and mismatch reasons (`"session expired"`, `"idle timeout"`,
  `"protocol version mismatch"`) are preserved on their original paths.
- Android pure-JDK RFC 6455 loopback WebSocket client & manager
  (`WorkerWebSocketClient`, `WorkerWebSocketManager`), integration into
  `CoordinatorConnectivityViewModel` and `MainActivity`, and unit/loopback
  socket tests.
- Physical-device USB E2E validation on **Infinix X6815B** (`0788731237162842`,
  Android 12, ARM64) via `scripts/validate_stage3_device.py` (`--port 18000`,
  temporary SQLite DB, in-memory random admin token).
- Design-only LAN TLS proposal ([LAN_TLS_PROPOSAL.md](LAN_TLS_PROPOSAL.md)) —
  **PROPOSAL ONLY, NOT implemented**; USB loopback transport uses plain HTTP/WS
  (**no TLS**).

## Mid-Run Defect Caught and Fixed on Real Hardware

- **RFC 6455 `WS_MAGIC_GUID` typo (`WorkerWebSocketClient.kt:35`):** Initial
  live device run caught a 1-hex-digit typo (`95AB` instead of `C5AB`:
  `258EAFA5-E914-47DA-95CA-C5AB0DC85B11`). The coordinator accepted the upgrade
  and sent `connection.ready`, while the phone rejected `Sec-WebSocket-Accept`.
  Fixed and locked down with the RFC 6455 §1.3 test vector
  (`dGhlIHNhbXBsZSBub25jZQ==` -> `s3pPLMBiTxaQ9kYGzzhZRbK+xOo=`) in
  `WorkerWebSocketTest.kt`. Re-run passed end-to-end.

## Automated Test Results

| Suite | Command | Result | Notes |
|---|---|---|---|
| Python Stage 3 WS + coordinator tests | `.\.venv\Scripts\python.exe -m pytest tests/test_stage3_websocket.py tests/test_coordinator.py -v` | `58 passed, 1 warning` | 24/24 Stage 3 WS + 34/34 coordinator (owner run); warning is pre-existing Starlette `httpx` deprecation |
| Python full suite | `.\.venv\Scripts\python.exe -m pytest -v` | `137 passed, 1 warning` (`22.56s`, exit 0) | Python 3.15.2; pre-existing Starlette `httpx` deprecation warning |
| Python compile / pip / diff checks | `compileall -q shared services tests scripts`, `pip check`, `git diff --check` | All passed (exit 0) | `No broken requirements found.` |
| Android unit tests & debug APK | `.\gradlew.bat :app:testDebugUnitTest :app:assembleDebug` | `BUILD SUCCESSFUL`; **64/64 passed** | `WorkerWebSocketTest`: 7, `WorkerAuthTest`: 14, `CoordinatorConnectivityTest`: 39, `CapabilityProfileTest`: 3, `ProtocolCapabilityMapperTest`: 1 |

## Physical-Device Validation (Infinix X6815B — `0788731237162842`)

Executed via `scripts/validate_stage3_device.py` against real `uvicorn` on
`127.0.0.1:18000` (temp SQLite DB, in-memory random admin token, `run-as` debug
prefs restored on exit; pre-existing stale PID `10912`/`3036` on port `8000`
left untouched).

| # | Test Case | Execution Mode | Status | Observed Evidence |
|---|---|---|---|---|
| 1 | Automatic ADB discovery | Automated (host) | PASS | `resolve_adb_executable()` -> `source=LOCALAPPDATA`, `Android Debug Bridge version 1.0.41` |
| 2 | Authorized device detection | Automated (real USB) | PASS | `0788731237162842`, `state=device`, `model=Infinix_X6815B` |
| 3 | Auto `adb reverse` create & cleanup | Automated (real USB) | PASS | `UsbDeviceMonitor` auto-created `tcp:18000->tcp:18000` (leaving `tcp:8000` intact); graceful uvicorn stop removed `tcp:18000` cleanly |
| 4 | `/health` & `/api/v1/handshake` | Automated (loopback) | PASS | HTTP 200; handshake lists `WS /api/v1/ws/worker/{node_id}` |
| 5 | `/admin` security headers | Automated (loopback) | PASS | HTTP 200, CSP `nonce-` + HTML `nonce="`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store` |
| 6 | On-device USB reachability | Automated (real device) | PASS | `USB coordinator: CONNECTED` (`GET /handshake -> 200`, `POST /connectivity/announce -> 200`) |
| 7 | Stale Keystore token handling | Automated (real device) | PASS | Startup `GET /api/v1/sessions/me -> 401` -> UI `ACCESS_REVOKED`, `Clear Pairing` -> `UNPAIRED` |
| 8 | Pairing request & capability upload | Automated (real device) | PASS | `POST /api/v1/pair/request -> 201` (`node_id=android-e2bb5ed951fbde09e2d7aee9b3682d3c`, `Android/12`, `arm64-v8a`, `8` cores, `Mali-G68 MC4`) |
| 9 | Admin approve & device claim | Automated (real device) | PASS | `POST /pair/confirm -> 200`; `Check Status` tapped after 10s wait (did not auto-claim within 10s) -> `pair/status 200`, `pair/claim 200`, `PUT /profile 200` |
| 10 | Live WebSocket & heartbeat ack | Automated (real device) | PASS | `OPEN` -> `ACCEPTED` -> `SEND:connection.ready` -> `SEND:heartbeat.ack`; UI `AUTHENTICATED` + `Control channel: CONNECTED` + `Last heartbeat ack: 2026-12-26T09:53:07.838890Z`; `/api/v1/nodes` = `('available', connected=True, session_active=True, profile=True)` |
| 11 | App restart Keystore + WS reconnect | Automated (real device) | PASS | `am force-stop` + cold launch -> `AUTHENTICATED`, same `android-e2bb5ed9`, `Control channel: CONNECTED`, `Last heartbeat ack: 2026-12-26T09:53:14.814669Z` |
| 12 | Session renewal + WS rotation | Automated (real device) | PASS | Tap `Renew Session` -> `CLOSE 4001 'session renewed'`, `POST /sessions/renew -> 200`, reconnected WS -> `connection.ready` + `heartbeat.ack`, `/api/v1/nodes` `('available', True, True)` |
| 13 | Coordinator restart recovery | Automated (real device) | PASS | Graceful stop removed `tcp:18000`; restart on same temp DB auto-restored `tcp:18000`, phone auto-reconnected WS -> `connection.ready` + `heartbeat.ack` (`2026-12-26T09:53:27.949087Z`) |
| 14 | Mid-connection revocation | Automated (real device) | PASS | `POST /sessions/revoke -> 200` (`revoked_sessions=1`) -> `CLOSE 4001 'session revoked'` -> reconnect attempt `CLOSE 4401 'session_revoked'` -> `GET /sessions/me -> 401` -> UI `ACCESS_REVOKED` + `Control channel: REVOKED`, `/api/v1/nodes` = `('offline', False, False)` |
| 15 | Admin unpair & cleanup | Automated (real device) | PASS | `DELETE /nodes/{id} -> 200`, prefs restored, `tcp:18000` removed, `tcp:8000` untouched, temp DB removed |
| 16 | Logcat secret & crash scan | Automated (real device) | PASS | `1430` lines, `has_bearer=False`, `has_admin_token=False`, `has_fatal_exception=False` |
| 17 | Physical USB unplug/replug recovery | User interaction | PENDING (human) | Cannot be automated safely without physically disconnecting USB |
| 18 | Device-side ADB RSA prompt revocation | User interaction | PENDING (human) | Requires manual action on phone developer settings |

## Security Audit Verdict

- Verifier final audit verdict: **PASS** (independent read-only audit).
- Critical / High / Medium / Low findings: 0 Critical, 0 High, 0 Medium, 2 Low (informational: transport-layer `--ws-max-size 65536` option in launch scripts, and optional direct `4401 session_revoked` close code in `revoke_sessions` to save one reconnect round-trip).

## Known Environment Notes & Limitations

- A pre-existing stale coordinator process (PID `10912` / parent `3036`, started
  `2026-12-26 14:31:08`) was occupying `127.0.0.1:8000` (returning `404` on
  `/admin`). It was left untouched during Stage 3 E2E validation.
- Hard `proc.terminate()` on Windows skips FastAPI lifespan cleanup; graceful
  shutdown removes the ADB reverse rule cleanly.
- USB loopback transport uses plain HTTP/WS (**no TLS**); ADB authorization
  and reverse forwarding are not application trust.
- LAN TLS ([LAN_TLS_PROPOSAL.md](LAN_TLS_PROPOSAL.md)) is design-only and **not
  implemented**.
- Task scheduling, workload execution, bulk binary transfer, Tauri desktop UI,
  and GPU compute remain out of scope.
