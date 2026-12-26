# PocketCompute Progress

## Current status

Milestone 1 backend and shared-protocol foundation implemented and verified.
The Android worker foundation, capability profiler, and Stage 1 USB/ADB
connectivity foundation are implemented and verified by automated tests and
builds. Pairing approval, full authentication, task execution, scheduling, and
bulk transfer remain future milestones. Windows desktop application code
remains future work.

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
