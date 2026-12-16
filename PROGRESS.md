# PocketCompute Progress

## Current status

Milestone 0 (Git initialization, environment audit, and architecture preparation)
completed; physical Android device connectivity remains pending until the phone
is attached via USB/ADB. No application source code has been scaffolded yet.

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

## Not implemented

- Windows desktop application and PC coordinator/local worker.
- Android worker application.
- Physical Android ADB/Wi-Fi verification and real transfer throughput baseline.
- Pairing, protocol schemas, profiling, compatibility, scheduling, transfer,
  task execution, result aggregation, benchmarking, and tests.
- Backend source and project test suite do not exist yet (`pytest 9.2.0` ran
  under `.venv` and collected `0 items`, exit code `5`).

## Next milestone

1. Connect the physical Android phone via USB (with USB Debugging enabled),
   verify `adb devices -l`, test Wi-Fi reachability, and measure baseline USB/LAN
   transfer throughput.
2. With user approval, install missing toolchain prerequisites (`JDK 17` for
   Android Gradle builds and `rustup`/Rust for Tauri 2), then begin **Milestone 1**
   (shared `/api/v1` protocol schemas +
   minimal coordinator, Windows shell, and Android worker pairing slice).
