# PocketCompute

PocketCompute is a local-first, zero-licensing-cost heterogeneous computing platform that distributes compatible, independent machine-learning and data-processing workloads across a **Windows PC** (coordinator, scheduler, local worker, desktop UI) and a **connected Android phone** (secondary worker, capability reporter, mobile UI).

> **Status:** Milestone 1, Milestone 2 Stages 1–3, **Foundation Hardening**, and **Stage 4 — Workload Execution Framework** (versioned workload protocol, allow-listed handler registry, deterministic Q28 fixed-point Mandelbrot, SQLite v3 task/attempt lifecycle, subprocess-isolated Windows worker, foreground Android CPU worker, and verified 16-tile Windows + Infinix X6815B E2E demo) are implemented. LAN TLS is design-only ([docs/LAN_TLS_PROPOSAL.md](docs/LAN_TLS_PROPOSAL.md)); cost-based scheduling, ML handlers, bulk transfer, Foreground Service, and Tauri desktop UI remain future work. See [PROGRESS.md](PROGRESS.md), [docs/STAGE_4_WORKLOAD_EXECUTION.md](docs/STAGE_4_WORKLOAD_EXECUTION.md), and [DECISIONS.md](DECISIONS.md) (ADR-011–ADR-013).

## First-Release Scope

- **Windows PC:** Desktop management UI, job orchestration, rule-based scheduler, local compute worker, profiling, transfer service, result validation/aggregation, and benchmarking.
- **Android Phone:** Native worker UI, pairing/connection, capability & telemetry reporting, registered task execution, worker controls, and task history.
- **Future platforms (architecturally supported, not implemented in v1):** Linux, macOS, iOS/iPadOS, servers, VMs/containers, and edge devices.

## Monorepo Structure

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
│   └── protocol/                        # Versioned Pydantic v2 protocol models
│                                        # (connectivity, events, pairing, identity)
│
├── services/
│   └── coordinator/                     # Python 3.15.2 + FastAPI coordinator
│                                        # (worker listener :8000, admin listener :8001,
│                                        # SQLite v2 store, ECDSA P-256 identity, SAS)
│
├── apps/
│   ├── windows-desktop/                 # Planned placeholder (not yet populated)
│   └── android-worker/                  # Kotlin + Jetpack Compose Android worker app
│
├── scripts/                             # Startup, ADB PATH setup, and E2E scripts
│
├── tests/                               # Coordinator, security, DB, script, & WS tests
│                                        # (tests/contract/ and tests/integration/ reserved)
│
└── docs/                                # Architecture, specs, validation, & dev guides
```

Milestone 1 implements the platform-neutral protocol models and the Windows
coordinator foundation: health/handshake, explicit pairing and worker claim,
session authentication/lifecycle, node profiles, heartbeats, SQLite
persistence, and typed WebSocket connection infrastructure. The Windows
desktop UI, local compute worker, scheduler, and transfer service remain
planned. The Android worker foundation shell exists; the Windows desktop
directory remains a future application placeholder.

Milestone 2 now includes a native Android worker shell, a read-only
capability profiler, the Stage 1 USB/ADB connectivity foundation, Stage 2
pairing & authentication, and the Stage 3 hardened authenticated WebSocket
control channel (`WS /api/v1/ws/worker/{node_id}`) across
`services/coordinator/` and `apps/android-worker`. The profiler measures
Android/API version, CPU information, memory, storage, battery, thermal status,
and graphics renderer metadata. ADB reverse forwarding reaches the coordinator's
loopback endpoint over plain HTTP/WS (no TLS; ADB is not application trust).
Explicit pairing approval via the loopback-only `/admin` console establishes
application trust; LAN TLS is proposal-only ([docs/LAN_TLS_PROPOSAL.md](docs/LAN_TLS_PROPOSAL.md)).
Task execution, scheduling, transfer, Tauri desktop UI, and GPU compute remain
out of scope.

## Coordinator Backend (Milestone 1 & Stage 2)

Run the coordinator with the Python 3.15.2 environment:

```powershell
.\.venv\Scripts\python.exe -m services.coordinator
```

Or use the Windows PowerShell 5.1+ launcher (generates a one-time 32-byte CSPRNG
admin token shown once, checks port occupancy without killing processes, reuses
coordinator ADB discovery, sets up `adb reverse` safely, launches
`python -m services.coordinator`, waits for `/health` HTTP 200, and clears
`POCKETCOMPUTE_ADMIN_TOKEN` from the parent shell on exit):

```powershell
.\scripts\start_coordinator.ps1
```

Available endpoints (strictly separated onto two loopback-only listeners):

**Worker listener (`127.0.0.1:8000`, exposed via `adb reverse`):**
- `GET /health`
- `GET /api/v1/handshake` (worker routes only + ECDSA P-256 SPKI & fingerprint)
- `POST /api/v1/auth/challenge` (signed nonce challenge-response, rate-limited)
- `POST /api/v1/pair/request` (rate-limited; returns `verification_code` SAS + coordinator identity)
- `POST /api/v1/pair/status` (rate-limited; requires `claim_token`; returns `verification_code`)
- `POST /api/v1/pair/claim` (rate-limited; atomic single-use claim returning session bearer token)
- `GET /api/v1/sessions/me` (bearer session auth; confirms renewed sessions)
- `POST /api/v1/sessions/renew` (bearer session auth; atomic rotation + `X-Idempotency-Key` bounded grace retry)
- `PUT /api/v1/nodes/{node_id}/profile` (bearer session auth)
- `POST /api/v1/nodes/{node_id}/heartbeat` (bearer session auth)
- `POST /api/v1/connectivity/announce` (loopback-only USB development validation)
- `WS /api/v1/ws/worker/{node_id}` (hardened authenticated control channel: `Authorization: Bearer` header only, case-insensitive scheme, query-param token rejection, `Origin` rejection, `connection.ready`/`heartbeat`/`heartbeat.ack`, rate limiting, duplicate `message_id` rejection, 64 KiB frame cap, `ws_per_message_deflate=False`, mid-connection session re-auth)

**Admin listener (`127.0.0.1:8001`, never exposed via `adb reverse`):**
- `GET /health`
- `GET /admin` (loopback-only self-contained pairing & device management console; strict CSP nonce, `X-Frame-Options: DENY`, `textContent` rendering, in-memory admin token, SAS confirmation input)
- `GET /api/v1/admin/snapshot`, `GET /api/v1/events/recent`, `GET /api/v1/events/stream` (loopback-only + `X-Coordinator-Token`)
- `GET /api/v1/pair/requests` (loopback-only + `X-Coordinator-Token`; includes `verification_code`, never exposes `claim_token` or `token_hash`)
- `POST /api/v1/pair/confirm` (loopback-only + `X-Coordinator-Token`; requires matching `verification_code` on `approve=True`)
- `GET /api/v1/nodes` (loopback-only + `X-Coordinator-Token`; includes live `connected` and `session_active`)
- `POST /api/v1/nodes/{node_id}/sessions/revoke` (loopback-only + `X-Coordinator-Token`)
- `DELETE /api/v1/nodes/{node_id}` (loopback-only + `X-Coordinator-Token`)

Pair confirmation, pending-request listing, and node management require
`X-Coordinator-Token`; paired-node session status/renewal, profile, and
heartbeat operations require the node bearer session token. The worker obtains
that token through `/pair/claim` using its one-time claim credential (deleted
on the Android worker immediately after claim); the admin approval response
never contains worker credentials. On Android, credentials are stored via
Android Keystore (`AES/GCM/NoPadding`) with a stable random `node_id` (no MAC,
IMEI, or `ANDROID_ID` trust identity) and tracked through `WorkerAuthState`
(`UNPAIRED`, `PAIRING_PENDING`, `PAIRING_REJECTED`, `PAIRED`, `AUTHENTICATING`,
`AUTHENTICATED`, `SESSION_EXPIRED`, `ACCESS_REVOKED`). USB loopback HTTP has
**no TLS**, and ADB authorization/forwarding is **not** application trust. Set
`POCKETCOMPUTE_ADMIN_TOKEN` or `POCKETCOMPUTE_ADMIN_TOKEN_FILE` for a stable
local management token. No scheduler, task execution, arbitrary remote code
execution, or bulk data transfer is included yet.

Run backend tests with:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

### Stage 4.1 Real Dataset Execution Console (Temporary Dashboard)

Launch the temporary loopback-only development console (zero mock/DEMO data,
zero extra dependencies, no admin token exposed to browser JavaScript):

```powershell
.\.venv\Scripts\python.exe -m tools.dashboard.server `
  --worker-port 8000 `
  --admin-port 8001 `
  --admin-token-file <path-to-token-file>
```

Open `http://127.0.0.1:8090/` and stop with `Ctrl+C`. Supports loading real
UTF-8 `.txt`/`.csv`/`.log`/`.md` datasets (<= 40 KiB, including bundled
Project Gutenberg #1661 and UCI Iris samples), deterministic line-boundary
partitioning, registered `pocketcompute.text.wordcount@1.0.0` execution on
Windows-only, Android-only, or Windows + Android, result hash verification,
and JSON download. See
[docs/STAGE_4_1_VERIFICATION.md](docs/STAGE_4_1_VERIFICATION.md) and
[tools/dashboard/datasets/SOURCES.md](tools/dashboard/datasets/SOURCES.md).

## Development Environment (Verified 2026-12-16)

Measured on the Windows development machine (`Microsoft Windows 11 Home Single Language`, build `10.0.26300`, 64-bit, `12th Gen Intel(R) Core(TM) i3-1215U`, ~7.68 GiB RAM):

| Component | Status | Verified Details |
|---|---|---|
| Git | Installed | `2.51.0.windows.1` |
| Python | Official runtime (verified) | `3.15.2` in `.venv` (`py -3.15 -m venv .venv`); verified package versions are documented in [docs/development.md](docs/development.md). On the audited machine, `py -3.15` is not registered with the Windows launcher, so the existing environment uses the direct Python 3.15.2 executable. |
| `pytest` | Installed (`.venv`) | `9.2.0` in Python 3.15.2 `.venv` (`pip check` clean; updated Stage 2 test suite — see [PROGRESS.md](PROGRESS.md) for current verification status) |
| Node.js / npm | Installed | Node `v24.14.1`, npm `11.12.1` |
| Rust / Cargo / `rustup` | Missing | Not installed (needed for Tauri 2 desktop shell) |
| MSVC Build Tools | Installed | VS 2019 BuildTools VC `14.29.30133` |
| Java / JDK | Installed | Eclipse Temurin JDK 17.0.21.1; configure `JAVA_HOME` to the local JDK installation |
| Android SDK | Installed | Configure `ANDROID_HOME` and `ANDROID_SDK_ROOT` to the local SDK; required platforms are Android 31/34/35 and build tools 30.0.3/34.0.0/35.0.0 |
| ADB | Installed and device verified | `1.0.41` (`35.0.2-12147458`); a connected Android 12/API 31 arm64-v8a device was verified |
| Gradle | Wrapper verified | Gradle Wrapper `8.10`; built the Android debug APK successfully under JDK 17 |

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

The coordinator foundation does not require OpenCV. If a future backend module
does require it, use `opencv-python-headless` in its dependency manifest rather
than the GUI-enabled package.

The coordinator binds strictly to loopback (`127.0.0.1:8000` worker,
`127.0.0.1:8001` admin) and refuses non-loopback host bindings (`0.0.0.0`,
`::`, LAN IPs) or startup without an explicit admin token. Configure
`POCKETCOMPUTE_ADMIN_TOKEN` or `POCKETCOMPUTE_ADMIN_TOKEN_FILE` (and optionally
`POCKETCOMPUTE_ADMIN_HOST`, `POCKETCOMPUTE_ADMIN_PORT`, and
`POCKETCOMPUTE_IDENTITY_KEY_PATH`). LAN TLS and certificate verification remain
future security work ([docs/LAN_TLS_PROPOSAL.md](docs/LAN_TLS_PROPOSAL.md)).

For Android builds, configure `ANDROID_HOME` and `ANDROID_SDK_ROOT` to the
installed SDK directory. If persistent environment variables are not desired,
create an uncommitted `local.properties` at the repository root containing
`sdk.dir=<absolute SDK path>`. `local.properties` is gitignored and must not be
committed because it contains machine-specific configuration.

### USB / ADB development connectivity

Install Android platform-tools, enable USB debugging on the device, connect it
over USB, and authorize the computer on the device. Verify the state with:

```powershell
adb devices -l
```

The only usable state is `device`; `unauthorized` requires accepting the device
prompt and `offline` requires reconnecting or restarting ADB. ADB is discovered
automatically in this order and verified with a bounded `adb version` check
(`shell=False`, fixed arguments):

1. Explicit `POCKETCOMPUTE_ADB_PATH` (if set and invalid, startup fails with a clear configuration error).
2. `ANDROID_HOME/platform-tools/adb.exe`
3. `ANDROID_SDK_ROOT/platform-tools/adb.exe`
4. `%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe`
5. `adb` on `PATH`

If no SDK/ADB installation is found and no explicit override is set, the
coordinator logs a warning and continues serving the HTTP API with USB
auto-monitoring disabled. Coordinator ADB discovery works independently of
`PATH`. For direct CLI access in PowerShell/CMD/IDE terminals on Windows, run:

```powershell
. .\scripts\setup_adb_path.ps1
```

This idempotent script (no admin required) discovers the Android SDK
(`-SdkPath` -> `ANDROID_HOME` -> `ANDROID_SDK_ROOT` ->
`%LOCALAPPDATA%\Android\Sdk`), appends `platform-tools` to your **User**
`PATH` only if absent, and updates the current session when dot-sourced.
Restart already-open terminals or IDEs to inherit the updated User `PATH`.
Expected production loopback ports are coordinator `127.0.0.1:8000`,
`adb reverse tcp:8000 tcp:8000`, and WebSocket
`ws://127.0.0.1:8000/api/v1/ws/worker/{node_id}`. Set `POCKETCOMPUTE_USB_PORT`
to the coordinator port when it is not `8000`. The coordinator must remain
bound to `127.0.0.1` for this unauthenticated local development announcement.
The Windows ADB adapter runs the equivalent of:

```text
adb -s <serial> reverse tcp:<port> tcp:<port>
```

When the coordinator runs from environment configuration
(`python -m services.coordinator`), its lifecycle-aware `UsbDeviceMonitor`
automatically monitors ADB devices via bounded polling (`shell=False`, fixed
argument lists), tracks `device`/`unauthorized`/`offline`/`unknown` states,
preserves explicit device selection (`POCKETCOMPUTE_ADB_SERIAL`), replaces
missing or stale reverse mappings without touching unrelated mappings, verifies
the mapping exists before marking the transport forwarded, retries transient
failures and ADB server restarts with bounded exponential backoff, and stops
cleanly on coordinator shutdown. Set `POCKETCOMPUTE_USB_AUTO_MONITOR=false` to
disable automatic monitoring.

When USB is reconnected, Windows recreates the reverse rule automatically and
the Android worker reconnects automatically as long as in-app monitoring is
enabled; if the user manually pressed Disconnect in the Android app, that choice
is preserved.

The Android worker checks `/health`, `/api/v1/handshake`, and announces its
app/device identity through the loopback-only connectivity endpoint. Monitoring
is foreground-scoped only (no permanent background service): while the activity
is in the foreground and monitoring is enabled, it automatically polls health,
reconnects with bounded exponential backoff owned by the monitor (with no
internal client retry loop), and performs an immediate check on foreground
resume. Manual Connect/Disconnect/Retry controls in the UI let the user pause
monitoring (cancelling active HTTP work and suppressing automatic reconnection
even across background/foreground transitions, without removing ADB reverse
forwarding) or resume monitoring with an immediate connection attempt.
Backgrounding stops polling and disconnects the development transport,
offloading blocking socket cleanup to a single shared bounded daemon dispatcher
(`AbortPolicy`). Connection attempts are lifecycle-generation gated so stale
responses cannot publish `CONNECTING` or `CONNECTED` or overwrite newer
connection state. ADB forwarding is not pairing or authentication and is not a
production transport.

## Connectivity & Benchmark Status

- **ADB / USB:** Stage 1–3 physical-device E2E validation passed on Infinix X6815B (`0788731237162842`, Android 12, ARM64) via `scripts/validate_stage3_device.py` (auto ADB discovery/reverse, pairing, claim, live WS heartbeat ack, Keystore restart persistence, session renewal, coordinator restart recovery, mid-connection revocation, unpair, clean logcat). Physical USB unplug/replug and device-side RSA revocation remain pending human checks. See [docs/STAGE_3_VALIDATION.md](docs/STAGE_3_VALIDATION.md).
- **Wi-Fi LAN:** PC-to-Android reachability and throughput have not been measured.

## Collaboration Rules (Codex & Antigravity)

1. Always read [POCKETCOMPUTE_AI_PROJECT_MEMORY.md](POCKETCOMPUTE_AI_PROJECT_MEMORY.md), [PROJECT_MEMORY.md](PROJECT_MEMORY.md), [PROGRESS.md](PROGRESS.md), and [DECISIONS.md](DECISIONS.md) before making changes.
2. Check `git status` and `git log` before editing; work in isolated feature branches/commits when parallelizing tasks.
3. Never report planned, mocked, or unmeasured behavior as completed or verified.
4. Implementation ownership follows the project owner's explicit assignment: historically Codex (ADR-006, commits `e63033c`–`c4521f5`), superseded for the Foundation Hardening Milestone by Antigravity (ADR-011).
5. Avoid concurrent edits to the same files, preserve single-owner integration and final verification, and document every lasting architectural or workflow decision.
