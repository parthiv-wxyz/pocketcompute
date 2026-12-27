# PocketCompute Project Context

This file is a concise, durable project context derived from the authoritative
specification in `POCKETCOMPUTE_AI_PROJECT_MEMORY.md`. The specification remains
the detailed source of truth; this file must not be used to imply that planned
features are implemented.

## Identity and goal

PocketCompute is a heterogeneous computing platform that distributes compatible,
independent machine-learning and data-processing workloads across multiple
devices. The Windows PC is the coordinator and can also be a local worker; the
Android phone is a secondary worker. It is not a YOLO-only app, a file-transfer
utility, a virtual shared-memory computer, or an arbitrary remote-code runner.

## First release scope

Support exactly two application targets:

- Windows: coordinator, desktop management UI, scheduler, local compute worker,
  profiling, orchestration, transfers, result aggregation, and benchmarking.
- Android: native worker UI, pairing/connection, device profiling, capability
  reporting, registered task execution, worker controls, task status, and
  resource monitoring.

Linux, macOS, iOS/iPadOS, servers, VMs, containers, and edge devices are future
compatibility targets only. Keep protocols, schemas, task definitions, and
platform-specific adapters extensible, but do not implement those clients in the
initial release unless explicitly requested.

## Architecture baseline

Use a platform-neutral Master--Worker model with task-level/data parallelism:

1. Desktop UI
2. Orchestration/API and job lifecycle
3. Capability profiling and compatibility checks
4. Transport and data transfer
5. Registered task execution handlers
6. Result validation, aggregation, persistence, and benchmarking

The scheduler must be deterministic, explainable, rule-based initially, and
informed by measurements. It must account for compatibility, memory, load,
compute cost, queue overhead, transfer cost, battery, and thermal state. Unknown
compatibility is not eligibility. Start with independent work units; do not split
arbitrary programs, neural-network layers, or distributed gradients.

## Engineering and cost constraints

- Use free/open-source technologies and local execution; no paid APIs,
  subscriptions, proprietary cloud dependencies, or unnecessary infrastructure.
- Use registered task IDs/versions and validated schemas only; never execute
  arbitrary remote Python, shell, `eval`, or `exec` payloads.
- Profile actual hardware and runtimes; never assume CUDA on the Android Mali
  GPU or desktop-package compatibility on Android.
- Measure real Wi-Fi/USB application throughput and end-to-end performance.
- Separate control messages from binary payloads; stream, chunk, checksum,
  retry/resume, cache, bound, and validate transfers.
- Respect memory, CPU, battery, thermal, storage, timeout, and concurrency
  limits. Handle disconnects, cancellation, retries, duplicates, and safe
  shutdown.
- Compare PC-only with distributed execution and report queue, transfer,
  execution, result, resource, correctness, and variability metrics. A checksum
  proves file integrity, not ML-result correctness.

## Initial technology direction

Preferred open-source stack: React + TypeScript and Tauri 2 for the Windows
desktop UI; Kotlin + Jetpack Compose for Android; Python 3.15.2 + FastAPI for the PC
compute/orchestration engine; HTTP + WebSocket control/status; binary streaming
over TCP/HTTP; ADB/port forwarding as an initial USB option; SQLite; PyTorch,
scikit-learn, and OpenCV on PC as needed; LiteRT or ONNX Runtime on Android only
after exact compatibility testing; pytest and Android tests.

Incremental performance-first desktop direction (ADR-010; architectural
preference, **not yet implemented**):

- **Rust + Tauri 2:** native Windows integration, system monitoring, USB/ADB
  integration, bounded-memory file-transfer infrastructure, process lifecycle
  management, and background native operations.
- **React + TypeScript + Vite + Tailwind CSS + Zustand** (with **uPlot** as a
  lightweight telemetry charting option): desktop UI, dashboard, device
  management, workload visualization, telemetry, and transfer progress.
- **Python 3.15.2 + FastAPI + SQLite:** remains the authoritative distributed
  scheduler, compatibility checker, ML integration/coordination layer, task
  manager, result aggregator, and worker communicator; keep the coordinator
  independently managed initially.
- **Kotlin + Jetpack Compose:** Android worker, device profiling, pairing and
  connection management, and CPU-first Android-side task execution.
- **Boundaries & priorities:** prioritize lightweight footprint, low idle CPU/RAM,
  fast bounded-memory streaming transfers, low-latency event-driven
  communication (REST + WebSockets over unnecessary polling), responsive UI,
  minimal background resource use, and scalable heterogeneous support. Avoid
  duplicating functionality between Rust and Python, never move ML execution
  into the frontend, avoid unnecessary dependencies/background processes, and
  preserve existing security and registered-task execution rules.
- **Proposed targets (unverified, future full-app benchmarks):** idle desktop
  CPU below 1–2%, idle desktop memory below 150 MB, UI interaction latency below
  100 ms, near-zero unnecessary background CPU, and bounded-memory file
  transfers. Measure the complete application, not just isolated components.

Python 3.15.2 is the official runtime for the FastAPI coordinator and all
Python-based worker components. Use `.venv` and verify dependency support before
installation; do not silently downgrade to Python 3.11. The Windows Tauri and
Android Kotlin technology decisions are unchanged.

The initial Android release is CPU-only. Android workers must execute initial
workloads on CPU cores, profile heterogeneous CPU and resource conditions, and
respect battery, thermal, memory, lifecycle, and responsiveness limits. GPU
acceleration is future scope only and must use an optional separate backend;
OpenGL ES UI support must never be treated as GPU compute capability. Do not
add GPU dependencies or implementations without explicit owner approval.

## Required development discipline

Inspect the repository, branch, dependencies, tests, and documentation before
editing. Preserve working code and make incremental, testable vertical slices.
Document decisions, dependencies, setup, commands, test results, limitations,
and compatibility assumptions. Never claim completion without verification.
Maintain actual status in `PROGRESS.md`; do not turn the detailed specification
into a record of completed work.

## Development workflow ownership

Codex is the primary IDE and main development environment and is the source of
truth for implementation status. Codex owns the main implementation workflow,
architecture and technical decisions, FastAPI coordinator, shared protocol,
Windows and Android components, Git, tests, integration, documentation,
`PROGRESS.md`, and project memory.

Antigravity is a secondary assistant. It may perform independent reviews,
identify bugs, security issues, and performance problems, suggest alternatives,
or handle explicitly assigned isolated tasks. It must not overwrite or
restructure Codex implementation without approval. Both assistants must inspect
the latest repository state first, avoid concurrent edits to the same files,
document lasting decisions, and have Antigravity findings reviewed before
integration. Codex performs final integration and verification.

## Milestone 1 & Milestone 2 (Stages 1–3) implementation status

Implemented and verified: platform-neutral Pydantic v2 protocol models;
FastAPI coordinator health/handshake, explicit-admin-approved pairing,
hashed expiring pairing and session tokens, SQLite node/pairing/session/profile
persistence, authenticated profile and heartbeat endpoints, node ownership
checks, standardized errors, and future-worker WebSocket connection
infrastructure. The implementation is under `shared/protocol/` and
`services/coordinator/`, with temporary-database tests under `tests/`.

The Android worker foundation and Stage 1 USB/ADB connectivity are now
implemented in `apps/android-worker`: a
single-module Kotlin/Compose application with a launch activity, manifest,
read-only capability profiler, loopback coordinator connectivity client,
shared-protocol mapper, JVM tests, and Gradle Wrapper. The Windows coordinator has Milestone 1 pairing approval and session
authentication endpoints plus a Stage 1 controlled ADB adapter with automatic
Windows ADB discovery (`POCKETCOMPUTE_ADB_PATH` -> `ANDROID_HOME` ->
`ANDROID_SDK_ROOT` -> `%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe` ->
`PATH`, verified via bounded `adb version` check), lifecycle-aware
`UsbDeviceMonitor` (bounded polling with automatic reverse-forward recovery,
verification, backoff, and clean shutdown via FastAPI `lifespan`), safe startup
diagnostics, and loopback-only connectivity announcement. Explicit
`POCKETCOMPUTE_ADMIN_TOKEN` / `POCKETCOMPUTE_ADMIN_TOKEN_FILE` remains required
for admin endpoints. The Android worker does not yet implement pairing
approval, session authentication, WebSockets, task execution, scheduling, bulk
transfer, compatibility engine, result aggregation, or benchmarking. Its Android
connectivity monitor is foreground-scoped only (no permanent background
service): it connects on foreground entry, polls health while active, reconnects
with bounded exponential backoff after coordinator or USB failures, wakes
immediately on foreground resume, disconnects on backgrounding, and cancels
pending work when the ViewModel is cleared. Manual Connect/Disconnect controls
in `CoordinatorConnectivityViewModel` pause and resume monitoring through an
explicit user-controlled monitoring flag while keeping `ConnectivityState` as
the single source of truth; manual Disconnect cancels in-flight HTTP work,
suppresses automatic reconnection across foreground/background transitions, and
does not remove ADB reverse forwarding. HTTP cancellation cleanup runs through a
single shared bounded daemon dispatcher (`AbortPolicy`) so blocking
`disconnect()` stays off the Android main thread. Connection attempts and health
checks do not overlap, and lock-free lifecycle-generation snapshots ensure stale
responses cannot overwrite newer connection state or deadlock with lifecycle
transitions. This monitor does not add WebSockets or task execution. The monitor owns the
bounded reconnect policy and the client performs one connection transaction per
attempt without internal HTTP retries.

Milestone 2 Stage 2 pairing and authentication are now implemented on both the
coordinator and the Android worker: the coordinator adds `POST /api/v1/pair/status`,
`GET /api/v1/pair/requests`, `GET /api/v1/sessions/me`, atomic
`POST /api/v1/sessions/renew`, distinct `401` session error codes
(`invalid_authentication`, `session_expired`, `session_revoked`,
`access_revoked`), safe SQLite schema migrations
(`pairing_requests.capability_json`, `sessions.revoked_reason`), bounded
in-memory `PairingRateLimiter`, and a loopback-only `GET /admin` management
console (CSP nonce, `textContent` rendering, in-memory admin token). The
Android worker adds `WorkerCredentialStore` (`AndroidKeyStore` AES/GCM storage
and stable random `node_id`), `WorkerPairingClient` (loopback-only, 64 KiB
response cap, redacted `toString()`), `WorkerAuthCoordinator` (mutex-serialized
state machine with auto-renewal and token preservation across transient errors
and manual disconnect), and the **Application Trust & Auth** UI section in
`MainActivity`. USB loopback HTTP/WS has no TLS and ADB is not application
trust.

Milestone 2 Stage 3 hardens the authenticated WebSocket control channel
(`WS /api/v1/ws/worker/{node_id}`): query-param token rejection (`4401`),
header-only Bearer auth with distinct close reasons, per-connection rate
limiting (`1008`), bounded duplicate `message_id` rejection, 64 KiB payload cap
(`1009`), per-heartbeat session re-validation, `4001 superseded` replacement,
and session-renewal invalidation. The Android worker adds a pure-JDK RFC 6455
loopback client (`WorkerWebSocketClient`) and single-flight manager
(`WorkerWebSocketManager`) integrated into `CoordinatorConnectivityViewModel`
and `MainActivity`. Stage 1–3 automated E2E checks passed on a physical
Infinix X6815B (`0788731237162842`, Android 12, ARM64) via
`scripts/validate_stage3_device.py`; physical USB unplug/replug and device-side
ADB RSA revocation remain pending human tests. `docs/LAN_TLS_PROPOSAL.md` is a
design proposal only (NOT implemented).

Planned and not yet implemented: task execution, rule-based scheduling, bulk
binary transfer, compatibility engine, result aggregation, benchmarking, the
Windows Tauri desktop UI, LAN TLS/certificate verification, and GPU compute.
Do not treat planned features as complete.

## Authoritative reference

Read `POCKETCOMPUTE_AI_PROJECT_MEMORY.md` completely at the beginning of every
PocketCompute session and whenever a lasting product or architectural decision
is changed.
