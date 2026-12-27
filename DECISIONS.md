# PocketCompute Architectural Decision Records (ADRs)

This file records lasting architectural, tooling, and protocol decisions for PocketCompute along with their rationale and constraints.

---

## ADR-001: Git Repository & Baseline Branching Convention

- **Date:** 2026-12-16
- **Status:** Accepted
- **Context:** Multiple AI assistants (Codex and Antigravity) collaborate on the same workspace. Prior to Milestone 0, no `.git` repository existed.
- **Decision:** Initialize a local Git repository with `main` as the default branch, commit the untouched baseline memory files first, and use feature branches + focused commits for isolated work.
- **Rationale:** Enables safe status inspection, diff review, and non-conflicting multi-agent collaboration without paid or mandatory cloud hosting.

## ADR-002: Monorepo Layout Separating Contracts, Services, and Platform Apps

- **Date:** 2026-12-16
- **Status:** Accepted (Target Structure)
- **Decision:** Organize the repository into top-level boundaries:
  - `shared/protocol/` — platform-neutral versioned JSON Schemas, OpenAPI contracts, and task-manifest definitions.
  - `services/coordinator/` — Python + FastAPI orchestration, compatibility engine, rule-based scheduler, SQLite persistence, blob/chunk transfer endpoints, and local worker.
  - `apps/windows-desktop/` — React + TypeScript + Tauri 2 Windows management UI.
  - `apps/android-worker/` — Kotlin + Jetpack Compose Android worker app.
  - `tests/` — cross-component contract and integration tests.
- **Rationale:** Preserves the 6-layer architecture from `POCKETCOMPUTE_AI_PROJECT_MEMORY.md`, keeps transport/protocol contracts independent of OS UIs, and keeps future platforms extensible without implementing them in v1.

## ADR-003: Pin PC Backend Runtime to Python 3.15.2

- **Date:** 2026-12-16
- **Status:** Accepted (supersedes the former Python 3.11 decision)
- **Context:** The project owner selected Python 3.15.2 as the official runtime. The environment must be validated against current package support rather than assuming that Python 3.11 wheels work on Python 3.15.2.
- **Decision:** Use Python 3.15.2 for the FastAPI coordinator and all Python-based worker components, isolated in the repository `.venv`. The required environment creation command is `py -3.15 -m venv .venv`; if the Windows launcher cannot resolve its registration, the equivalent direct Python 3.15.2 executable may be used only to repair the environment, with the launcher issue documented.
- **Rationale:** Establishes one owner-approved runtime across Python components and prevents silent runtime drift. Dependencies must be installed only after verifying Python 3.15.2 compatibility; unsupported packages require an explicit alternative or remain uninstalled until resolved. Tauri 2/React/TypeScript and Kotlin/Jetpack Compose remain unchanged.

## ADR-004: Physical Android Device + CLI/Gradle Workflow Over Emulators

- **Date:** 2026-12-16
- **Status:** Accepted
- **Context:** The Windows host has ~7.68 GiB total RAM, Android Studio is not installed, JDK 17.0.21.1 is installed, and Android SDK `platform-tools`, `build-tools` (`30.0.3`, `34.0.0`, `35.0.0`), and `platforms` (`android-31`, `android-34`, `android-35`) are present.
- **Decision:** Build the Android worker via Gradle Wrapper (`gradlew.bat`) + JDK 17 and test directly on the physical Infinix Zero 5G 2022 over USB/ADB and LAN Wi-Fi rather than running heavy Android emulators.
- **Rationale:** Protects the 8 GB laptop from memory exhaustion and yields real hardware thermal, battery, CPU, and transfer measurements.

## ADR-005: Versioned Control + Binary Transfer Contract (`/api/v1`)

- **Date:** 2026-12-16
- **Status:** Accepted target architecture; HTTP handshake, pairing, profiling,
  heartbeat, and WebSocket connection foundation implemented in Milestone 1;
  binary transfer remains future work.
- **Decision:** Separate control/status messaging from bulk payload transfer under a single transport-agnostic HTTP + WebSocket contract versioned by path (`/api/v1/...`) and explicit SemVer handshake (`protocol_version: "1.0.0"`):
  1. **Handshake & Capability Exchange:**
     - `GET /api/v1/handshake` — reports the coordinator's `coordinator_id`, `role`, `protocol_version`, supported endpoints, and authentication requirements. Worker identity and capability exchange occur through pairing/profile messages.
     - Rejects or downgrades gracefully on incompatible major protocol versions; unknown compatibility is treated as ineligible.
  2. **Pairing & Authentication:**
     - `POST /api/v1/pair/request` returns a worker-only one-time claim credential, stored hashed and bound to the request/node.
     - `POST /api/v1/pair/confirm` requires the coordinator admin token and records explicit approval without returning worker credentials.
     - `POST /api/v1/pair/claim` lets the approved worker exchange its claim credential for a scoped bearer session. Claims are single-use and expiring.
     - `POST /api/v1/nodes/{node_id}/sessions/revoke` and `DELETE /api/v1/nodes/{node_id}` support lifecycle control and unpairing.
  3. **Node Profiling & Telemetry:**
     - `PUT /api/v1/nodes/{node_id}/profile` — hardware/runtime snapshot (OS, CPU arch/cores/load, total/available RAM, free storage, GPU info, battery %, charging, thermal state, available runtimes, transport info).
  4. **Control & Job Lifecycle (JSON over WebSocket + HTTP fallback):**
     - `WS /api/v1/ws/worker/{node_id}` — authenticated typed JSON envelopes (`message_id`, `protocol_version`, `type`, `timestamp_utc`, `payload`). Milestone 1 implements `connection.ready`, `heartbeat`, `heartbeat.ack`, typed errors, idle timeout, and disconnect status updates; task message types remain future work.
     - Only registered `task_id` + `task_version` + validated parameter schemas are accepted; no arbitrary code/shell/eval payloads.
  5. **Binary Payload & Result Transfer (HTTP Streaming, No Base64-in-JSON):**
     - `HEAD /api/v1/blobs/{sha256}` — bounded cache existence check to skip retransmission of unchanged inputs.
     - `PUT /api/v1/blobs/{sha256}` / `GET /api/v1/blobs/{sha256}` — binary streaming (`application/octet-stream`) with `Content-Length`, `X-Content-SHA256`, and optional chunked upload endpoints (`/api/v1/transfers/{transfer_id}/chunks/{index}`) for resume/retry.
     - Payloads write to staging temp files and are promoted only after SHA-256 verification.
  6. **Transport Symmetry (Wi-Fi LAN & USB/ADB):**
     - Both transports target the exact same `/api/v1` endpoints.
     - Over Wi-Fi: Android connects to `http://<pc-lan-ip>:<port>`.
     - Over USB: PC runs `adb reverse tcp:<port> tcp:<port>` so Android connects to `http://127.0.0.1:<port>` using the identical HTTP/WS client code.
- **Rationale:** Both Python/FastAPI (`pydantic` v2) and Kotlin (`kotlinx.serialization` + `OkHttp`/`Ktor`) can generate or validate against canonical JSON Schemas in `shared/protocol/`, while keeping bulk binary I/O out of JSON and supporting Wi-Fi and USB identically.

## ADR-006: Codex Is the Primary IDE and Integration Owner

- **Date:** 2026-12-16
- **Status:** Accepted and permanent unless changed by the project owner
- **Context:** PocketCompute may use multiple AI development assistants, but the
  project needs one authoritative implementation workflow and integration owner.
- **Decision:** Codex is the primary IDE and main development environment. Codex
  owns implementation, architecture and technical decisions, the FastAPI
  coordinator, shared protocol, Windows and Android components, Git, testing,
  integration, documentation, `PROGRESS.md`, and project memory. Antigravity is
  a secondary assistant for independent reviews, bug/security/performance
  findings, alternative suggestions, and explicitly assigned isolated tasks.
  Antigravity must not overwrite or restructure Codex implementation without
  approval.
- **Collaboration rules:** Both assistants inspect the latest repository state
  before working; avoid concurrent edits to the same files; document lasting
  decisions; review Antigravity findings before integration; and keep Codex
  responsible for final integration and verification. Codex is the source of
  truth for implementation status.
- **Rationale:** A single integration owner reduces conflicting edits and keeps
  implementation status, architecture, and verification evidence consistent.

## ADR-007: Explicit Coordinator Binding and Active Session Connection Registry

- **Date:** 2026-12-17
- **Status:** Accepted for Milestone 1
- **Decision:** The coordinator binds to `127.0.0.1:8000` by default and
  requires an explicitly configured admin token. LAN host and port are opt-in
  through environment configuration. Authenticated worker WebSockets are
  tracked by node, session, and unique connection ID; lifecycle operations
  invalidate the current connection, and stale disconnects are ignored.
- **Rationale:** A safe local default prevents accidental unauthenticated LAN
  exposure, while explicit configuration remains usable for development. The
  registry makes reconnect, revocation, and re-pairing behavior deterministic
  without allowing an older connection to change newer node state.

## ADR-008: CPU-First Android Worker with Future GPU Backend

- **Date:** 2026-12-19
- **Status:** Accepted and permanent for the initial release
- **Context:** Android hardware is heterogeneous and GPU graphics support does
  not establish safe or compatible compute support. The first release must be
  measurable, resource-aware, and maintainable on physical Android devices.
- **Decision:** Initial Android PocketCompute workloads execute on CPU cores
  only. The worker foundation may report CPU, memory, battery, thermal, and GPU
  metadata, but it must not execute GPU workloads or infer GPU compute support
  from OpenGL ES. CPU and future GPU execution interfaces remain separate and
  extensible. GPU acceleration is a later optional milestone requiring explicit
  compatibility checks, independent benchmarks, and owner approval.
- **Constraints:** Do not add CUDA, OpenCL, Vulkan Compute, GPU NNAPI
  delegates, vendor-specific GPU backends, or other GPU compute dependencies in
  the initial release. Do not compromise the CPU-only path when GPU support is
  later introduced.
- **Rationale:** A CPU-first path provides a portable, testable baseline while
  respecting Android battery, thermal, memory, lifecycle, and responsiveness
  constraints.

## ADR-009: USB Development Connectivity via ADB Reverse

- **Date:** 2026-12-22
- **Status:** Accepted for Milestone 2 Stage 1 development connectivity only
- **Decision:** Use controlled ADB device discovery and `adb reverse` to expose
  the Windows coordinator's loopback development port to the Android worker.
  The coordinator remains bound to loopback by default, and a loopback-only
  connectivity announcement validates application/device reachability without
  granting pairing or worker authentication.
- **Constraints:** Invoke ADB with fixed argument lists and `shell=False`; do
  not accept shell commands from Android. Distinguish authorized, unauthorized,
  offline, absent, and multiple-device states. Bound retries, use command and
  HTTP timeouts, remove reverse forwarding on cleanup, and track transport
  availability independently from worker registration. ADB/USB is not a trust
  boundary or production transport. Wi-Fi, TLS, certificate enrollment,
  pairing, sessions, WebSockets, scheduling, and task execution remain outside
  this stage.
- **Rationale:** Reverse forwarding provides a low-infrastructure physical
  device test path while keeping the coordinator's unauthenticated development
  validation endpoint off the LAN.

## ADR-010: Performance-First Windows Desktop Stack and Technology Boundaries

- **Date:** 2026-12-27
- **Status:** Accepted architectural direction (Windows desktop application not yet implemented)
- **Context:** PocketCompute targets an 8 GB RAM Windows laptop alongside a
  resource-constrained Android device. As planning advances toward the Windows
  desktop application, the preferred stack, performance priorities, strict
  cross-runtime boundaries, and proposed benchmark targets need to be recorded
  without implying that the desktop shell is already implemented.
- **Decision:** Adopt the following preferred open-source, free-of-cost
  technology direction and layer boundaries:
  - **Tauri 2 + Rust (desktop shell & native infrastructure):** native Windows
    integration, system monitoring, USB/ADB integration, bounded-memory
    file-transfer infrastructure, process lifecycle management, and background
    native operations.
  - **React + TypeScript + Vite + Tailwind CSS + Zustand (desktop UI):**
    dashboard, device management, workload visualization, telemetry, and
    transfer progress, with **uPlot** as a lightweight telemetry charting option.
  - **Python 3.15.2 + FastAPI + SQLite (coordinator & ML orchestration):**
    authoritative distributed workload scheduling, compatibility checks, ML
    integration and execution coordination, task management, result aggregation,
    worker communication, and local persistence.
  - **Kotlin + Jetpack Compose (Android worker):** CPU-first Android worker,
    device profiling, pairing and connection management, and Android-side task
    execution (consistent with ADR-008).
  - **Communication:** REST and WebSockets, preferring event-driven updates over
    unnecessary polling, with bounded-memory streaming for large file transfers.
- **Performance priorities:** (1) lightweight application, (2) low idle CPU and
  RAM consumption, (3) fast and efficient file transfers, (4) low-latency
  communication, (5) efficient memory utilization, (6) minimal background
  resource consumption, (7) responsive UI, and (8) scalable heterogeneous
  device support.
- **Constraints:**
  - Python remains the authoritative distributed scheduler.
  - Avoid duplicating functionality between Rust and Python.
  - Do not move ML execution into the frontend.
  - Keep the Python coordinator independently managed initially.
  - Prefer event-driven communication over unnecessary polling.
  - Use bounded-memory streaming for large file transfers.
  - Preserve existing security, pairing, registered-task execution, and
    no-arbitrary-code-execution rules.
  - Avoid unnecessary dependencies and background processes.
  - Preserve the platform-neutral Master--Worker architecture.
- **Proposed benchmark targets (unverified — NOT measured results):**
  - Idle desktop CPU: below 1--2%.
  - Idle desktop memory: below 150 MB.
  - UI interaction latency: below 100 ms.
  - Near-zero unnecessary background CPU activity.
  - Bounded-memory file transfers.
  - Future benchmarks must measure the **complete application** end-to-end, not
    only isolated components.
- **Open items for future investigation:**
  - Reconcile USB/ADB ownership between Rust (`apps/windows-desktop`) and the
    existing Python implementation (`services/coordinator/adb.py`) when the
    desktop app is introduced, so functionality is not duplicated.
  - Confirm Tauri--coordinator supervision and IPC design when moving beyond an
    independently managed coordinator process.
  - Validate uPlot integration, bundle size, and React/Zustand re-render cost
    under live telemetry streams.
  - Install Rust/Cargo/`rustup` (currently missing on the development host) and
    measure full-application idle CPU/RAM on the 8 GB Windows laptop.
- **Rationale:** Explicit boundaries and lightweight tooling protect the 8 GB
  Windows host from unnecessary runtime overhead while keeping Python
  authoritative for scheduling and ML coordination.

## ADR-011: Supersede ADR-006 — Foundation Hardening Milestone Ownership

- **Date:** 2026-12-27
- **Status:** Accepted (supersedes ADR-006 for the Foundation Hardening Milestone workflow; ADR-006 is retained for historical accuracy)
- **Context:** ADR-006 assigned Codex as the sole primary implementation owner and Antigravity as a secondary reviewer. For the Foundation Hardening Milestone, the project owner explicitly assigned Antigravity (`/swarm` coordinated workflow) as implementation owner to harden the existing repository prior to Stage 4.
- **Decision:** Antigravity acts as the implementation owner, integrator, verifier, and commit decision-maker for the Foundation Hardening Milestone under explicit project-owner assignment. Historical Codex milestones (`e63033c`–`c4521f5`) and independent review principles remain intact. Future milestones follow whichever implementation owner the project owner explicitly assigns while keeping single-owner integration and conflict-free file ownership.
- **Rationale:** Records the actual governance change cleanly in a superseding ADR rather than silently rewriting ADR-006 history.

## ADR-012: Foundation Hardening — Security, Transport, Renewal, State, and Android Networking Decisions

- **Date:** 2026-12-27
- **Status:** Accepted and implemented
- **Context:** Audit of commit `c4521f5` identified gaps in cross-platform CI, loopback enforcement, admin/worker listener isolation, coordinator authentication, pairing verification, input/Host/Origin limits, session renewal lost-response recovery, worker state persistence, Android rotation lifecycle, and documentation consistency.
- **Decision:**
  1. **Strict loopback-only binding:** `CoordinatorConfig` rejects non-loopback `host`/`admin_host` bindings (`0.0.0.0`, `::`, LAN IPs) and `scripts/start_coordinator.ps1` fails closed until LAN TLS (`docs/LAN_TLS_PROPOSAL.md`) is implemented in a future milestone.
  2. **Separate loopback listeners:** Worker traffic runs on `127.0.0.1:8000` (exposed via `adb reverse`); admin UI/API runs on `127.0.0.1:8001` (`POCKETCOMPUTE_ADMIN_HOST`/`POCKETCOMPUTE_ADMIN_PORT`), never passed to `adb reverse`. Both share one in-process `CoordinatorRuntime`.
  3. **ECDSA P-256 coordinator identity (`cryptography==51.0.1`):** Approved free/open-source prebuilt `cp315` wheel on Python 3.15.2 (matching Android `minSdk=31` native `SHA256withECDSA` and `docs/LAN_TLS_PROPOSAL.md`). Android verifies a domain-separated `POST /api/v1/auth/challenge` signature against its pinned SPKI SHA-256 fingerprint before sending bearer credentials on HTTP or WebSocket connect/reconnect. Existing unpinned paired devices undergo explicit non-destructive `"Trust & Pin Coordinator"` migration rather than silent TOFU or credential wiping.
  4. **Human-verifiable pairing SAS:** Deterministic 6-digit `NNN-NNN` verification code derived from `pocketcompute-pair-sas-v1` over `request_id`, `node_id`, `coordinator_fingerprint_sha256`, and `token_hash`. Android computes and checks it locally; `POST /api/v1/pair/confirm` requires a matching `verification_code` on approval (`409` on missing/mismatch).
  5. **Idempotent renewal grace window:** `POST /api/v1/sessions/renew` accepts `X-Idempotency-Key`, revokes the old session immediately for all other HTTP/WS endpoints, and permits bounded retries (default 60s fixed window, max 3 retries) solely on `/sessions/renew` until the new session is confirmed or an admin revokes/repairs/unpairs the node.
  6. **Authoritative worker state dimensions:** Connectivity is derived live from `ConnectionRegistry`. SQLite tracks `availability_state` (`pending`, `active`, `paused`) and `execution_load` (`idle`, `busy`, `unknown`) alongside backward-compatible `nodes.status`. Startup recovers stale `available`/`busy` rows to `offline`/`idle` while preserving `pending`/`paused`. Task execution states remain future Stage 4 scope.
  7. **Android networking & lifecycle:** **Defer OkHttp migration** (the pure-JDK RFC 6455 client enforces a pre-allocation 64 KiB frame cap that OkHttp WS does not expose publicly; revisit for LAN TLS / binary transfer) and **defer Foreground Service** (no background compute tasks exist yet; on `targetSdk=35`, avoid `dataSync`'s 6h/24h timeout cap and evaluate `specialUse` / `connectedDevice` in Stage 4+). Fix configuration-change teardown with `if (!isChangingConfigurations)` in `MainActivity.onStop()`.
  8. **Python runtime:** Retain Python 3.15.2 (do not downgrade to 3.11 or upgrade to 3.15.3 without explicit approval and verification).
- **Rationale:** Establishes a verifiable, minimal-dependency, secure foundation before starting Stage 4 workload execution.

## ADR-013: Stage 4 — Deterministic Q28 Mandelbrot, Pull-Based Execution, and SQLite v3

- **Date:** 2026-12-27
- **Status:** Accepted and implemented
- **Decision:**
  1. **Pull-based HTTP work plane + WS signalling:** Work claims, progress, and results use authenticated loopback HTTP (`<= 64 KiB` cap); existing WebSocket carries only `work.available` and `work.cancelled` wake/cancel signals.
  2. **Deterministic Q28 integer Mandelbrot (`pocketcompute.mandelbrot.fixed_point@1.0.0`):** Use signed 64-bit Q28 arithmetic (`SCALE = 1 << 28`, escape `1 << 58`, overflow-safe bounds) with big-endian uint16 Base64 tile outputs and SHA-256 verification so Python and Kotlin match bit-for-bit across architectures.
  3. **SQLite schema v3:** Persist `node_handlers`, `tasks`, `work_units`, and `work_attempts` via transactional `PRAGMA user_version = 3` migration with `BEGIN IMMEDIATE` state transitions, single-unit-per-worker concurrency, lease/deadline expiry, and synchronous disconnect/startup recovery.
  4. **Isolated Windows worker & foreground Android CPU worker:** Windows executes units in spawned `multiprocessing` child processes outside the coordinator event loop (`services/worker/`); Android runs foreground-scoped on `Dispatchers.Default` with zero new Gradle dependencies, zero GPU compute, and zero Foreground Service.
  5. **Bounded 30s execution-loop challenge cache:** Both workers cache verified coordinator challenge results for up to 30 seconds inside active execution loops (while still verifying unconditionally on startup, reconnect, and every WebSocket upgrade) and throttle progress to ≥25% increments to stay safely within the shared loopback `120/60s` rate limit.
- **Rationale:** Delivers a provably exact, safe, resource-bounded distributed execution baseline across Windows and Android without introducing premature schedulers, blob servers, or background services.
