# PocketCompute

PocketCompute is a local-first, zero-licensing-cost heterogeneous computing platform that distributes compatible, independent machine-learning and data-processing workloads across a **Windows PC** (coordinator, scheduler, local worker, desktop UI) and a **connected Android phone** (secondary worker, capability reporter, mobile UI).

> **Status:** Milestone 0 (Git initialization, environment audit, and architecture preparation). No application source code has been scaffolded yet. See [PROGRESS.md](PROGRESS.md) for current verified status and [POCKETCOMPUTE_AI_PROJECT_MEMORY.md](POCKETCOMPUTE_AI_PROJECT_MEMORY.md) for the authoritative specification.

## First-Release Scope

- **Windows PC:** Desktop management UI, job orchestration, rule-based scheduler, local compute worker, profiling, transfer service, result validation/aggregation, and benchmarking.
- **Android Phone:** Native worker UI, pairing/connection, capability & telemetry reporting, registered task execution, worker controls, and task history.
- **Future platforms (architecturally supported, not implemented in v1):** Linux, macOS, iOS/iPadOS, servers, VMs/containers, and edge devices.

## Planned Monorepo Structure

```text
pocketcompute/
├── POCKETCOMPUTE_AI_PROJECT_MEMORY.md   # Authoritative product & architecture spec
├── PROJECT_MEMORY.md                    # Concise AI assistant context
├── PROGRESS.md                          # Verified implementation status & milestones
├── DECISIONS.md                         # Architectural Decision Records (ADRs)
├── README.md                            # Project overview & dev setup
├── .gitignore
│
├── shared/
│   └── protocol/                        # Versioned JSON Schemas, OpenAPI specs,
│                                        # task manifest definitions, and fixtures
│
├── services/
│   └── coordinator/                     # Python 3.15.2 + FastAPI coordinator,
│                                        # compatibility engine, rule-based scheduler,
│                                        # SQLite store, transfer server, local worker
│
├── apps/
│   ├── windows-desktop/                 # React + TypeScript + Tauri 2 desktop UI
│   └── android-worker/                  # Kotlin + Jetpack Compose Android worker app
│
├── tests/
│   ├── contract/                        # Cross-language protocol schema tests
│   └── integration/                     # End-to-end & benchmark verification
│
└── docs/
    └── compatibility-matrix.md          # Tested devices, runtimes, and task handlers
```

## Development Environment (Verified 2026-12-16)

Measured on the Windows development machine (`Microsoft Windows 11 Home Single Language`, build `10.0.26300`, 64-bit, `12th Gen Intel(R) Core(TM) i3-1215U`, ~7.68 GiB RAM):

| Component | Status | Verified Details |
|---|---|---|
| Git | Installed | `2.51.0.windows.1` |
| Python | Official runtime (verified) | `3.15.2` in `.venv` (`py -3.15 -m venv .venv`); verified package versions are documented in [docs/development.md](docs/development.md). Note: `py -3.15` works in standard PowerShell; some sandboxed environments may need the direct Python 3.15.2 executable. |
| `pytest` | Installed (`.venv`) | `9.2.0` in Python 3.15.2 `.venv` (`pip check` clean; 0 backend tests exist yet) |
| Node.js / npm | Installed | Node `v24.14.1`, npm `11.12.1` |
| Rust / Cargo / `rustup` | Missing | Not installed (needed for Tauri 2 desktop shell) |
| MSVC Build Tools | Installed | VS 2019 BuildTools VC `14.29.30133` |
| Java / JDK | Missing | No `java`/`javac` on `PATH` or `JAVA_HOME` (needed for Android Gradle builds) |
| Android SDK | Installed | `C:\Users\ppart\AppData\Local\Android\Sdk` (`platforms`: `android-31`, `android-34`, `android-35`; `build-tools`: `30.0.3`, `34.0.0`, `35.0.0`; `cmdline-tools/latest`; accepted licenses) |
| ADB | Installed | `1.0.41` (`35.0.2-12147458`) at `%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe` (not on `PATH`) |
| Gradle | Wrapper-ready | Not on `PATH`; wrapper caches (`7.4`, `8.0`, `8.7`, `8.10`) present in `~/.gradle/wrapper/dists` |

### Resource-Aware Workflow Note (8 GB RAM)

- Avoid running Android Studio + Android Virtual Device emulators simultaneously with Tauri/Rust and Python ML workloads on the 8 GB laptop.
- Prioritize CLI builds (`gradlew.bat` / `adb`) and testing directly on the physical Android device.

### Python Runtime Policy

Python 3.15.2 is the official and permanent project runtime unless the project
owner explicitly changes this decision. Create the environment with:

```powershell
py -3.15 -m venv .venv
```

Install only dependency versions verified to support Python 3.15.2. Required
backend/runtime checks include FastAPI, Uvicorn, Pydantic, NumPy, OpenCV,
Pillow, PyTorch, scikit-learn, psutil, pytest, httpx, and websockets as the
implementation requires. Do not silently fall back to Python 3.11.

## Connectivity & Benchmark Status

- **ADB / USB:** Not yet verified on hardware (`adb devices -l` showed 0 attached devices on 2026-12-16).
- **Wi-Fi LAN:** PC Wi-Fi interface verified at `192.168.1.4/24`; PC-to-Android reachability and throughput have not been measured yet.

## Collaboration Rules (Codex & Antigravity)

1. Always read [POCKETCOMPUTE_AI_PROJECT_MEMORY.md](POCKETCOMPUTE_AI_PROJECT_MEMORY.md), [PROJECT_MEMORY.md](PROJECT_MEMORY.md), [PROGRESS.md](PROGRESS.md), and [DECISIONS.md](DECISIONS.md) before making changes.
2. Check `git status` and `git log` before editing; work in isolated feature branches/commits when parallelizing tasks.
3. Never report planned, mocked, or unmeasured behavior as completed or verified.
