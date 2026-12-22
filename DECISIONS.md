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
