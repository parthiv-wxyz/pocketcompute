# Development Runtime

## Official Python runtime

PocketCompute uses Python 3.15.2 for the FastAPI coordinator and all
Python-based worker components. This supersedes the former Python 3.11 ADR.
The Windows Tauri/React and Android Kotlin/Compose decisions are unchanged.

Create the project environment with:

```powershell
py -3.15 -m venv .venv
```

On the audited machine, `py.exe` currently reports `No installed Python found!`
for `py -3.15` even though the direct Python executable and the existing
`.venv` both run Python 3.15.2. This is a Windows launcher registration issue,
not permission to change the project runtime. If needed, repair the environment
with the directly installed Python 3.15.2 executable and document the launcher
issue.

Activate and install verified dependencies:

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install fastapi uvicorn pydantic numpy opencv-python-headless pillow torch scikit-learn psutil pytest httpx websockets
```

Never silently substitute Python 3.11. If a package lacks a Python 3.15.2
compatible wheel, record the exact package/version failure and investigate an
alternative before changing the runtime or dependency set.

The Milestone 1 coordinator manifest is
`services/coordinator/requirements.txt` (updated in Foundation Hardening to
include approved `cryptography==51.0.1` for ECDSA P-256 coordinator identity
verification, installed via prebuilt `cp315` wheel). OpenCV is not used by this
coordinator yet; when a future backend component requires it, add
`opencv-python-headless`, not the GUI-enabled `opencv-python` package. The
explicit `websockets` dependency provides Uvicorn's WebSocket backend for local
worker connections and smoke tests.

## Coordinator startup configuration

`python -m services.coordinator` requires `POCKETCOMPUTE_ADMIN_TOKEN` or
`POCKETCOMPUTE_ADMIN_TOKEN_FILE`; it does not create an inaccessible ephemeral
admin credential. Binding is **strictly loopback-only**: worker traffic binds
to `127.0.0.1:8000` (`POCKETCOMPUTE_HOST`, `POCKETCOMPUTE_PORT`) and admin
UI/API binds to `127.0.0.1:8001` (`POCKETCOMPUTE_ADMIN_HOST`,
`POCKETCOMPUTE_ADMIN_PORT`, must differ from worker port and is never exposed
via `adb reverse`). Non-loopback bindings (`0.0.0.0`, `::`, LAN IPs) are
rejected until LAN TLS (`docs/LAN_TLS_PROPOSAL.md`) is implemented.

Additional Foundation Hardening environment variables:
- `POCKETCOMPUTE_IDENTITY_KEY_PATH`: optional path for the persistent ECDSA
  P-256 coordinator identity PEM (default `coordinator_identity_p256.pem` next
  to the SQLite DB).
- `POCKETCOMPUTE_SESSION_RENEWAL_GRACE_SECONDS` (default `60.0`),
  `POCKETCOMPUTE_SESSION_RENEWAL_MAX_RETRIES` (default `3`),
  `POCKETCOMPUTE_RETENTION_DAYS` (default `30`).

For local Windows development, `scripts/start_coordinator.ps1` (PowerShell 5.1+)
wraps startup safely:

```powershell
.\scripts\start_coordinator.ps1
```

Key options: `-HostAddress "127.0.0.1"` (fails closed on non-loopback),
`-Port 8000` (worker), `-AdminPort 8001` (admin, never reverse-forwarded),
`-Serial ""` (selects an Android device when multiple authorized devices are
attached), `-SkipReverse`, `-SkipAppLaunch`, `-DryRun` (skips `adb
start-server`, `adb reverse`, and app launch), `-NoStart`, and
`-HealthTimeoutSeconds 20`. It prefers `.venv\Scripts\python.exe` (warns if not
Python `3.15.x`), verifies required imports (`fastapi`, `uvicorn`, `pydantic`,
`services.coordinator`), checks port occupancy for both worker and admin ports
without killing any process, reuses
`services.coordinator.adb.discover_adb_config()` (fails loudly on an invalid
`POCKETCOMPUTE_ADB_PATH`), preserves valid existing `adb reverse` mappings
without touching Android preferences/Keystore, generates a 32-byte CSPRNG
base64url `POCKETCOMPUTE_ADMIN_TOKEN` displayed once and cleared from the
parent session on exit, passes configuration via environment variables (no CLI
flags), waits for `GET /health` HTTP 200 on the worker port, and optionally
launches the installed Android worker app.

## Android worker foundation

The Android worker uses the Gradle Wrapper with JDK 17.0.21.1, Android Gradle
Plugin 8.7.3, Kotlin 2.0.21, Jetpack Compose BOM 2024.09.03, compile/target
SDK 35, and minimum SDK 31. Invoke the wrapper with
`.\gradlew.bat :app:assembleDebug` from the repository root.

Configure the Android SDK with both `ANDROID_HOME` and `ANDROID_SDK_ROOT`
pointing to the local SDK installation. As an alternative, create an
uncommitted `local.properties` file at the repository root:

```properties
sdk.dir=<absolute Android SDK path>
```

`local.properties` is gitignored because SDK paths are machine-specific. The
documented wrapper build works when either the environment variables are set or
the local file supplies `sdk.dir`.

The initial Android architecture is CPU-only. OpenGL ES renderer metadata is not
GPU compute support. No GPU compute dependency or backend is included. Stage 2–3
add Keystore-backed pairing, session authentication, and the loopback RFC 6455
WebSocket control channel; task execution, scheduling, transfer, and LAN TLS
([LAN_TLS_PROPOSAL.md](LAN_TLS_PROPOSAL.md), proposal only) remain future work.

## USB / ADB connectivity foundation

Install Android SDK Platform-Tools (the coordinator never downloads or installs
ADB automatically). When starting `python -m services.coordinator`, ADB is
discovered automatically and verified with a bounded `adb version` check
(`shell=False`, fixed arguments) using this precedence:

1. `POCKETCOMPUTE_ADB_PATH` (explicit override; if set and invalid, startup fails with a configuration error rather than silently falling back).
2. `ANDROID_HOME\platform-tools\adb.exe`
3. `ANDROID_SDK_ROOT\platform-tools\adb.exe`
4. `%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe`
5. `adb` on `PATH`

If discovery finds no working executable and no explicit path was set, the
coordinator logs the checked locations and starts its HTTP API with USB
auto-monitoring disabled. Troubleshooting: confirm `platform-tools\adb.exe`
exists, verify permissions, run `adb version` manually, or set
`POCKETCOMPUTE_ADB_PATH` explicitly. Enable USB debugging on the Android
device, connect it over USB, accept the RSA authorization prompt, and verify:

```powershell
adb devices -l
```

Only the `device` state is usable. `unauthorized`, `offline`, no-device, and
multiple-authorized-device states are rejected or reported explicitly. Set
`POCKETCOMPUTE_USB_PORT` to match `POCKETCOMPUTE_PORT` when the coordinator is
not using port `8000`; ADB command timeout and retry settings are configurable
with `POCKETCOMPUTE_ADB_TIMEOUT_SECONDS`, `POCKETCOMPUTE_ADB_MAX_RETRIES`, and
`POCKETCOMPUTE_ADB_RETRY_DELAY_SECONDS`. Set `POCKETCOMPUTE_ADB_SERIAL` to
select a specific Android device when multiple authorized devices are attached,
and set `POCKETCOMPUTE_USB_AUTO_MONITOR=false` to disable automatic
Windows-side reverse-forward monitoring.

The coordinator stays on its safe loopback default (`127.0.0.1`). The Windows
adapter establishes and automatically recovers the development reverse rule
through `UsbDeviceMonitor` (bounded polling using `AdbClient`, chosen over
`adb track-devices` for deterministic Windows shutdown and stale-mapping
detection):

```text
adb -s <serial> reverse tcp:<port> tcp:<port>
```

On USB reconnect or ADB server restart, `UsbDeviceMonitor` verifies device
authorization, inspects `adb reverse --list`, preserves an existing valid rule
(and never removes unrelated rules), recreates missing or stale mappings,
verifies the recreated mapping exists before reporting `FORWARDED`, and retries
transient failures with bounded exponential backoff. Unauthorized, offline,
unknown, and ambiguous multi-device states never receive automatic forwarding.
Shutdown interrupts polling immediately and cleans up the monitor thread and
reverse mapping cleanly.

The Android app then checks `/health` and `/api/v1/handshake`, and posts its
basic app/device identity to the loopback-only connectivity announcement. The
endpoint is intentionally unauthenticated only for this local development
validation. ADB authorization is not worker pairing or application trust; do
not expose the coordinator on a LAN for this endpoint. Production LAN transport requires TLS and certificate-fingerprint enrollment
before it is enabled.

## Stage 2 local admin UI and pairing walkthrough

With the coordinator running on loopback (`127.0.0.1:8000`) and
`POCKETCOMPUTE_ADMIN_TOKEN` (or `POCKETCOMPUTE_ADMIN_TOKEN_FILE`) configured:

1. Open `http://127.0.0.1:8001/admin` in a local browser (separate loopback-only
   admin listener, never exposed through `adb reverse`; non-loopback clients
   receive HTTP `403 admin_ui_requires_loopback`).
2. Enter your coordinator admin token into the password field (held in page JS
   memory only — never stored in `localStorage`, `sessionStorage`, URLs, or
   cookies).
3. On the Android worker (connected via ADB reverse forwarding to worker port
   `8000`), tap **Request Pairing**. The device submits its identity and
   optional CPU-only capability profile to `POST /api/v1/pair/request`,
   verifies the 6-digit SAS `verification_code` (`NNN-NNN`) locally, displays
   it alongside the short coordinator fingerprint snippet, and enters
   `PAIRING_PENDING`.
4. Refresh the `/admin` console to inspect the pending request (no
   `claim_token` or `token_hash` is ever exposed), verify the displayed
   `verification_code` matches the Android screen, type it into the
   confirmation input, and click **Approve** or **Reject**
   (`POST /api/v1/pair/confirm` requires a matching `verification_code` on
   `approve=True`).
5. On Android, tap **Check Status** (or wait for reconnect sync). On approval,
   the worker calls `POST /api/v1/pair/claim`, deletes its one-time
   `claim_token`, persists the session token in Android Keystore, uploads its
   profile, and transitions to `AUTHENTICATED`.
6. Use **Renew Session** on Android (`POST /api/v1/sessions/renew`) to rotate
   the token atomically, or **Revoke Access** / **Unpair** in `/admin` to
   invalidate the worker immediately.

> **Security note:** USB loopback HTTP has **no TLS**. ADB authorization and
> reverse forwarding do not establish application trust.

Optional pairing rate-limit environment variables (all must be positive; the
window must be finite):

- `POCKETCOMPUTE_PAIR_REQUEST_LIMIT` (default `20`): max `POST /api/v1/pair/request`
  calls per client IP and per `node_id` within the window.
- `POCKETCOMPUTE_PAIR_POLL_LIMIT` (default `60`): max `POST /api/v1/pair/status`
  and `POST /api/v1/pair/claim` calls per client IP and per `node_id` within
  the window.
- `POCKETCOMPUTE_PAIR_RATE_WINDOW_SECONDS` (default `60.0`): sliding-window
  duration in seconds.

Optional Stage 3 WebSocket defaults (configured on `CoordinatorConfig`):

- `websocket_heartbeat_interval_seconds`: `20`
- `websocket_max_message_bytes`: `65536` (64 KiB)
- `websocket_message_rate_limit`: `30`
- `websocket_rate_window_seconds`: `60.0`

### Windows ADB `PATH` setup (`scripts/setup_adb_path.ps1`)

The coordinator's built-in ADB discovery works independently of `PATH`. To make
`adb` available directly in PowerShell, CMD, and IDE terminals without admin
rights, run:

```powershell
. .\scripts\setup_adb_path.ps1
```

Supported switches: `-DryRun` (preview changes without writing User `PATH`),
`-SkipDeviceCheck` (skip `where.exe`/`adb version`/`adb devices`), and
`-SdkPath <path>` (explicit SDK override). The script searches `-SdkPath`,
`ANDROID_HOME`, `ANDROID_SDK_ROOT`, then `%LOCALAPPDATA%\Android\Sdk`, checks
normalized entries case-insensitively so it never duplicates or overwrites
existing **User** or **Machine** `PATH` entries, updates the current session
when dot-sourced, and verifies:

```powershell
where.exe adb
adb version
adb devices
```

Troubleshooting: already-open PowerShell/CMD/IDE processes inherit `PATH` at
launch time, so restart them after adding `platform-tools` to User `PATH` (or
dot-source `. .\scripts\setup_adb_path.ps1` for the current shell).

### Expected production ports & stale E2E port `18000` fix

Expected production USB loopback endpoints:

- Coordinator HTTP: `http://127.0.0.1:8000`
- Reverse mapping: `adb reverse tcp:8000 tcp:8000`
- Worker WebSocket: `ws://127.0.0.1:8000/api/v1/ws/worker/{node_id}`

**Root cause fixed:** An earlier version of `scripts/validate_stage3_device.py`
temporarily wrote `coordinator_port=18000` into the app's persistent
`shared_prefs/pocketcompute_connectivity.xml` via `run-as`. The script now
leaves app preferences untouched and maps `adb reverse tcp:8000 tcp:<port>` to
the isolated coordinator port instead. On Android,
`CoordinatorEndpointPreferences.load()` also performs a safe one-time
migration from stale loopback port `18000` back to `8000` (updating only
`pocketcompute_connectivity`, leaving `AndroidKeyStore`, `nodeId`, pairing,
and session state intact).

Physical-device Stage 1–3 validation can be reproduced with
`scripts/validate_stage3_device.py` (uses a temporary SQLite DB and in-memory
random admin token). See [STAGE_3_VALIDATION.md](STAGE_3_VALIDATION.md).

## Verification recorded 2026-12-16

The `.venv` interpreter reported Python 3.15.2. PyPI resolution found compatible
Windows wheels for every requested package, and the installed environment passed
`python -m pip check` with `No broken requirements found.`

Verified imports and versions:

| Package | Version |
|---|---:|
| fastapi | 0.168.1 |
| uvicorn | 0.58.0 |
| pydantic | 2.14.4 |
| numpy | 2.5.5 |
| opencv-python-headless (`cv2`) | 5.1.0 (`5.1.0.95`) |
| Pillow | 13.0.0 |
| PyTorch | 2.15.0+cpu |
| scikit-learn | 1.10.0 |
| scipy | 1.18.1 |
| psutil | 7.2.2 |
| pytest | 9.2.0 |
| httpx | 0.29.0 |
| websockets | 17.4 |
| aiosqlite | 0.22.1 |
| jsonschema | 4.26.0 |

An earlier concurrent pip run encountered a transient Windows `WinError 32` file
lock on a PyTorch vendored template file, which was resolved on the subsequent
binary-only `torch` install (exit code `0`). `python -m pip check` passed with
`No broken requirements found.`, and FastAPI/NumPy/PyTorch import and sanity
checks passed. Note: `starlette.testclient` logs a deprecation warning when
using `httpx` instead of `httpx2`.

Milestone 1 and Stage 1 were previously verified with 97 Python tests and 43
Android JVM tests. Stage 2 adds pairing, authentication, rate-limiting, admin
UI, and Android auth tests, verified as:

- Python 3.15.2 `pytest -v`: **113 passed, 1 warning** (pre-existing
  `StarletteDeprecationWarning` for `httpx`/`httpx2`).
- `compileall`, `pip check`, and `git diff --check`: passed.
- Android JVM `testDebugUnitTest`: **57 passed, 0 failed, 0 errors, 0 skipped**
  (`WorkerAuthTest`: 14, `CoordinatorConnectivityTest`: 39,
  `CapabilityProfileTest`: 3, `ProtocolCapabilityMapperTest`: 1).
- Android `:app:assembleDebug`: `BUILD SUCCESSFUL`.

Stage 3 adds authenticated WebSocket hardening, pure-JDK RFC 6455 Android
client/manager, and physical-device E2E validation (see
[STAGE_3_VALIDATION.md](STAGE_3_VALIDATION.md)):

- Python 3.15.2 full suite (`pytest -v`): **137 passed, 1 warning**
  (`22.56s`, exit 0; includes 24/24 `tests/test_stage3_websocket.py` + 34/34
  `tests/test_coordinator.py`; `compileall`, `pip check`, and `git diff --check`
  passed; independent audit verdict **PASS**).
- Android JVM `testDebugUnitTest`: **64 passed, 0 failed, 0 errors, 0 skipped**
  (`WorkerWebSocketTest`: 7, `WorkerAuthTest`: 14,
  `CoordinatorConnectivityTest`: 39, `CapabilityProfileTest`: 3,
  `ProtocolCapabilityMapperTest`: 1).
- Android `:app:assembleDebug`: `BUILD SUCCESSFUL`.

Foundation Hardening Milestone (2026-12-27):

- Added `cryptography==51.0.1` (`cffi-2.1.1`, `pycparser-3.12`, prebuilt `cp315`
  wheel on Python 3.15.2) to `services/coordinator/requirements.txt`; `pip check`
  clean (`No broken requirements found.`).
- Python 3.15.2 full suite (`pytest -v`): **255 passed, 1 warning**
  (`123.66s`, exit 0; pre-existing `StarletteDeprecationWarning`).
- `compileall -q shared services tests scripts`, `pip check`: passed.
- Android JVM `testDebugUnitTest`: **94 passed, 0 failed, 0 errors, 0 skipped**
  (`CoordinatorIdentityVerifierTest`: 4, `WorkerAuthTest`: 26,
  `CoordinatorConnectivityTest`: 43, `WorkerWebSocketTest`: 17,
  `CapabilityProfileTest`: 3, `ProtocolCapabilityMapperTest`: 1).
- Android `:app:assembleDebug`: `BUILD SUCCESSFUL`.

HTTP tests use `httpx.AsyncClient` with `ASGITransport` because Starlette's
`TestClient` emits a deprecation warning with the installed httpx stack. The
WebSocket tests necessarily use `TestClient` and currently produce that single
non-failing warning; it is documented rather than suppressed.
