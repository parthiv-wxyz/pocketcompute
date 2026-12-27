# Android Worker Foundation

## Scope

Milestone 2 preparation establishes a minimal native Kotlin/Jetpack Compose
application in `apps/android-worker`. Stage 1 adds development-only USB/ADB
connectivity validation, Stage 2 adds Keystore-backed pairing and session
authentication, and Stage 3 adds the loopback RFC 6455 authenticated WebSocket
control channel. Task execution, scheduling, transfer, and result aggregation
remain future milestones.

## CPU-first execution policy

The initial Android release is CPU-only. Future worker components may profile
CPU architecture and topology, logical processors, memory pressure, battery and
charging state, thermal status, and application resource limits. Runtime
profiling must use measured device values; static hardware claims are not a
substitute for profiling.

The worker should expose an execution-backend abstraction so the CPU backend
remains independent from a future optional GPU backend. GPU metadata may be
reported separately, but OpenGL ES support is only a UI-rendering capability
and must not be advertised as GPU compute support.

The current profiler collects a renderer/vendor string through a temporary
OpenGL ES metadata context when the platform permits it. This is display
metadata only; it is never mapped to compute support. Future GPU work requires
a separate milestone, compatibility checks, distinct performance and thermal
benchmarks, and explicit project-owner approval. No
GPU compute dependency or implementation is part of this foundation.

## Toolchain

- JDK 17.0.21.1 (Eclipse Temurin)
- Gradle Wrapper 8.10
- Android Gradle Plugin 8.7.3
- Kotlin 2.0.21
- Jetpack Compose BOM 2024.09.03
- Compile SDK 35, minimum SDK 31, target SDK 35

The project is a single Android application module. It uses the existing
physical-device CLI workflow and does not require Android Studio or an
emulator.

## Capability profiler

`profile/AndroidHardwareProfiler` takes one read-only snapshot when the
overview screen is created. It uses Android public APIs for version, memory,
battery, thermal status, and app storage, and safely reports unavailable values
when an API or sensor is absent. CPU topology is retained as kernel topology
metadata when readable; physical-core count remains unknown unless a reliable
platform source is available. `ProtocolCapabilityMapper` maps only fields
already defined by `shared/protocol/models.py` and rejects incomplete profiles
rather than inventing measurements.

## Stage 1 USB connectivity

The Windows-side `services/coordinator/adb.py` adapter invokes only fixed ADB
argument lists with `shell=False`. It parses `adb devices -l`, distinguishes
authorized, unauthorized, offline, and unknown states, rejects ambiguous
multiple-authorized-device selection, and manages `adb reverse` with bounded
retries and cleanup. `UsbTransportManager` tracks USB availability and reverse forwarding
independently from pairing and application registration. Its `reconcile()` path
preserves valid existing mappings (leaving unrelated reverse mappings intact),
replaces missing or stale mappings, and verifies the recreated rule before
marking `FORWARDED`. `UsbDeviceMonitor` runs bounded polling inside the
coordinator's FastAPI `lifespan` (when `POCKETCOMPUTE_USB_AUTO_MONITOR` is
enabled, default `true` from environment) to recover automatically after USB
disconnect/reconnect cycles and ADB server restarts, while honoring explicit
`POCKETCOMPUTE_ADB_SERIAL` selection and refusing to trust unauthorized,
offline, or ambiguous devices.

The Android app uses a single shared `CoordinatorEndpoint` (loopback-only,
default `http://127.0.0.1:8000` with `baseUrl` and validated
`webSocketUrl(nodeId)` deriving `ws://127.0.0.1:8000/api/v1/ws/worker/{node_id}`
from the same host/port). `MainActivity` displays the actual active
coordinator URL so the UI always reflects the configured endpoint.
`CoordinatorEndpointPreferences.load()` reads from `pocketcompute_connectivity`
(`MODE_PRIVATE`) through a testable key-value store interface and performs a
safe one-time migration from stale loopback E2E port `18000` back to `8000`
(previously leaked by an earlier version of `scripts/validate_stage3_device.py`
via `run-as`). Invalid persisted values fall back safely to defaults without
touching `pocketcompute_worker_credentials`, `AndroidKeyStore`, `nodeId`,
pairing, or session state. It checks health and handshake, then posts app/device
identity to `POST /api/v1/connectivity/announce`. The coordinator accepts this
announcement only from a loopback client. The endpoint is intentionally not an
authentication or pairing mechanism; ADB authorization and USB presence do not
establish application trust. The Android client uses monitor-owned bounded reconnect delays, explicit
timeouts, and a foreground-scoped, lifecycle-aware connectivity monitor (no
permanent background service). It connects when the activity enters the
foreground (while monitoring is enabled), polls `/health` while active, applies
bounded exponential backoff after failures, and wakes immediately when the
activity returns to the foreground. Manual Connect/Disconnect/Retry controls
run through `CoordinatorConnectivityViewModel`, keeping `ConnectivityState` as
the single source of truth alongside an explicit user-controlled
`monitoringEnabled` flag. Manual Disconnect cancels in-flight HTTP work,
disconnects the Android client, and suppresses automatic reconnection across
Activity background/foreground transitions without removing ADB reverse
forwarding; manual Connect re-enables monitoring, resets backoff, triggers an
immediate connection attempt, and restores health polling. Backgrounding
disconnects the development transport and stops polling; ViewModel clearing
cancels pending requests. Blocking socket `disconnect()` cleanup is dispatched
to a single shared bounded daemon worker (`AbortPolicy`, deduplicated 64-entry
queue) so cancellation stays off the Android main thread, cleanup exceptions
are safely contained, and rejected submissions cannot leave scheduling stuck.
Connection operations are serialized, lifecycle generations are validated via
lock-free snapshots (`foreground && monitoringEnabled`) to avoid lock-inversion
deadlocks, and stale responses cannot publish `CONNECTING`/`CONNECTED` or
replace newer state. The monitor owns the reconnect policy; the client performs
one connection transaction per attempt with no internal retry loop, so nested
retries cannot multiply network traffic. Backoff is reset after successful
connection, foreground resume, and manual reconnect, remains bounded without
overflow, and is not advanced while the activity is in the background or when a
lifecycle generation changes. Coroutine cancellation is preserved and real
failure details are surfaced to the connection UI without emitting spurious
errors on background transitions.

Loopback enforcement uses the direct request client address. A deployment must
not place an untrusted reverse proxy in front of this development-only endpoint
unless it preserves and securely authenticates the original client address.

For a physical-device test, enable USB debugging, accept the RSA authorization
prompt, verify `adb devices -l` reports `device`, establish the reverse rule,
start the coordinator on loopback, and launch the worker. Unauthorized,
offline, absent, or disconnected devices are reported as transport failures.

## Stage 2 pairing and authentication architecture

Stage 2 separates application trust from USB transport under
`com.pocketcompute.androidworker.auth`:

- **`WorkerCredentialStore.kt`:** Defines `WorkerAuthState`,
  `WorkerCredentials` (redacted `toString()`), `CredentialStore`,
  `InMemoryCredentialStore`, and `AndroidKeystoreCredentialStore` (256-bit
  `AES/GCM/NoPadding` key in `AndroidKeyStore`, random 12-byte IV stored in
  `MODE_PRIVATE` SharedPreferences). Generates a persistent `SecureRandom`
  `node_id` (`android-<32 hex>`) and never uses MAC, IMEI, or `ANDROID_ID` as
  a trust identity.
- **`WorkerPairingClient.kt`:** Implements the 7 Stage 2 worker endpoints
  (`pair/request`, `pair/status`, `pair/claim`, `sessions/me`,
  `sessions/renew`, `nodes/{nodeId}/profile`, `nodes/{nodeId}/heartbeat`) over
  `AuthorizedHttpTransport`. Enforces loopback-only HTTP URLs (no TLS in this
  USB development transport), validates path segments, caps response bodies at
  64 KiB, strictly parses `org.json.JSONObject`, redacts secrets from errors
  and `toString()`, and propagates `CancellationException`.
- **`WorkerAuthCoordinator.kt`:** `Mutex`-serialized state machine exposing
  `StateFlow`s (`state`, `message`, `nodeId`, `sessionExpiresAt`) across
  `UNPAIRED`, `PAIRING_PENDING`, `PAIRING_REJECTED`, `PAIRED`,
  `AUTHENTICATING`, `AUTHENTICATED`, `SESSION_EXPIRED`, and `ACCESS_REVOKED`.
  Deletes `claim_token` immediately after claim, uploads the CPU-only
  capability profile once per session, auto-renews sessions within 5 minutes
  of expiry, distinguishes `SESSION_EXPIRED` vs `ACCESS_REVOKED`, and preserves
  stored tokens and `node_id` across transient errors and manual Disconnect.
- **Connectivity & UI integration (`CoordinatorConnectivity.kt`,
  `MainActivity.kt`):** `UrlConnectionTransport` supports custom headers via a
  backward-compatible adapter (`asAuthorizedTransport()`).
  `CoordinatorConnectivityViewModel` keeps `ConnectivityState` and
  `monitoringEnabled` as the single source of truth for transport and manual
  Connect/Disconnect controls: on `CONNECTED`, it launches auth sync on
  `Dispatchers.IO`; on `disconnect()` or `onBackground()`, it cancels the
  in-flight auth job and notifies `onTransportDisconnected()` without clearing
  persisted credentials. `MainActivity` adds an **Application Trust & Auth**
  section with contextual `Request Pairing`, `Check Status`, `Renew Session`,
  and `Clear Pairing` buttons plus an explicit no-TLS loopback notice.

Stage 2 and Stage 3 automated E2E flows passed on the physical Infinix X6815B
(`0788731237162842`, Android 12, ARM64); physical USB unplug/replug and
device-side ADB RSA revocation remain pending human tests.

## Stage 3 authenticated WebSocket control channel

Under `com.pocketcompute.androidworker.ws`:

- **`WorkerWebSocketClient.kt`:** Pure-JDK `java.net.Socket` RFC 6455 client
  for loopback `ws://127.0.0.1|localhost:<port>/api/v1/ws/worker/<nodeId>`.
  Rejects `wss://`, non-loopback hosts, userInfo/fragments, mismatched
  `nodeId`, and ANY query parameters (no tokens in URLs). Sends
  `Authorization: Bearer <token>` header only, verifies `Sec-WebSocket-Accept`
  with `MessageDigest.isEqual` (RFC 6455 GUID
  `258EAFA5-E914-47DA-95CA-C5AB0DC85B11`), enforces masked client frames,
  unmasked server frames, 64 KiB payload cap, Ping->Pong replies, and
  non-blocking off-thread socket close. Catches `Exception` only, rethrows
  `CancellationException`, and never logs tokens/headers.
- **`WorkerWebSocketManager.kt`:** Single-flight lifecycle (`start`/`stop`)
  exposing `StateFlow`s (`state`, `message`, `lastHeartbeatAckAt`). Aligns
  heartbeat interval to `connection.ready`'s `heartbeat_interval_seconds`
  (`5s..60s`), uses bounded exponential backoff (`1s..30s`) while `canConnect()`
  holds, and classifies close codes cleanly: `4401` expiry -> `EXPIRED`, other
  `4401` auth/revocation codes -> `REVOKED` (stops auto-reconnect and signals
  `WorkerAuthCoordinator`), `4406`/`1008`/`1009` -> `AUTH_FAILED`, and
  `1000`/`4001`/transient errors -> bounded reconnect.
- **Integration (`CoordinatorConnectivity.kt`, `MainActivity.kt`):**
  `CoordinatorConnectivityViewModel` starts the WebSocket only when foreground,
  not cleared, `monitoringEnabled`, `state == CONNECTED`, and
  `authState == AUTHENTICATED` (and no identity mismatch is active). Restarts
  cleanly with the rotated token after session renewal, stops on
  disconnect/background/unpair, and surfaces safe **WebSocket Control Channel**
  status lines inside `AuthTrustSection`.

## Foundation Hardening Additions

- **Coordinator identity verification (`auth/CoordinatorIdentityVerifier.kt`):**
  Pure-JCA ECDSA P-256 (`SHA256withECDSA`, native on `minSdk=31`, static NIST
  P-256 curve order constant) verifies `POST /api/v1/auth/challenge` responses
  (nonce echo, ±300s clock skew, constant-time `sha256:` SPKI fingerprint & pin
  check, DER signature) **before** sending bearer tokens on HTTP requests or
  every WebSocket connect/reconnect. Existing unpinned paired credentials are
  never wiped or silently TOFU-pinned; instead, the UI presents an explicit
  **"Trust & Pin Coordinator"** flow displaying the coordinator fingerprint.
  Mismatch halts background auto-retries (`coordinatorIdentityMismatch`) while
  preserving stored credentials.
- **Local SAS pairing verification:** `CoordinatorIdentityVerifier.kt` computes
  the identical `pocketcompute-pair-sas-v1` 6-digit `NNN-NNN` verification code
  locally from `request_id`, `node_id`, `coordinator_fingerprint_sha256`, and
  `sha256(claim_token)`, failing closed if the server code disagrees or the
  coordinator omits its identity key.
- **Scheduled & idempotent session renewal:** `CoordinatorConnectivityViewModel`
  schedules pre-expiry renewal while foregrounded and connected (5-minute lead,
  5-second floor, bounded retry backoff on transient errors without emitting
  `AUTHENTICATED` on a dying token), coalesces concurrent auth sync triggers,
  eliminates TOCTOU token reads outside `WorkerAuthCoordinator.mutex`, sets
  `AUTHENTICATING` during manual renewal, and guards mutating calls with
  `shouldApply` lifecycle checks. `pendingRenewalKey` is persisted via
  synchronous `.commit()` before calling `/sessions/renew` with
  `X-Idempotency-Key` so lost renewal responses recover cleanly within the
  coordinator's bounded grace window.
- **Lifecycle & transport hygiene:** `MainActivity.onStop()` skips teardown on
  configuration changes (`if (!isChangingConfigurations)`). Capability
  profiling runs off the UI thread. `WorkerWebSocketClient` and
  `UrlConnectionTransport` reject CRLF/control characters in `accessToken` and
  headers; `SocketWebSocketConnection.close()` sends a best-effort RFC 6455
  Close frame before TCP close.
- **Deferred decisions (ADR-012):**
  - **OkHttp migration:** Deferred to the LAN TLS / binary transfer milestone
    because OkHttp WebSocket lacks a public pre-allocation frame-size cap
    equivalent to the existing pure-JDK 64 KiB check.
  - **Foreground Service:** Deferred until Stage 4+ background execution
    exists. On `targetSdk=35`, avoid `dataSync` (6h/24h timeout limit and
    `onTimeout()` enforcement); evaluate `specialUse` (with declared subtype)
    or verified `connectedDevice` when implementing background compute.
