# Stage 4.1 — Reliability Audit, Execution Benchmarking & Temporary Dashboard

Status: **Implemented and verified locally** (no push to GitHub; remote CI for
Stage 4.1 remains unverified until owner authorizes a push). No Stage 5 work
was started.

## 1. Confirmed Defects Found & Fixed

| # | Area | Defect | Fix | Regression Test |
|---|---|---|---|---|
| 1 | `shared/protocol/workloads.py` | Pydantic v2 default lax coercion allowed `bool`, `float`, and numeric `str` values on integer fields (`MandelbrotParameters`, `MandelbrotTileInput`, `MandelbrotTileOutput`, `ExecutionConstraints`, `WorkProgressRequest`, `WorkResultRequest`). | Switched integer fields to `StrictInt`. | `test_strict_int_rejects_*` (Python) + `strictIntValidationRejectsBooleansStringsAndFloats` (Android) |
| 2 | `services/worker/client.py` | 30-second execution-loop challenge cache (`_last_verified_at`) was not cleared on HTTP 401/403/5xx, timeouts, network errors, oversized responses, loop exit, or challenge validation failures. | Added `invalidate_verification_cache()` and called it on every failure/disconnect/stop path; caught transient errors in `_report_progress` and aborted on 401/403. | `test_windows_worker_invalidates_challenge_cache_on_failure_and_identity_change` |
| 3 | `services/worker/executor.py` | No `proc.kill()` fallback if a timed-out/cancelled child process survived `terminate()`; `result_queue.cancel_join_thread()` and `proc.close()` were missing on cleanup. | Added `proc.kill()` fallback on all three termination branches, plus `cancel_join_thread()` and `proc.close()`. | `test_windows_subprocess_invalid_payload_repeated_runs_and_no_orphans` |
| 4 | `services/coordinator/app.py` | In `submit_work_result`, if `finalize_task_completed` returned `False` (cancel/deadline racing during aggregation), response reported stale `RUNNING` status; on `aggregation_failed`, `result_sha256` could return the tile hash instead of `None`; non-`HandlerValidationError` exceptions in `aggregate()` could strand a task in `RUNNING`. | Caught `(HandlerValidationError, ValidationError, TypeError, ValueError, KeyError)` cleanly, cleared `final_result_sha = None`, and re-read authoritative task state when `finalize_task_completed` returns `False`. | `test_cancel_before_assignment_after_partial_and_during_aggregation` |
| 5 | `services/coordinator/db.py` | `claim_next_work_unit` checked `availability_state == 'paused'` but not `status == 'pending'`, and filtered supported handlers after `LIMIT 64` (starvation risk with >64 queued unsupported units). `has_queued_work_for_node` ignored expired task deadlines. | Filtered `status != 'pending'`, pushed parameterized `(handler_id, handler_version)` filter into SQL, and checked deadline expiry in `has_queued_work_for_node`. | `test_claim_skips_pending_node_and_avoids_unsupported_handler_starvation` |
| 6 | `apps/android-worker/.../WorkerExecutionCoordinator.kt` | Challenge cache (`lastVerifiedAtMillis`) was not cleared on HTTP/IO errors; fast stop/start could race in `finally` clearing `_activeTaskId`/`_activeUnitId` of a newer run; `task_cancelled` incremented `_failedUnits`. | Cleared cache on `WorkloadApiException`/`Exception`, guarded UI state reset by `isCurrentOwner`, and excluded `task_cancelled` from `_failedUnits`. | `challengeCacheInvalidatesOnHttpFailure`, `coordinatorCancelEventStopsActiveExecutionWithoutIncrementingFailedUnits` |

### Noted Non-Blocking Security / Reliability Findings

- **FastAPI body validation order on admin routes (`POST /api/v1/tasks`):** Consistent with Stage 2 `pair_confirm`, FastAPI validates the request body before calling `_require_admin_loopback(...)` inside the handler, so an empty `{}` body without `X-Coordinator-Token` returns `422` instead of `401`. Valid bodies without a token return `401`. Moving admin auth to a FastAPI `Depends` is recommended in a future hardening pass.
- **Transient Windows loopback test race (`WorkerWebSocketTest.loopbackServerParsesStateEventFrame`):** The first full Android test run hit `java.net.SocketException` on line 939 of the mock server teardown when writing a close frame after the client disconnected; the immediate re-run of `WorkerWebSocketTest` and `WorkloadExecutionTest` passed cleanly (`BUILD SUCCESSFUL`).
- **Windows per-tile spawn overhead:** `services/worker/executor.py` spawns a fresh Python process per work unit via `multiprocessing.get_context("spawn")`. Measured overhead dominates small Mandelbrot tiles (see benchmark results below). A persistent worker pool is deferred to Stage 5+.
- **Foreground-only Android execution:** Android execution remains foreground-scoped (no Foreground Service). Backgrounding stops execution and releases assignments cleanly.
- **Android `onProgress` batching:** Mid-tile HTTP progress calls are suppressed in `WorkerExecutionCoordinator.kt` (only progress `100` is sent before result submission); coordinator cancellation during execution arrives immediately via WebSocket `work.cancelled`.

## 2. Execution Benchmark Runner (`scripts/benchmark_stage4.py`)

Supports three fair, identical-parameter modes (`windows`, `android`, `distributed`):
- Workload: `pocketcompute.mandelbrot.fixed_point@1.0.0`, `128x128`, `16` tiles (`32x32`), `max_iterations=256`, `center_x_q28=-134217728`, `center_y_q28=0`, `pixel_step_q28=6291456`.
- Reference SHA-256: `sha256:2edb37c80b68d677cdd384178cbadc4c6c4fbc6055567fdd68811c8345962f69` (`min=1`, `max=256`, `checksum_sum_u64=783496`).
- Warm-up runs are recorded and excluded from median/min/max/stddev calculations.
- Invalid or incomplete runs are retained in the report and prevent declaring a winner.
- Disclaimer: **Fixed-point Q28 Mandelbrot CPU tile benchmark only; not a general ML or GPU performance benchmark.**

### Measured Results (Physical Hardware)

| Mode | Environment | Valid / Measured | Median Elapsed | Min / Max | Std Dev | Tiles (W / A) | Hash Match |
|---|---|---|---|---|---|---|---|
| **In-process Python reference** | Windows host (`128x128`, 16 tiles, no IPC) | 1 / 1 | `206.96 ms` | — | — | 16 / 0 | YES (`2edb37c8...`) |
| **Windows only** (`stage41_windows_isolated.json`) | Isolated temp dual-listener coordinator & temp SQLite DB (`1` warm-up + `3` measured) | **3 / 3** | **`20,472.51 ms`** | `19,785.92` / `20,808.94 ms` | `521.4 ms` | `16 / 0` | **YES** (`2edb37c8...`) |
| **Android only** | *Not re-run in Stage 4.1* — pre-existing coordinator PID `17060` holds an ephemeral in-memory admin token (not available to agent; process intentionally preserved) | unavailable | unavailable | unavailable | unavailable | unavailable | unavailable |
| **Windows + Android distributed** | *Historical Stage 4 E2E (`b8d64be`, 1 run, alternating 8W/8A)*; multi-rep Stage 4.1 run requires owner admin token | 1 / 1 (Stage 4 E2E) | `11,192 ms` (single run) | — | — | `8 / 8` | **YES** (`2edb37c8...`) |

**Key benchmark finding:** Per-tile `multiprocessing` (`spawn`) startup on Windows accounts for `~20.3 s` out of `20.5 s` total (~99× overhead vs `206.96 ms` in-process compute). In the Stage 4 distributed run, splitting 8/8 across Windows and Android reduced total wall time to `11,192 ms` primarily because Windows spawned 8 processes instead of 16.

To run all three modes back-to-back against a coordinator started with a known token file:

```powershell
.\.venv\Scripts\python.exe -m scripts.benchmark_stage4 `
  --modes windows,android,distributed `
  --admin-token-file <path-to-token-file> `
  --android-node-id <android-node-id> `
  --reps 3 --warmup 1
```

## 3. Temporary Real Dataset Execution Console (`tools/dashboard/`)

> **Updated:** The initial mock/DEMO dashboard (`tools/dashboard/demo_data.py`)
> has been **deleted** and replaced with a real dataset ingestion,
> partitioning, execution, monitoring, and result-verification console. No
> fictional devices, tasks, events, benchmarks, or simulated DEMO mode remain.

- **New registered dataset handler (`pocketcompute.text.wordcount@1.0.0`):**
  - Added to `shared/protocol/workloads.py` (with `str_strip_whitespace=False`
    on text input models to preserve trailing newlines),
    `services/execution/handlers.py`, `services/coordinator/app.py`
    (`_parse_aggregated_summary`), and Android `WorkloadHandlers.kt`
    (`TextWordCountHandler`).
  - Shared golden fixture: `shared/protocol/fixtures/text_wordcount_golden_v1.json`
    (verified bit-for-bit across Python and Kotlin JVM tests).
  - Line-boundary UTF-8 chunking (zero gap, zero overlap, exact reconstructed
    SHA-256) with deterministic ASCII `[a-z0-9]+` token frequency counting.
  - Existing `pocketcompute.mandelbrot.fixed_point@1.0.0` remains intact.
- **Real bundled sample datasets (`tools/dashboard/datasets/SOURCES.md`):**
  - `sherlock_scandal_excerpt.txt` (`19,972` B, `468` lines, Project Gutenberg
    #1661, US Public Domain, `sha256:31d67d8d279909e4bb78e91baeff2c070f8aa17f4ca11717f2cef362ede4d680`).
  - `iris.csv` (`4,551` B, `151` lines, UCI ML Repository, CC BY 4.0,
    `sha256:6f608b71a7317216319b4d27b4d9bc84e6abd734eda7872b71a458569e2656c0`).
  - Plus validated local uploads (`.txt`, `.csv`, `.log`, `.md`, `<= 40 KiB`
    UTF-8, isolated temp directory with automatic cleanup).
- **Security:** Loopback-only (`127.0.0.1:8090`), `Host`/`Origin` allow-list,
  per-request CSP nonce, `X-Frame-Options: DENY`, `nosniff`, `no-store`,
  `Referrer-Policy: no-referrer`, strict `textContent` rendering, and
  server-side-only admin token (`--admin-token-file` or
  `POCKETCOMPUTE_ADMIN_TOKEN`). Refuses task submission if the required real
  worker is unavailable (never simulates missing workers).
- **Real Windows subprocess E2E (`sherlock_scandal_excerpt.txt`, 5 chunks):**
  - `task-31f1e67fcf0047c1b733` -> `COMPLETED`, `verified=True`, `8,207.4 ms`.
  - `468` lines, `3,521` tokens, `1,136` unique (`the=155, of=111, and=102, a=97, i=95`).
  - Reconstructed SHA-256 matched dataset (`sha256:31d67d8d...`).
  - Result SHA-256: `sha256:7d69e6f693678f893c1321124cd9c011a5bc54e2bf4030bcda20c0e105ad4e56`.
- **Test summary (updated):**
  - Python 3.15.2 `pytest -q`: **291 passed, 1 warning in 152.00s**;
    `compileall`, `pip check`, `git diff --check` all exit `0`.
  - Android `:app:testDebugUnitTest :app:assembleDebug`: **BUILD SUCCESSFUL**,
    **103/103 passed, 0 failed, 0 errors, 0 skipped** (`WorkloadExecutionTest` 9/9).
- **Live physical Android step remaining:** Existing coordinator PID `17060`
  was left untouched and predates `pocketcompute.text.wordcount@1.0.0`. Restart
  it with `.\scripts\start_coordinator.ps1` and install the rebuilt APK via
  `adb install -r apps\android-worker\build\outputs\apk\debug\app-debug.apk`
  before running live Android-only or distributed `text.wordcount` jobs.

### Start / Stop Instructions

```powershell
.\.venv\Scripts\python.exe -m tools.dashboard.server `
  --worker-port 8000 `
  --admin-port 8001 `
  --admin-token-file <path-to-token-file>
```

Open `http://127.0.0.1:8090/`. Stop with `Ctrl+C`.

## 4. Verification Summary

- **Python 3.15.2 full test suite:** `290 passed, 1 warning in 137.37s` (pre-existing `StarletteDeprecationWarning`).
- **`compileall -q shared services tests scripts tools`:** exit `0`.
- **`pip check`:** `No broken requirements found.` (exit `0`).
- **`git diff --check`:** exit `0`.
- **Android `:app:assembleDebug`:** `BUILD SUCCESSFUL`.
- **Android `:app:testDebugUnitTest`:** `102` tests; `WorkloadExecutionTest` **8/8 passed** (3 new Stage 4.1 tests). One pre-existing transient Windows loopback teardown race occurred in `WorkerWebSocketTest.loopbackServerParsesStateEventFrame` on the initial run and passed immediately on re-run (`BUILD SUCCESSFUL in 10s`).
- **Physical device telemetry check (`Infinix X6815B`, `0788731237162842`):** ADB attached (`device`), `adb reverse tcp:8000 tcp:8000` active, `dumpsys battery` readable (`USB powered: true`, `level: 98`, `temperature: 30.1 °C`).
- **Dashboard smoke test:** Verified `DEMO` (`simulated=True`, 9 runs) and `LIVE` (`simulated=False`, `coord_conn=False`, 4 real Windows benchmark runs, `winner=None`) responses.
- **Remote CI:** Not pushed (per instruction — awaiting owner authorization).

## 5. Recommendation for Stage 5

Before building cost-based scheduling or ML handlers in Stage 5:
1. Replace per-tile Python `spawn` in `services/worker/executor.py` with a bounded reusable worker process pool to eliminate the ~1.25s/tile startup penalty.
2. Run the full 3-mode physical benchmark (`windows`, `android`, `distributed`, 3 reps + 1 warm-up each) with the owner's coordinator admin token file so cost-model weights use measured Windows, Android, and distributed baselines.
3. Move admin token validation on mutation endpoints to a FastAPI `Depends` so unauthenticated malformed bodies return `401` before `422`.
4. Harden `WorkerWebSocketTest.loopbackServerParsesStateEventFrame` mock server teardown against Windows `WSAECONNABORTED`.
