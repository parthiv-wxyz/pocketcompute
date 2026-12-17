# PocketCompute Progress

## Current status

Milestone 1 backend and shared-protocol foundation implemented and verified.
Physical Android device connectivity remains pending until the phone is attached
via USB/ADB. Windows desktop and Android application code, task scheduling,
workload execution, and bulk transfer remain future milestones.

## Repository state verified on 2026-12-16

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
  - Missing: `Java/JDK`, `Rust / Cargo / rustup` (for Tauri 2), and
    `PATH`/`JAVA_HOME`/`ANDROID_HOME` exports.
- Connectivity check:
  - PC Wi-Fi interface verified at `192.168.1.4/24`.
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
- Added 9 pytest cases covering health/handshake, protocol validation, pairing
  approval/rejection/expiry, authentication, persistence, heartbeats, and node
  ownership authorization.

## Not implemented

- Windows desktop application and PC coordinator/local worker.
- Android worker application.
- Physical Android ADB/Wi-Fi verification and real transfer throughput baseline.
- Compatibility engine, scheduling, transfer, task execution, result
  aggregation, benchmarking, Windows UI, and Android worker UI.
- WebSocket task messaging beyond the connection-ready/heartbeat-ack foundation.

## Milestone 1 verification

- `.\.venv\Scripts\python.exe -m pytest -q` — 9 passed.
- `.\.venv\Scripts\python.exe -m compileall -q shared services tests` — passed.
- `.\.venv\Scripts\python.exe -m pip check` — passed with no broken
  requirements.
- Live Uvicorn smoke check on `127.0.0.1:8765` — `/health` and handshake
  returned successfully under Python 3.15.2.
- HTTP tests used `httpx.AsyncClient` with `ASGITransport`; Starlette's
  `TestClient` compatibility warning with the installed httpx stack was avoided
  by design and was not suppressed.

## Next milestone

1. Connect the physical Android phone via USB (with USB Debugging enabled),
   verify `adb devices -l`, test Wi-Fi reachability, and measure baseline USB/LAN
   transfer throughput.
2. Build the first vertical slice around canonical protocol schemas, pairing in
   the Android worker shell, and a registered deterministic task handler only
   after the Windows/Android toolchains are available.
