# PocketCompute Progress

## Current status

Milestone 1 backend and shared-protocol foundation and Milestone 2 Stages 1–3
(USB/ADB connectivity, Keystore-backed pairing & authentication, loopback
`/admin` console, and hardened authenticated WebSocket control channel) are
implemented and validated on a real **Infinix X6815B** (`0788731237162842`,
Android 12, ARM64) over USB loopback (no TLS). Physical USB unplug/replug and
device-side ADB RSA revocation remain pending human checks. LAN TLS is
proposal-only (`docs/LAN_TLS_PROPOSAL.md`, not implemented). Task execution,
scheduling, bulk transfer, and the Windows Tauri desktop application remain
future work.

## Repository state verified on 2026-12-17

- Initialized Git repository on branch `main` with baseline commit `e63033c`
  preserving `POCKETCOMPUTE_AI_PROJECT_MEMORY.md`, `PROJECT_MEMORY.md`, and
  initial `PROGRESS.md`.
- Added `.gitignore`, `README.md`, and `DECISIONS.md` (ADRs 001–005).
- Audited Windows host (`Windows 11 Home Single Language 10.0.26300`,
  `Intel Core i3-1215U`, ~7.68 GiB RAM) and installed toolchains:
  - Present: `git 2.51.0.windows.1`, direct `Python 3.15.2` with a populated
    project `.venv` (the `py` launcher currently cannot resolve `-3.15`),
    `Node v24.14.1`, `npm 11.12.1`, `VS 2019 BuildTools VC 14.29.30133`,
    `Android SDK` (`platforms` 31/34/35, `build-tools` 30.0.3/34.0.0/35.0.0,
    `cmdline-tools/latest`, `adb 1.0.41 / 35.0.2`).
  - Missing: `Rust / Cargo / rustup` (for Tauri 2). JDK 17 is installed and was
    configured as `JAVA_HOME` for Android verification. Persistent Android SDK
    environment configuration (`ANDROID_HOME`/`ANDROID_SDK_ROOT`) remains the
    setup issue; a gitignored `local.properties` alternative is documented.
- Connectivity check:
  - PC Wi-Fi interface was inspected; no Android reachability or throughput was verified.
  - `adb devices -l` reported 0 attached devices (no phone connected over USB or
    wireless ADB); transfer throughput could not be measured yet.

## Completed

- Read the authoritative specification in full.
- Recorded the Windows-and-Android-only first-release scope and architectural
  constraints.
- Initialized Git repository and `.gitignore`.
- Completed local toolchain audit and documented missing dependencies without
  installing unapproved packages.
- Designed target monorepo structure and proposed versioned `/api/v1` control +
  binary transfer contract (`DECISIONS.md`).
- Adopted Python 3.15.2 as the official Python runtime, superseding the former
  Python 3.11 ADR; `.venv` currently runs Python 3.15.2.
- Resolved and imported FastAPI, Uvicorn, Pydantic, NumPy, OpenCV, Pillow,
  PyTorch CPU (`2.15.0+cpu`), scikit-learn, psutil, pytest, httpx, websockets,
  aiosqlite, and jsonschema under Python 3.15.2 in `.venv`; `pip install` for
  `torch` completed cleanly (exit code `0`) and `pip check` passed (`No broken
  requirements found.`). Exact versions are recorded in `docs/development.md`.
- Recorded ADR-006: Codex is the primary IDE, implementation owner, source of
  truth, and final integration/verification owner; Antigravity is secondary and
  review- or assignment-driven.
- Implemented the Milestone 1 FastAPI coordinator, platform-neutral Pydantic
  protocol models, SQLite persistence, pairing/session authentication, node
  profile and heartbeat endpoints, and future-worker WebSocket infrastructure.
- Added 34 pytest cases covering worker claims, replay/concurrency protection,
  session expiry/revocation, unpairing/re-pairing, protocol validation,
  persistence, typed heartbeats, WebSocket authentication/disconnects, WAL, and
  node ownership authorization.

## Not implemented

- Windows desktop application and PC coordinator/local worker.
- Physical Android ADB/Wi-Fi verification and real transfer throughput baseline.
- Compatibility engine, scheduling, transfer, task execution, result
  aggregation, benchmarking, and Windows UI.
- WebSocket task messaging beyond the connection-ready/heartbeat-ack foundation.
- Android pairing approval, full authenticated worker sessions, task execution,
  scheduling, and production transport security.
- The installed Starlette/httpx stack emits one known deprecation warning when
  WebSocket tests use `TestClient`; HTTP tests avoid it with ASGI transport.

## Milestone 1 verification

- `.\.venv\Scripts\python.exe -m pytest -q` — 66 passed, one documented
  Starlette/httpx deprecation warning.
- `.\.venv\Scripts\python.exe -m compileall -q shared services tests` — passed.
- `.\.venv\Scripts\python.exe -m pip check` — passed with no broken
  requirements.
- Live Uvicorn smoke check on `127.0.0.1:8765` — `/health` and handshake
  returned successfully under Python 3.15.2.
- Live Uvicorn WebSocket checks — session expiry (4401), protocol mismatch
  (4406), and reconnect replacement behavior passed over real sockets.
- HTTP tests use `httpx.AsyncClient` with `ASGITransport`; WebSocket tests
  necessarily use Starlette `TestClient` and emit one documented compatibility
  warning with the installed httpx stack. The warning is not suppressed.

## Next milestone

1. Connect the physical Android phone via USB (with USB Debugging enabled),
   verify `adb devices -l`, test Wi-Fi reachability, and measure baseline USB/LAN
   transfer throughput.
2. Build the first vertical slice around canonical protocol schemas, pairing in
   the Android worker shell, and a registered deterministic task handler only
   after the Windows/Android toolchains are available.

## Documentation review stage — 2026-12-17

- Completed a read-only review of the Milestone 1 source, tests, documentation,
  Git history, and Python 3.15.2 environment.
- Created `docs/MILESTONE_1_REVIEW.md`, `docs/TASK_EXECUTION_SPEC.md`,
  `docs/DATA_TRANSFER_SPEC.md`, and `docs/SECURITY_SPEC.md`.
- No application code, dependencies, Python versions, or Milestone 2 features
  were changed by this documentation stage.

## Final Milestone 1 hardening — 2026-12-17

- Added a concurrency-safe active WebSocket registry keyed by node and unique
  connection ID. Re-pairing, session revocation, and unpairing invalidate the
  active connection; stale disconnects cannot mark a replacement connection
  offline.
- Corrected unknown-node unpairing so it returns 404 without changing pending
  pairing state, and retained transactional SQLite connection cleanup and WAL.
- Throttled expired-session cleanup writes while preserving immediate expiry
  rejection during authentication.
- Coordinator startup now requires an explicit admin token from
  `POCKETCOMPUTE_ADMIN_TOKEN` or `POCKETCOMPUTE_ADMIN_TOKEN_FILE`, defaults to
  `127.0.0.1:8000`, and accepts explicit `POCKETCOMPUTE_HOST` and
  `POCKETCOMPUTE_PORT` values for LAN deployment.
- Added regression coverage for typed WebSocket errors, connection races,
  revocation/unpairing, startup configuration, pairing limits, invalid input,
  cleanup throttling, and unknown-node transactions.

## Milestone 2 preparation — Android worker foundation

- Added a single-module Kotlin/Jetpack Compose Android worker shell under
  `apps/android-worker` with compile/target SDK 35 and minimum SDK 31.
- Added Gradle Wrapper 8.10, Android Gradle Plugin 8.7.3, Kotlin 2.0.21,
  Compose BOM 2024.09.03, and JDK 17.0.21.1 compatibility configuration.
- Documented the permanent CPU-first Android policy. No GPU compute backend or
  GPU dependency was added; OpenGL ES is not treated as compute capability.
- Built the debug APK successfully, installed it through ADB on the connected
  Infinix X6815B (Android 12/API 31, arm64-v8a), launched `MainActivity`, and
  verified the process remained running. A pre-existing lock-screen overlay
  from another package obscured the UI hierarchy dump, so visual text was not
  independently asserted.
- Foundation verification date: **2026-12-22**.
- Added a read-only Android capability profiler with separated profiling
  interfaces, Android platform collection, protocol mapping, and Compose
  overview UI. It reports measured Android/API version, CPU architecture and
  logical count, available topology metadata, memory, internal storage,
  battery/charging, thermal status, and graphics renderer metadata. GPU data is
  explicitly metadata-only and does not advertise compute support.
- Added JVM tests for battery and thermal mappings, unavailable values,
  invalid/incomplete profiles, and shared-protocol serialization fields.
- Android pairing, full authentication, WebSocket lifecycle, task execution,
  scheduling, transfer, and GPU compute remain unimplemented and are not part
  of this stage.

## Milestone 2 Stage 1 — USB device discovery and connectivity foundation

- Added a controlled Python ADB adapter with configurable executable, reverse
  port, command timeout, bounded retries, device-state parsing, authorized
  device selection, reverse forwarding, and cleanup.
- Added a transport manager that tracks ADB availability and forwarding state
  separately from worker pairing and application sessions, plus `reconcile()` to
  verify authorization, preserve valid mappings (leaving unrelated reverse
  mappings untouched), replace stale mappings, and verify recreated rules before
  marking `FORWARDED`.
- Added automatic Windows ADB discovery (`resolve_adb_executable()` /
  `discover_adb_config()`) checking `POCKETCOMPUTE_ADB_PATH` (fails loudly if
  explicitly set and invalid), `ANDROID_HOME`, `ANDROID_SDK_ROOT`,
  `%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe`, and `PATH`, verifying the
  candidate with a bounded `adb version` check (`shell=False`). Wired discovery
  and safe startup diagnostics (never logging tokens) into FastAPI `lifespan`
  and `services/coordinator/__main__.py`. Retained explicit
  `POCKETCOMPUTE_ADMIN_TOKEN` / `POCKETCOMPUTE_ADMIN_TOKEN_FILE` requirement to
  preserve Milestone 1 authentication policy and tests.
- Added a lifecycle-aware Windows `UsbDeviceMonitor` (bounded polling via
  `AdbClient` with `Event.wait` shutdown and bounded exponential backoff on
  transient errors/ADB server restarts, wired into FastAPI `lifespan` when
  `POCKETCOMPUTE_USB_AUTO_MONITOR` is enabled — default `true` in
  `CoordinatorConfig.from_environment()`, opt-in `false` for unit-test app
  creation). Supports explicit device selection via `POCKETCOMPUTE_ADB_SERIAL`,
  never trusts unauthorized devices, prevents duplicate monitors or overlapping
  reconciliations, and cleans up reverse forwarding on shutdown.
- Added a loopback-only `POST /api/v1/connectivity/announce` contract. It
  accepts basic Android app/device identity for local development validation;
  it does not authenticate, pair, or register a worker session.
- Added an Android HTTP client for the ADB-reversed localhost endpoint. It
  checks health and handshake, announces identity, performs one connection
  transaction per attempt without internal HTTP retries, reports connection
  state, uses a single shared bounded daemon cancellation dispatcher
  (`AbortPolicy`, deduplicated bounded queue) to keep blocking `disconnect()`
  cleanup off the main thread, and disconnects on backgrounding or ViewModel
  disposal. Added a foreground-scoped lifecycle-aware monitor (no permanent
  background service) that connects on foreground entry, polls health while
  active, reconnects with bounded exponential backoff after coordinator or USB
  failures, wakes immediately on foreground resume, prevents overlapping checks,
  uses lock-free lifecycle-generation validation to prevent deadlocks and reject
  stale state/error updates, preserves coroutine cancellation and real failure
  messages, and surfaces useful failure details to the UI. Added manual
  Connect/Disconnect/Retry controls through `CoordinatorConnectivityViewModel`
  backed by an explicit monitoring-enabled flag (keeping `ConnectivityState` as
  the single source of truth) so manual Disconnect cancels in-flight HTTP work,
  pauses automatic reconnection across background/foreground transitions, and
  leaves ADB reverse forwarding intact until the user explicitly reconnects.
  The monitor owns the single reconnect policy; internal nested HTTP retries
  were removed.
- Added mocked ADB tests, connectivity endpoint tests, transport state tests,
  and Android JVM tests for endpoint validation, identity announcement,
  monitor-owned reconnect backoff, concurrent lifecycle races, cancellation
  safety, dispatcher deduplication/bounds/rejection handling, connection
  registration races, manual Connect/Disconnect controls, error
  propagation/recovery, and disconnect behavior.
- USB debugging, ADB authorization, reverse forwarding, and troubleshooting
  are documented in `README.md` and `docs/development.md`.
- This stage has not implemented Wi-Fi discovery, TLS, pairing approval,
  session authentication, WebSocket lifecycle, task execution, scheduling, or
  binary transfer.
- Physical-device reverse-forwarding was not re-verified in this run because no
  device was attached; automated tests use mocked ADB subprocesses.

## Milestone 2 Stage 2 — Pairing and authentication

- **Shared protocol (`shared/protocol/models.py`):** Extended
  `PairRequestCreate` with optional `capability_profile` and `NodeSummary` with
  `connected` / `session_active` defaults. Added `PairStatusRequest`,
  `PairStatusResponse`, `PendingPairingSummary` (never includes `claim_token`
  or `token_hash`), `PairingListResponse`, `SessionStatusResponse`, and
  `SessionRenewResponse`.
- **Coordinator persistence & config (`services/coordinator/db.py`,
  `config.py`, `security.py`):** Added safe `PRAGMA table_info` schema
  migrations for `pairing_requests.capability_json` and
  `sessions.revoked_reason` (`'expired'`, `'revoked'`, `'renewed'`,
  `'repaired'`), atomic `renew_session(...)`, `list_pairing_requests(...)`,
  `has_active_session(...)`, capability profile persistence inside
  `approve_pairing(...)`, thread-safe bounded `PairingRateLimiter`, and
  rate-limit configuration via `POCKETCOMPUTE_PAIR_REQUEST_LIMIT`,
  `POCKETCOMPUTE_PAIR_POLL_LIMIT`, and `POCKETCOMPUTE_PAIR_RATE_WINDOW_SECONDS`.
- **Coordinator API & local admin console (`services/coordinator/app.py`,
  `admin_ui.py`):** Added rate-limited `POST /api/v1/pair/status` (requires
  constant-time `claim_token` verification before disclosing state),
  admin-protected `GET /api/v1/pair/requests`, bearer-authenticated
  `GET /api/v1/sessions/me` and atomic `POST /api/v1/sessions/renew`, and
  distinct `401` error codes (`invalid_authentication`, `session_expired`,
  `session_revoked`, `access_revoked`). Added loopback-only `GET /admin`
  management console with per-request CSP nonce, `X-Content-Type-Options:
  nosniff`, `Cache-Control: no-store`, in-memory `X-Coordinator-Token` input,
  and strict `textContent` rendering (no `innerHTML` with API data). USB
  loopback HTTP has no TLS; ADB is not application trust.
- **Android pairing/auth layer (`apps/android-worker/.../auth/`):** Added
  `AndroidKeystoreCredentialStore` (AES/GCM/NoPadding 256-bit Keystore key,
  random `node_id` without MAC/IMEI/`ANDROID_ID`, immediate deletion of
  `claim_token` upon claim), `WorkerPairingClient` (loopback-only enforcement,
  64 KiB body cap, strict JSON validation, redacted error/model `toString()`),
  and mutex-serialized `WorkerAuthCoordinator` (auto-renewal within 5 min,
  one-time profile upload per session, token preservation on transient errors
  and manual Disconnect, `CancellationException` propagation).
- **Android integration (`CoordinatorConnectivity.kt`, `MainActivity.kt`):**
  Added header-capable transport adapter and wired `WorkerAuthCoordinator` into
  `CoordinatorConnectivityViewModel` while preserving Stage 1 manual
  Connect/Disconnect and lifecycle-generation guarantees. Added the
  **Application Trust & Auth** UI section with contextual Request Pairing,
  Check Status, Renew Session, and Clear Pairing controls and an explicit
  loopback-HTTP (no TLS) notice.
- **Tests & verification (2026-12-26):** Added Stage 2 coordinator/security
  tests (`tests/test_stage2_auth.py`) and Android JVM unit tests
  (`WorkerAuthTest.kt`). Verified sequentially:
  - Python 3.15.2 `.\.venv\Scripts\python.exe -m pytest -v` — **113 passed, 1
    warning** (pre-existing `StarletteDeprecationWarning` for `httpx`/`httpx2`).
  - `compileall -q shared services tests`, `pip check`, and `git diff --check`
    — passed.
  - Android `.\gradlew.bat :app:testDebugUnitTest :app:assembleDebug` —
    `BUILD SUCCESSFUL`; **57 passed, 0 failed, 0 errors, 0 skipped**
    (`WorkerAuthTest`: 14, `CoordinatorConnectivityTest`: 39,
    `CapabilityProfileTest`: 3, `ProtocolCapabilityMapperTest`: 1).
- **Remaining / pending:** Task execution, scheduling, bulk transfer, Tauri
  desktop UI, LAN TLS/certificate pinning, and GPU compute remain
  unimplemented.

## Milestone 2 Stage 3 — Authenticated WebSocket hardening & physical-device validation

- **Coordinator WebSocket hardening (`services/coordinator/app.py`,
  `connections.py`, `config.py`):** Added config defaults
  (`websocket_heartbeat_interval_seconds=20`,
  `websocket_max_message_bytes=65536`, `websocket_message_rate_limit=30`,
  `websocket_rate_window_seconds=60.0`), pre-accept query-param token rejection
  (`4401 token_in_query_forbidden`), header-only `Authorization: Bearer` auth
  with distinct `4401` reasons (`invalid_authentication`, `session_expired`,
  `session_revoked`, `access_revoked`, `node_access_denied`), per-connection
  rate limiting (`1008 rate_limit_exceeded`), 64 KiB frame cap (`1009
  message_too_large`), bounded 128-entry duplicate `message_id` tracker
  (`duplicate_message`), per-heartbeat session re-validation, `connection.ready`
  intervals, `heartbeat.ack` echoing `ack_message_id`, and `4001 superseded`
  replacement handling. Legacy Milestone 1 close reasons (`"session expired"`,
  `"idle timeout"`, `"protocol version mismatch"`) are preserved on their
  original paths.
- **Android RFC 6455 WebSocket client & manager (`apps/android-worker/.../ws/`):**
  Added pure-JDK `WorkerWebSocketClient` (loopback-only `ws://`, header-only
  auth, query rejection, masked client frames, 64 KiB cap, Ping->Pong,
  `MessageDigest.isEqual` accept verification) and `WorkerWebSocketManager`
  (single-flight loop, aligned heartbeat interval, bounded exponential backoff,
  distinct `EXPIRED`/`REVOKED`/`AUTH_FAILED` states), wired into
  `CoordinatorConnectivityViewModel` and `MainActivity` (**WebSocket Control
  Channel** status lines).
- **Real-hardware bug caught & fixed:** Live device E2E caught a 1-hex-digit
  RFC 6455 `WS_MAGIC_GUID` typo in `WorkerWebSocketClient.kt:35` (`95AB` ->
  `C5AB`). Fixed and covered by the RFC 6455 §1.3 test vector in
  `WorkerWebSocketTest.kt`.
- **Tests & physical-device validation (`docs/STAGE_3_VALIDATION.md`):**
  - Added `tests/test_stage3_websocket.py` (24/24 passed alongside 34/34 in
    `tests/test_coordinator.py` in owner run; final full-suite Python total
    full Python 3.15.2 suite verified `137 passed, 1 warning` in `22.56s`;
    `compileall`, `pip check`, and `git diff --check` passed; independent
    audit verdict: **PASS**, 0 Critical / 0 High / 0 Medium / 2 Low). Updated
    `heartbeat_payload()` in
    `tests/test_coordinator.py` to emit unique `message_id` values.
  - Android `.\gradlew.bat :app:testDebugUnitTest :app:assembleDebug` —
    `BUILD SUCCESSFUL`; **64/64 passed** (`WorkerWebSocketTest`: 7,
    `WorkerAuthTest`: 14, `CoordinatorConnectivityTest`: 39,
    `CapabilityProfileTest`: 3, `ProtocolCapabilityMapperTest`: 1).
  - Real-device E2E via `scripts/validate_stage3_device.py` on **Infinix X6815B**
    (`0788731237162842`, Android 12, ARM64) passed all 16 automated checks
    (auto ADB discovery/reverse, headers, reachability, pairing, claim, live WS
    heartbeat ack, Keystore restart persistence, session renewal, coordinator
    restart recovery, mid-connection revocation, unpair, clean logcat with 0
    leaked tokens / 0 fatal crashes). Physical USB unplug/replug and
    device-side ADB RSA prompt revocation remain pending human tests.
- **Design-only proposal:** Added `docs/LAN_TLS_PROPOSAL.md` (**PROPOSAL ONLY —
  NOT IMPLEMENTED**). USB loopback transport uses plain HTTP/WS (no TLS).

## Permanent Android endpoint & Windows ADB PATH fix

- **Root cause:** Earlier `scripts/validate_stage3_device.py` wrote
  `coordinator_port=18000` into `shared_prefs/pocketcompute_connectivity.xml`
  via `run-as`. The script is updated to map `adb reverse tcp:8000 tcp:<port>`
  without modifying persistent app preferences.
- **Android endpoint hardening (`CoordinatorConnectivity.kt`, `MainActivity.kt`):**
  Unified HTTP and WebSocket URLs behind a single `CoordinatorEndpoint`
  (`baseUrl` + validated `webSocketUrl(nodeId)`), displayed the actual active
  coordinator URL in the UI, and added safe one-time migration of stale
  loopback port `18000` -> `8000` in `CoordinatorEndpointPreferences` (updating
  only `pocketcompute_connectivity`; Keystore credentials, `nodeId`, pairing,
  and session state untouched; invalid persisted values fall back safely).
- **Windows ADB `PATH` helper (`scripts/setup_adb_path.ps1`):** Added an
  idempotent, no-admin PowerShell 5.1+ script (`-DryRun`, `-SkipDeviceCheck`,
  `-SdkPath`) to append `platform-tools` to User `PATH` safely and update the
  current session when dot-sourced. Coordinator ADB discovery continues working
  independently of `PATH`.
- **Expected production ports:** Coordinator `127.0.0.1:8000`,
  `adb reverse tcp:8000 tcp:8000`, WebSocket
  `ws://127.0.0.1:8000/api/v1/ws/worker/{node_id}`.
- **Live check status:** Pending final verification once integration completes.

## Foundation Hardening Milestone (2026-12-27)

Completed prior to Stage 4 (no Stage 4 execution/scheduler work started):

- **CI & script hardening (`P0-1`):** Split `.github/workflows/ci.yml` into
  `coordinator-ubuntu` (`ubuntu-latest`), `coordinator-windows`
  (`windows-latest`), and `android` (`ubuntu-latest`, JDK 17 + Gradle 8.10)
  with read-only permissions. Marked Windows PowerShell tests with
  `skipif(sys.platform != "win32")` (keeping the cross-platform leak check on
  Ubuntu) and added Python fallback to `sys.executable` when `.venv` is absent.
  Hardened `scripts/start_coordinator.ps1` (preserving local Android auto-launch
  changes): added `-AdminPort` (default `8001`), `-SkipAppLaunch`, fail-closed
  non-loopback rejection, `-DryRun` skipping `adb start-server`, package-name
  allowlist + `^package:` check, and consistent PS7 stderr guards.
- **Database & worker state (`P0-2`, `P0-3`, Section 8):** Centralized SQLite
  `_open_connection()` PRAGMAs (`busy_timeout=10000`, `synchronous=NORMAL`,
  `foreign_keys=ON`), transactional `PRAGMA user_version` migrations
  (`v0 -> v1 -> v2`, no `executescript()` inside migrations),
  `immediate_transaction()` on atomic writes, `_is_expired_timestamp()` for
  sessions/claims, non-destructive terminal-record retention pruning,
  startup recovery of stale `available`/`busy` nodes to `offline`/`idle`
  (preserving `pending`/`paused`), separated `availability_state` and
  `execution_load` columns, synchronous `ConnectionRegistry.pop_node()`
  preserving `bcfea41` disconnect safety, and restricted-endpoint idempotent
  renewal grace window (`X-Idempotency-Key`, fixed 60s window, max 3 retries,
  immediate revocation on all other endpoints, immediate grace clearing on
  confirm/revoke/re-pair/unpair).
- **Security & transport boundaries (`P1-1`):** Strict loopback-only binding
  enforcement (`0.0.0.0`, `::`, LAN IPs rejected); separate `create_worker_app`
  (`127.0.0.1:8000`) and `create_admin_app` (`127.0.0.1:8001`) listeners
  sharing one `CoordinatorRuntime`; worker-only `/api/v1/handshake`; approved
  `cryptography==51.0.1` ECDSA P-256 coordinator identity &
  `POST /api/v1/auth/challenge`; deterministic 6-digit SAS pairing code
  (`pocketcompute-pair-sas-v1`, verified locally on Android and required on
  `POST /api/v1/pair/confirm` when `approve=True`); streaming 64 KiB HTTP body
  cap (`413`), Uvicorn `ws_max_size=65536` / `ws_max_queue=16` /
  `ws_per_message_deflate=False` / `server_header=False` /
  `limit_concurrency`; strict `Host`/`Origin` middleware; UTF-8 safe
  `admin_tokens_match` (fixes non-ASCII HTTP 500); expanded WS query-param
  rejection; case-insensitive Bearer parsing; sanitized `X-Request-ID` and WS
  log `node_id`; security headers on all HTTP responses.
- **Android hardening:** Pure-JCA `CoordinatorIdentityVerifier` (native on
  `minSdk=31`, static P-256 order constant) verifying challenge **before**
  sending bearer tokens on HTTP and every WS connect/reconnect; non-destructive
  `"Trust & Pin Coordinator"` migration preserving existing Infinix Keystore
  credentials; mismatch stops auto-retries without wiping credentials; local
  SAS verification + fingerprint display; scheduled pre-expiry renewal timer
  with single-flight coalescing, TOCTOU fixes, `AUTHENTICATING` during manual
  renew, `shouldApply` guards, `.commit()` credential persistence, and
  `pendingRenewalKey` retry; `if (!isChangingConfigurations)` rotation fix;
  off-UI-thread profiler; CRLF token checks; best-effort WS Close frame.
- **Documentation & ADRs:** Added ADR-011 (superseding ADR-006 for this
  milestone) and ADR-012; synced `README.md`, `PROJECT_MEMORY.md`,
  `docs/development.md`, `docs/SECURITY_SPEC.md`, and
  `docs/android-worker-architecture.md`.
- **Deferred:** OkHttp migration, Android Foreground Service (avoid `dataSync`
  6h/24h cap on API 35), LAN TLS (`docs/LAN_TLS_PROPOSAL.md`), and Stage 4
  execution/scheduler.
- **Verification (2026-12-27):**
  - Python 3.15.2 `.\.venv\Scripts\python.exe -m pytest -v`: **255 passed, 1
    warning** (`123.66s`, pre-existing `StarletteDeprecationWarning`).
  - `compileall -q shared services tests scripts`: passed (exit 0).
  - `pip check`: `No broken requirements found.` (exit 0, includes
    `cryptography==51.0.1`).
  - Android `.\gradlew.bat :app:testDebugUnitTest :app:assembleDebug`:
    `BUILD SUCCESSFUL`; **94 passed, 0 failed, 0 errors, 0 skipped**
    (`CoordinatorIdentityVerifierTest`: 4, `WorkerAuthTest`: 26,
    `CoordinatorConnectivityTest`: 43, `WorkerWebSocketTest`: 17,
    `CapabilityProfileTest`: 3, `ProtocolCapabilityMapperTest`: 1).
  - **Final physical-device E2E verification (2026-12-27, Infinix X6815B `0788731237162842`):**
    - Stopped confirmed old single-listener coordinator (PID `11780` / shim `6164`).
    - Started hardened dual-listener coordinator via `scripts/start_coordinator.ps1 -SkipAppLaunch`: worker `127.0.0.1:8000`, admin `127.0.0.1:8001` (never passed to `adb reverse`).
    - Confirmed worker `/api/v1/handshake` advertises worker routes only + ECDSA P-256 SPKI & fingerprint `sha256:1283809cae52533c12f4bf9c6f60b5b2421060511826f9ce6ee851d830addeb0`; admin routes return `404` on `:8000`; `/admin` serves CSP nonce + `X-Frame-Options: DENY` + `nosniff` + `no-store` on `:8001`; non-ASCII admin token returns `401`; bad `Host`/cross `Origin` return `403`; 70 KiB POST body returns `413`; `POST /api/v1/auth/challenge` signature verifies; `data/coordinator_identity_p256.pem` ACL restricted to current user (`PARTHIV\ppart:(F)`).
    - Live SQLite DB migrated cleanly `user_version: 0 -> 2`, preserving node `android-e2bb5ed951fbde09e2d7aee9b3682d3c` and active session `5db0c30f-5c80-4798-a8e4-37469c61adbb`.
    - Installed hardened debug APK in place (`adb install -r`, preserving `firstInstallTime=2026-12-22 21:47:38`, node ID, and Keystore credentials). Pre-pin UI displayed the exact matching fingerprint and refused to send bearer credentials (`Control channel: DISCONNECTED`, coordinator showed `connected: false`).
    - After owner-approved **Trust & Pin Coordinator**: `AUTHENTICATED`, `Control channel: CONNECTED`, fresh `Last heartbeat ack`, same session `5db0c30f-5c80-4798-a8e4-37469c61adbb` (`2026-12-28T05:58:07.987028Z`), no re-pairing.
    - Controlled coordinator restart (`instance_id` `52e0c5e2...` -> `f9a0f382...`, identity key SHA-256 unchanged): automatic reconnection in ~1 s, same node & session reused, fresh `Last heartbeat ack`, `status='available'`, `availability_state='active'`, `execution_load='idle'`, `connected=true`, `session_active=true`.
    - Logcat scan (`3302` lines): `has_admin_token=False`, `has_bearer_literal=False`, `has_fatal_pocketcompute=False`. Coordinator sanitized log: `token_leaked_in_log=False`.
    - Isolated live Uvicorn renewal smoke test (ephemeral ports `18100`/`18101`, temp SQLite DB): challenge verify, missing SAS `409`, SAS confirm `200`, claim, `X-Idempotency-Key` renew + retry, old-token `401` on `/sessions/me`, confirm closes grace, single active session, immediate admin revoke (`PASS`).
  - **Verification fixes & final regression (`4d6b7bf`, `e4b8c17`):**
    - Fixed `SessionCleanupGate._last_cleanup = None` (previously `0.0`, skipping first cleanup on fresh CI VMs with monotonic uptime `< 60s`) + regression test.
    - Isolated `test_premature_child_exit_cleans_up_without_leaving_token` from real `adb start-server` daemon handles on `windows-latest`; added job `timeout-minutes` guards in `.github/workflows/ci.yml`.
    - Added `*.pem` and `data/` to `.gitignore` (`e4b8c17`) so local ECDSA identity private keys cannot be accidentally committed.
    - Local Python 3.15.2 `pytest -v`: **256 passed, 1 warning in 162.70s** (`compileall`, `pip check`, `git diff --check` all exit 0).
    - Local Android `:app:testDebugUnitTest :app:assembleDebug`: **BUILD SUCCESSFUL** (**94 passed, 0 failed, 0 errors, 0 skipped**).
  - **Remote GitHub Actions CI (run `52141845172`, commit `e4b8c17`):**
    - `Coordinator and protocol checks (Ubuntu)` (`161233758395`): **success** in `39s` (`218 passed, 38 skipped, 1 warning in 13.76s`).
    - `Coordinator and PowerShell script checks (Windows)` (`161233757284`): **success** in `2m14s` (`255 passed, 1 skipped, 1 warning in 65.11s`; skipped `test_backup_copy_of_repo_database_preserves_original` because `data/` is gitignored).
    - `Android unit tests and debug build` (`161233755691`): **success** in `1m22s` on rerun (initial attempt hit a pre-existing timing race in `CoordinatorConnectivityTest.backgroundForegroundTransitionsPreserveManualDisconnect`, where `reconnected.complete(Unit)` fires before `state` transitions to `CONNECTED` — noted as a Low test-reliability item).
  - **Final status:** All Foundation Hardening acceptance gates **PASSED**; ready for owner authorization to begin **Stage 4 — Workload Execution Framework**.

## Stage 4 — Workload Execution Framework (2026-12-27)

Implemented and physically verified across Windows x86_64 and Infinix X6815B
ARM64 (no push to GitHub):

- **Shared protocol & golden fixture:** Added
  `shared/protocol/workloads.py` (versioned Pydantic v2 models, `extra="forbid"`,
  Q28 bounds, task/unit/attempt states) and
  `shared/protocol/fixtures/mandelbrot_golden_v1.json` (bit-for-bit parity
  verified in both Python and Kotlin JVM tests). Extended
  `shared/protocol/events.py` with `task.*` and `work.*` events.
- **Allow-listed handler registry & Q28 Mandelbrot:** Added
  `services/execution/handlers.py` and Android
  `execution/WorkloadHandlers.kt` implementing
  `pocketcompute.mandelbrot.fixed_point@1.0.0` (pure signed 64-bit Q28 integer
  arithmetic, zero floating point, big-endian uint16 Base64 tile outputs with
  SHA-256 verification). Unknown handlers are rejected everywhere.
- **Persistent task lifecycle (SQLite v3):** Upgraded `services/coordinator/db.py`
  to `SCHEMA_VERSION = 3` (`node_handlers`, `tasks`, `work_units`,
  `work_attempts`) with transactional `BEGIN IMMEDIATE` transitions,
  `idempotency_key` dedup, single-unit-per-worker concurrency, lease/deadline
  expiry, retry bounds, stale/duplicate rejection, and synchronous disconnect
  + startup recovery preserving `bcfea41`.
- **Coordinator routes:** Separated admin task routes (`/api/v1/tasks`,
  `/api/v1/tasks/{id}`, `/api/v1/tasks/{id}/cancel`, `/api/v1/work/reclaim`) on
  `:8001` from worker routes (`/api/v1/handlers`, `/api/v1/nodes/{id}/handlers`,
  `/api/v1/work/claim`, `/api/v1/work/progress`, `/api/v1/work/result`) on
  `:8000`, with WS `work.available`/`work.cancelled` wakeups and deterministic
  out-of-lock aggregation.
- **Workers:** Added standalone subprocess-isolated Windows worker
  (`services/worker/`) with timeout/cancel/crash handling, throttled ≥25%
  progress reporting, and bounded 30s challenge cache; added foreground-scoped
  Android CPU worker (`apps/android-worker/.../execution/`) + minimal
  **Workload Execution (CPU)** UI card (zero new Gradle deps, zero GPU
  compute, zero Foreground Service).
- **Verification (2026-12-27):**
  - Python 3.15.2 `pytest -v`: **264 passed, 1 warning in 160.72s**
    (`compileall`, `pip check`, `git diff --check` all exit 0).
  - Android `:app:testDebugUnitTest :app:assembleDebug`: **BUILD SUCCESSFUL**
    (**99 passed, 0 failed, 0 errors, 0 skipped**, including
    `WorkloadExecutionTest` 5/5).
  - **Physical distributed E2E (`python -m scripts.demo_stage4_distributed`):**
    `task-a6ea69b4788647158ab1` (`128x128`, 16 `32x32` tiles, `max_iterations=256`)
    -> `COMPLETED` (`16/16`, `failed=0`, `11,192ms`),
    `executed_by_nodes={'android-e2bb5ed951fbde09e2d7aee9b3682d3c': 8, 'windows-demo-worker': 8}`,
    exact match to single-device reference SHA-256
    `sha256:2edb37c80b68d677cdd384178cbadc4c6c4fbc6055567fdd68811c8345962f69`
    (`min=1`, `max=256`, `checksum_sum_u64=783496`). Live DB migrated `v2 -> v3`
    preserving the real Infinix node, pin, and active session; temporary
    Windows demo worker cleaned up.
- **Docs & ADR:** Added `docs/STAGE_4_WORKLOAD_EXECUTION.md` and ADR-013;
  updated `README.md` and `PROGRESS.md`.
- **Remote CI:** Not pushed (per instruction — awaiting owner authorization).

## Stage 4.1 — Reliability Audit, Benchmarking & Temporary Dashboard (2026-12-28)

Verified, hardened, benchmarked, and instrumented Stage 4 without starting
Stage 5 or modifying production architecture (details in
`docs/STAGE_4_1_VERIFICATION.md`):

- **Reliability defects fixed:**
  - Enforced `StrictInt` on workload integer fields in
    `shared/protocol/workloads.py` (rejects `bool`, `float`, `str` coercion).
  - Added `invalidate_verification_cache()` in `services/worker/client.py`
    (clears 30s cache on HTTP 401/403/5xx, timeouts, network errors, loop exit,
    and challenge failures) and guarded transient progress errors.
  - Added `proc.kill()` fallback, `cancel_join_thread()`, and `proc.close()`
    in `services/worker/executor.py`.
  - Fixed `submit_work_result` finalization race/exception handling and cleared
    `result_sha256` on `aggregation_failed` in `services/coordinator/app.py`.
  - Filtered `status != 'pending'`, moved `(handler_id, handler_version)`
    filtering into SQL in `claim_next_work_unit`, and enforced deadline checks
    in `has_queued_work_for_node` (`services/coordinator/db.py`).
  - Cleared Android challenge cache on HTTP/IO failures, guarded UI reset in
    `finally` with `isCurrentOwner`, and stopped counting `task_cancelled` as
    `_failedUnits` (`WorkerExecutionCoordinator.kt`).
- **Tests added & passing:**
  - Python 3.15.2 `pytest -q`: **290 passed, 1 warning in 137.37s** (new
    `tests/test_stage41_reliability.py` 22/22, `tests/test_stage41_dashboard.py`
    4/4). `compileall`, `pip check`, `git diff --check` all exit `0`.
  - Android `:app:assembleDebug`: **BUILD SUCCESSFUL**;
    `WorkloadExecutionTest` **8/8 passed** (3 new Stage 4.1 tests). One
    pre-existing transient Windows loopback teardown race in
    `WorkerWebSocketTest.loopbackServerParsesStateEventFrame` passed on
    immediate re-run (`BUILD SUCCESSFUL in 10s`).
- **Benchmark runner & measured results (`scripts/benchmark_stage4.py`):**
  - Identical `128x128`, 16-tile (`32x32`), `max_iterations=256` Q28 Mandelbrot
    fixture (`sha256:2edb37c80b68d677cdd384178cbadc4c6c4fbc6055567fdd68811c8345962f69`).
  - In-process Python reference: `206.96 ms`.
  - Windows-only isolated physical benchmark (`1` warm-up + `3` measured):
    **3/3 valid**, median **`20,472.51 ms`** (`min=19,785.92`, `max=20,808.94`,
    `stddev=521.4 ms`, tiles `16W/0A`), exposing ~1.25s/tile Python `spawn`
    overhead.
  - Multi-rep Android-only and distributed runs against live coordinator PID
    `17060` were not executed because its ephemeral in-memory admin token was
    unavailable (PID `17060` intentionally preserved; exact command documented).
- **Temporary local dashboard (`tools/dashboard/`):**
  - Replaced the initial mock/DEMO dashboard (`demo_data.py` deleted) with a
    **real dataset ingestion, partitioning, execution, monitoring, and
    result-verification console** (loopback-only `127.0.0.1:8090`, zero extra
    dependencies, zero fictional data, server-side-only admin token).
  - Added registered, versioned, allow-listed deterministic CPU dataset handler
    **`pocketcompute.text.wordcount@1.0.0`** in shared protocol, Python, and
    Android Kotlin (`TextWordCountHandler`) with shared golden fixture
    `shared/protocol/fixtures/text_wordcount_golden_v1.json` (bit-for-bit
    parity verified across Python and Kotlin JVM tests).
  - Bundled verbatim real public datasets (`tools/dashboard/datasets/SOURCES.md`):
    `sherlock_scandal_excerpt.txt` (`19,972` B, Project Gutenberg #1661, Public
    Domain) and `iris.csv` (`4,551` B, UCI ML Repository, CC BY 4.0), plus
    validated user upload (`.txt/.csv/.log/.md`, <= 40 KiB UTF-8).
  - Final verification: Python **291 passed, 1 warning in 152.00s**;
    Android **103/103 passed** (`WorkloadExecutionTest` 9/9) + debug build
    `BUILD SUCCESSFUL`; `compileall`, `pip check`, `git diff --check` exit `0`.
  - Real Windows subprocess E2E (`sherlock_scandal_excerpt.txt`, 5 chunks):
    `task-31f1e67fcf0047c1b733` -> `COMPLETED`, `verified=True`, `8,207.4 ms`,
    `468` lines, `3,521` tokens, `1,136` unique, reconstructed SHA-256 exact
    match (`sha256:31d67d8d...`), result SHA-256
    `sha256:7d69e6f693678f893c1321124cd9c011a5bc54e2bf4030bcda20c0e105ad4e56`.
  - Physical Android `text.wordcount` execution requires installing the rebuilt
    debug APK (`adb install -r`) and restarting coordinator PID `17060` so it
    loads the new handler registry.
- **Remote CI:** Not pushed (per instruction — awaiting owner authorization).

## Stage 4.2 — Reusable Windows Worker Pool & Controlled Benchmarking (2026-12-28)

Replaced per-work-unit Windows `spawn` overhead with a bounded, slot-isolated
`ReusableWorkerPool` (details in `docs/STAGE_4_2_VERIFICATION.md`):

- **Architecture (`services/worker/executor.py`, `client.py`, `__main__.py`):**
  - Persistent `spawn` worker slots (`DEFAULT_POOL_SIZE = 1`,
    `MAX_ALLOWED_POOL_SIZE = 4`, configurable via
    `POCKETCOMPUTE_WINDOWS_POOL_SIZE`).
  - Bounded `req_queue` (`2`), `resp_queue` (`32`), and submission queue
    (`max(4, max_workers * 4)`) with explicit `request_id`/`task_id`/
    `work_unit_id`/`attempt_id` correlation, cooperative + `terminate()`/
    `kill()` cancel/timeout, per-slot crash restart, and leak-free shutdown.
  - Preserved backward-compatible `execute_unit_isolated(..., pool=...)` and
    added `execute_unit_spawn_once(...)` solely for baseline comparison.
- **Controlled Windows pool benchmarks (`scripts/benchmark_pool_stage42.py`,
  `1` warm-up + `3` measured each, isolated temp coordinator/DB, all hashes
  `VALID`):**
  - `sherlock_scandal_excerpt.txt` (`19,972` B, 5 chunks): `6,548.83 ms` →
    **`849.76 ms`** (`pool_1`, **7.71× speedup**, `init=998.98 ms`, `1` PID;
    `pool_2=915.65 ms`, `pool_4=873.26 ms`).
  - `iris.csv` (`4,551` B, 4 chunks): `4,869.57 ms` → **`920.99 ms`** (`pool_1`,
    **5.29× speedup**, `init=952.62 ms`, `1` PID; `pool_2=881.65 ms`).
  - `mandelbrot_128x128_16tiles`: `22,179.59 ms` → **`4,264.90 ms`** (`pool_1`,
    **5.20× speedup**, `init=1,194.92 ms`, `1` PID; `pool_2=4,407.58 ms`,
    `pool_4=4,337.66 ms`).
  - Because `pool_1` won on median runtime, startup time, and RAM under the
    single-active-unit-per-worker invariant, `DEFAULT_POOL_SIZE` was set to `1`.
- **Physical Android-only / distributed multi-rep status:** **`BLOCKED`** —
  running coordinator PID `15472` (already serving both `mandelbrot` and
  `text.wordcount`) holds an ephemeral in-memory admin token unavailable to
  this session and was preserved untouched. Infinix X6815B APK is already
  updated (`2026-12-28 19:02:38`).
- **Dashboard integration:** Added live `pool` telemetry (active/max/busy/idle,
  queue depth, restarts, failed count, startup & exec ms) to the Windows worker
  card in `tools/dashboard/server.py` and `tools/dashboard/ui.py`.
- **Verification:** Python 3.15.2 `pytest -q`: **298 passed, 1 warning in
  144.37s** (`tests/test_stage42_worker_pool.py` 7/7); `compileall`,
  `pip check`, `git diff --check` all exit `0`. Android code unchanged
  (Stage 4.1 `103/103` JVM tests + debug build remain valid).
- **Remote CI:** Not pushed (awaiting owner authorization).

## Dashboard & Coordinator 429 / Connection-Error Fix (2026-12-28)

- **Root causes:**
  1. **Coordinator `429`:** `admin_auth_limiter` enforces `60 req / 60s` on
     `admin:127.0.0.1`, while the dashboard browser polled `setInterval(..., 3000)`
     triggering 4 admin calls per cycle (`snapshot`, `tasks`, `events/recent`,
     and unconditional `tasks/{id}` even on terminal tasks) = **`80 req / 60s`**,
     plus 4 more hits on submit.
  2. **Dashboard `429`:** `tools/dashboard/server.py` forwarded coordinator `429`
     directly without caching, coalescing, `Retry-After` forwarding, or backoff.
  3. **`ERR_CONNECTION_RESET` / `ERR_CONNECTION_REFUSED`:** Unbounded
     `ThreadingHTTPServer` socket churn (`65` `TIME_WAIT` sockets observed on
     `:8090`), missing exception boundary around `do_GET`/`do_POST`, and dashboard
     process replacement (`PID 1064` → `PID 11348` at `19:31:17`). No Python crash
     entries appeared in Windows Application Event Log.
- **Fixes (`tools/dashboard/server.py`, `tools/dashboard/ui.py`):**
  - Added bounded concurrency (`_BoundedThreadingHTTPServer`, max `16` concurrent
    requests, `allow_reuse_address`, `daemon_threads`, `handle_error` guard,
    request timeout `10s`) and top-level exception boundaries (`500` JSON instead
    of dropped sockets).
  - Added `4.0s` coalescing cache for coordinator state, immutable terminal-task
    cache, `2.0s` active-task cache, `Retry-After` forwarding, server-side `429`
    backoff guard, and `idempotency_key` submission deduplication.
  - Replaced `setInterval(loadState, 3000)` with single non-overlapping recursive
    `setTimeout` (`5s` active / `10s` idle → `18–36` admin req/min, well under
    `60/60s`), terminal-state task polling stop, `Retry-After` + exponential
    backoff with jitter, `visibilitychange` pause, `beforeunload`/`pagehide`
    cleanup, and in-flight `submitInFlight` button lock.
  - Kept coordinator rate limits and security model completely unchanged.
- **Verification:** Python 3.15.2 `pytest -q`: **300 passed, 1 warning in
  221.52s** (`tests/test_stage41_dashboard.py` 6/6 including coalescing,
  terminal cache, `429` backoff, dedupe, and handler exception survival);
  `compileall`, `pip check`, `git diff --check` all exit `0`.
- **Operational note:** Coordinator PID `7504` (`:8000`/`:8001`) requires no
  restart; restart only dashboard PID `11348` (`:8090`) to load the updated
  server/UI code.
- **Remote CI:** Not pushed.

## Stage 4.3 — Physical Cross-Device Verification & Controlled Benchmarking (2026-12-30)

- **Scope:** Verified real physical execution of `pocketcompute.text.wordcount@1.0.0`
  across `android`, `windows`, and `distributed` modes on live coordinator
  (`PID 5236`, `:8000`/`:8001`), dashboard (`PID 11272`, `:8090`, in-page admin
  token), Windows reusable pool worker (`windows-dashboard-local`), and physical
  **Infinix X6815B** (`0788731237162842`, Android 12 / API 31, ARM64).
- **Historical evidence preserved (excluded from Stage 4.3 stats):**
  `task-00906acdc46e4d5e98a4` (`4` Android / `1` Windows, `5/5`,
  `sha256:7d69e6f693678f893c1321124cd9c011a5bc54e2bf4030bcda20c0e105ad4e56`).
- **Sherlock controlled benchmarks (`19,972` B, `5` units, 1 warm-up + 3 measured/mode;
  12/12 `COMPLETED`, `0` retries, `0` failures, exact reference hash match):**
  - Android-only: median **`2,300.55 ms`** (mean `2,208.52`, min `2,003.81`, max `2,321.20`).
  - Windows-only: median **`2,038.52 ms`** (mean `2,593.96`, min `1,906.21`, max `3,837.14`).
  - Distributed: median **`1,901.41 ms`** (mean `8,207.71`, min `1,741.56`, max `20,980.16`).
  - Median speedups: `dist/android = 1.21×`, `dist/windows = 1.072×`, `windows/android = 1.129×`.
  - Actual CPU compute remained `22–26 ms` (Windows) and `501–733 ms` (Android);
    multi-second Windows-involved tail spikes (`16.7–46.7 s`) occurred outside
    compute (`duration_ms=4–7 ms`) and are documented honestly in
    `STAGE_4_3_VERIFICATION.md`.
- **Iris CSV (`4,551` B, `4` units):** all 3 modes matched independent reference
  `sha256:02d0bff45d5a17dfda02a0df795249a286d1a111dfb640c23804585e281a29d3`
  (`android` `1,642.97 ms`, `windows` `16,685.43 ms`, `distributed` `18,340.61 ms`
  where Android claimed `4/4`).
- **Verification:** Android `124` JVM tests + debug APK (`BUILD SUCCESSFUL in 17s`);
  Python `313 passed, 1 warning in 187.74s`; `compileall`, `pip check`,
  `git diff --check` all exit `0`.
- **Full report & Stage 5 assessment:** `STAGE_4_3_VERIFICATION.md`.
- **Pre-merge trace & P0/P1 fixes (2026-12-30):** Confirmed `16–46 s` spikes were caused by shared `ip:127.0.0.1` `HTTP 429` (`120 req/60 s`) compounded by per-op backoff and `progress 429 → challenge 429` cascades (max HTTP RTT `110.85 ms`, max pool wait `0.18 ms`). Implemented P0 admin-token preservation + persistent `unverified` card status + `Content-Type: application/json` / `Sec-Fetch-Site` / local invalid-auth throttle in `tools/dashboard/server.py` and `ui.py`, and P1 progress throttling (`0.5 s`), shared worker cooldown, first-failure `Retry-After` respect, and `100 ms` Windows dashboard loop pacing. Post-fix 12-run Sherlock check (non-comparable to the 9-run pre-fix trace; security fix with partial `429` mitigation): `0` spikes in `5` `windows`-only runs, `0` spikes in `3` `android`-only runs, `1` burst spike (`46.63 s` runner `time.monotonic()`, `46.45 s` SQLite span, `26.10 s + 19.53 s = 45.63 s` stall sum) in `distributed-4` where all `10` `429`s occurred. Full Python suite on `0b2c3e1`: **`316 passed, 1 warning in 147.60s`**; `compileall`, `pip check`, `git diff --check` exit `0`. Follow-ups tracked in `STAGE_4_3_VERIFICATION.md`: cooldown vs. lease expiry / `max_attempts`, Android backoff & progress throttling, and requests per unit.
- **Remote CI:** PR #1 opened at `8157650` (not merged).

## Stage 5.1 — Execution Pipeline Observability & Latency Analysis (2026-12-30)

- **Bounded SQLite trace store (`services/coordinator/db.py`):** Added `execution_traces` table via `_ensure_execution_traces_table()` (auto-created non-destructively on both fresh and existing v3 databases, `PRAGMA user_version = 3` preserved). Bounded retention (`10,000` rows max), strict metadata allow-list (zero tokens/payloads/dataset contents), best-effort writes.
- **Pipeline instrumentation (`services/coordinator/app.py`):** Instrumented `task.submitted`, `task.validated`, `task.persisted`, `work.assigned`, `work.progress`, `work.result_received`, `work.result_validated`, `work.completed` / `work.failed`, `task.aggregation_completed`, `task.completed`, and `task.cancelled` using `time.perf_counter()` durations + UTC chronology.
- **Authenticated API & Dashboard:** Added loopback+token-protected `GET /api/v1/tasks/{task_id}/trace` and dashboard proxy `GET /api/dashboard/tasks/{task_id}/trace` with an on-demand **Load Trace** UI panel (never auto-polled).
- **Measured Sherlock stage breakdown (`1` warm-up + `3` measured/mode, `8 s` spacing, `12/12` hash match):**
  - Coordinator overhead is negligible (`~35 ms` total): validation `0.40–1.15 ms`, SQLite persist `17.20–23.86 ms`, aggregation `11.26–13.82 ms`.
  - Uncontended queue→claim latency dominates: `windows` `625–654 ms`, `android` `842–862 ms`, `distributed` `367–394 ms`.
  - Wall medians: `windows` `1,618.64 ms` (`0` spikes), `android` `2,165.53 ms` (`1` spike `12,779.0 ms`), `distributed` `1,309.52 ms` (`1` spike `16,496.7 ms`).
- **Full report:** `STAGE_5_1_EXECUTION_OBSERVABILITY.md`.
- **Tests:** Added `tests/test_stage51_observability.py` (`3/3` passed after remediation); full Python suite **`319 passed, 1 warning in 206.47s`**; Android `:app:testDebugUnitTest :app:assembleDebug` **`BUILD SUCCESSFUL in 39s`**.
- **Deep audit remediation (`STAGE_5_1_DEEP_AUDIT_REMEDIATION.md`):** Fixed all 12 audit findings (retry cross-attempt math, summary truncation at `limit=200`, in-tx `SAVEPOINT` tracing cutting 5-unit SQLite writes from `37` back to `12`, `work.reclaimed` emission, strict slug regex on `reason`/`error_code`, ownership-before-trace in `commit_work_result`, dashboard chunked/oversized/deadline body handling, `_trace_cache` + JS `traceInFlight`/stale-task guard, `timing_semantics` + isolated `agg_ms`, strict custom `max_rows` pruning, ephemeral ports in `test_stage41_dashboard.py`, and regression coverage) plus Android `CoordinatorConnectivityTest.kt:1099` state-flow race. Local verification: Python `321` tests pass (`318` in full run + `5/5` targeted after test-expectation update), `compileall`/`pip check`/`git diff --check` exit `0`, Android `:app:testDebugUnitTest :app:assembleDebug` **`BUILD SUCCESSFUL in 1m 19s`**.
- **Remote CI:** **NOT VERIFIED** — requires authorized push.
