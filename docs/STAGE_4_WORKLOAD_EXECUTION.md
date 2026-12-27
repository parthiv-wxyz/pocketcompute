# Stage 4 — Workload Execution Framework

Status: **Implemented and physically verified** across Windows x86_64 and
Android ARM64 (`Infinix X6815B`, `0788731237162842`).

## Architecture Overview

Stage 4 establishes PocketCompute's first deterministic, heterogeneous
CPU-only distributed execution path without changing the Foundation Hardening
security model or dual-listener architecture:

- **Control signalling (WebSocket):** Existing `WS /api/v1/ws/worker/{node_id}`
  delivers sanitized `state.event` wakeups (`work.available`, `work.cancelled`).
- **Work & result transport (HTTP):** Authenticated loopback HTTP endpoints
  under `/api/v1` carry bounded JSON payloads (`<= 64 KiB`). Workers continue
  to verify the coordinator's ECDSA P-256 identity challenge before sending
  bearer credentials (with a bounded 30s cache inside the execution loop;
  fresh challenge unconditionally on startup, reconnect, and every WS upgrade).
- **Listener isolation:** Task creation, inspection, cancellation, and manual
  reclaim reside exclusively on the admin listener (`127.0.0.1:8001`); worker
  discovery, handler registration, claim, progress, and result submission live
  on the worker listener (`127.0.0.1:8000`).

## Shared Protocol (`shared/protocol/workloads.py`)

- Versioned models (`WORKLOAD_PROTOCOL_VERSION = "1.0.0"`, `extra="forbid"`):
  `HandlerDescriptor`, `WorkerHandlersUpdateRequest`/`Response`,
  `MandelbrotParameters`, `MandelbrotTileInput`, `MandelbrotTileOutput`,
  `ExecutionConstraints`, `CreateTaskRequest`, `TaskSummary`, `WorkUnitSummary`,
  `TaskResultSummary`, `TaskDetailResponse`, `WorkClaimRequest`/`Response`,
  `WorkProgressRequest`/`Response`, `WorkResultRequest`/`Response`.
- Shared golden fixture:
  `shared/protocol/fixtures/mandelbrot_golden_v1.json` (verified bit-for-bit
  by both Python and Kotlin JVM tests).

## Allow-Listed Handler Registry & Deterministic Workload

- Python registry: `services/execution/handlers.py` (`HandlerRegistry`,
  `MandelbrotFixedPointHandler`).
- Android registry:
  `apps/android-worker/.../execution/WorkloadHandlers.kt`
  (`AndroidHandlerRegistry`, `MandelbrotFixedPointHandler`).
- First handler: `pocketcompute.mandelbrot.fixed_point@1.0.0`
  - Pure signed 64-bit integer **Q28 fixed-point** arithmetic
    (`SCALE = 1 << 28`, `ESCAPE_RADIUS_SQ = 1 << 58`, coordinates clamped so
    `xx + yy <= 2^59 < 2^63 - 1`, zero floating point).
  - Arithmetic right shift (`>>` in Python, `shr` in Kotlin) matches
    bit-for-bit across architectures.
  - Tile output: row-major big-endian uint16 array, standard Base64, verified
    with `sha256:<64 hex>`.
  - Bounds: `width, height <= 1024`, `tile_width * tile_height <= 4096`,
    `max_iterations <= 1000`, `tiles <= 256`.
  - Unknown handler IDs or versions are rejected; no arbitrary code, shell,
    `eval`, `exec`, or dynamic imports are accepted anywhere.

## Persistent Task Lifecycle (SQLite Schema v3)

Transactional `PRAGMA user_version = 3` migration (`_migrate_v2_to_v3`) adds
`node_handlers`, `tasks`, `work_units`, and `work_attempts` without altering
existing v2 nodes, pairing records, or sessions.

- States: `CREATED -> QUEUED -> ASSIGNED -> RUNNING -> COMPLETED | FAILED | CANCELLED | EXPIRED`.
- Atomic `BEGIN IMMEDIATE` guarantees:
  - `idempotency_key` deduplicates task creation (`200` on repeat).
  - Single active work unit per worker protects 8 GB hosts and mobile thermals.
  - Lease expiry & task deadline expiry reclaim active units automatically.
  - `max_attempts` bounds retries before terminal `FAILED`.
  - Stale, duplicate, mismatched-node, post-cancel, and tampered-hash/pixel
    results are rejected atomically.
  - Coordinator startup (`recover_active_work_on_startup`) and WS disconnect
    (`release_node_assignments`, preserving `bcfea41` synchronous cleanup)
    requeue active assignments and reset `execution_load = 'idle'`.
  - Deterministic aggregation concatenates verified tiles by `unit_index`
    outside the DB lock and records `result_sha256`, `tile_hashes`,
    `executed_by_nodes`, `min_iterations`, `max_iterations_observed`, and
    `checksum_sum_u64`.

## Workers

- **Windows local worker (`services/worker/`):** Executes each work unit in a
  separate `multiprocessing` (`spawn`) child process with cooperative
  cancellation, timeout enforcement, crash detection, progress reporting
  (throttled to ≥25% / 100%), and pinned ECDSA P-256 coordinator verification.
- **Android CPU worker (`apps/android-worker/.../execution/`):** Foreground-
  scoped Kotlin coroutine executor on `Dispatchers.Default` (zero new Gradle
  dependencies, zero GPU compute, zero Foreground Service). Preserves existing
  Keystore identity/pin/session, supports WS wake/cancel, Pause/Resume Work,
  and Cancel Tile controls in `MainActivity`.

## Physical End-to-End Verification (2026-12-27)

Executed via `python -m scripts.demo_stage4_distributed` on real hardware:
- **Coordinator:** `127.0.0.1:8000` (worker) / `127.0.0.1:8001` (admin), live
  `data/pocketcompute.sqlite3` migrated `v2 -> v3` (Infinix node & session
  preserved, no re-pairing).
- **Task:** `task-a6ea69b4788647158ab1` (`128x128`, `max_iterations=256`,
  16 `32x32` tiles, alternating 8 `windows` / 8 `android`).
- **Result:** `COMPLETED` (`16/16`, `failed=0`, `elapsed_ms=11192`).
- **Executed by nodes:**
  `{'android-e2bb5ed951fbde09e2d7aee9b3682d3c': 8, 'windows-demo-worker': 8}`.
- **Aggregated SHA-256:** `sha256:2edb37c80b68d677cdd384178cbadc4c6c4fbc6055567fdd68811c8345962f69`
- **Reference  SHA-256:** `sha256:2edb37c80b68d677cdd384178cbadc4c6c4fbc6055567fdd68811c8345962f69`
- **min / max / checksum_sum_u64:** `1 / 256 / 783496` (exact match).
- **Temporary Windows demo node:** cleanly unpaired after completion; real
  Infinix worker preserved.

## Known Limitations & Deferred Scope

- No cost-based scheduler, binary blob streaming, ML task handlers, Tauri
  desktop UI, Android Foreground Service, LAN TLS, or GPU compute (all future
  milestones).
- Performance claims are explicitly out of scope; Stage 4 demonstrates
  correctness, isolation, lifecycle recovery, and exact cross-platform parity.
- Shared loopback `general_rate_limit` (`120/60s`) applies to all `127.0.0.1`
  traffic combined; bursty multi-worker polling on loopback relies on throttled
  progress (≥25%) and the bounded 30s execution-loop challenge cache.
