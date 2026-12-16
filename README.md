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
│   └── coordinator/                     # Python (3.11) + FastAPI coordinator,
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
| Python | Installed | `3.15.2` (default `python`), `3.13`, `3.11` via `py`; `py -3.11` has `fastapi 0.141.1`, `uvicorn 0.52.4`, `pydantic 2.13.4`, `torch 2.13.0`, `opencv-python 5.0.0.93`, `scikit-learn 1.9.1`, `numpy 2.4.6`, `pillow 12.3.0`, `httpx 0.28.1`, `websockets 16.0`, `psutil 7.2.2` |
| `pytest` | Missing | Not installed in `py -3.11` |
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

## Connectivity & Benchmark Status

- **ADB / USB:** Not yet verified on hardware (`adb devices -l` showed 0 attached devices on 2026-12-16).
- **Wi-Fi LAN:** PC Wi-Fi interface verified at `192.168.1.4/24`; PC-to-Android reachability and throughput have not been measured yet.

## Collaboration Rules (Codex & Antigravity)

1. Always read [POCKETCOMPUTE_AI_PROJECT_MEMORY.md](POCKETCOMPUTE_AI_PROJECT_MEMORY.md), [PROJECT_MEMORY.md](PROJECT_MEMORY.md), [PROGRESS.md](PROGRESS.md), and [DECISIONS.md](DECISIONS.md) before making changes.
2. Check `git status` and `git log` before editing; work in isolated feature branches/commits when parallelizing tasks.
3. Never report planned, mocked, or unmeasured behavior as completed or verified.
