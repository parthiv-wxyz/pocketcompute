# Stage 4.2 — Reusable Windows Worker Pool & Controlled Benchmarking

Status: **Windows reusable pool implemented, benchmarked, and verified**;
physical Android-only and distributed multi-rep runs remain **`BLOCKED`** while
pre-existing coordinator PID `15472` holds an ephemeral in-memory admin token
unavailable to this session (process intentionally preserved untouched). No
Stage 5 work started; no push to GitHub.

## 1. Previous vs. New Windows Worker Architecture

- **Previous (Stage 4 / 4.1):** `services/worker/executor.py` spawned a fresh
  Python process via `multiprocessing.get_context("spawn")` for **every single
  work unit** (~1.2–1.4 s startup penalty per tile/chunk on Windows).
- **New (Stage 4.2):** `ReusableWorkerPool` maintains a bounded set of
  persistent, slot-isolated spawned child processes (`DEFAULT_POOL_SIZE = 1`,
  hard cap `MAX_ALLOWED_POOL_SIZE = 4`, configurable via
  `POCKETCOMPUTE_WINDOWS_POOL_SIZE`).
  - **Slot isolation:** Each slot owns dedicated bounded `req_queue`
    (`maxsize=2`), `resp_queue` (`maxsize=32`), and `cancel_event`, plus a
    persistent child loop dispatching strictly through the allow-listed
    `build_default_registry()`.
  - **Explicit message correlation:** Every request/response carries
    `request_id`, `task_id`, `work_unit_id`, and `attempt_id`. Stale or
    uncorrelated responses are explicitly discarded.
  - **Bounded submission queue:** `max_queue_size = max(4, max_workers * 4)`
    (rejects overflow immediately with `PoolQueueFullError`).
  - **Cancellation & timeout:** Cooperative `cancel_event` check inside
    handlers with `1.5s` grace period, escalating to `terminate()` →
    `join(1.5)` → `kill()` → `join(1.0)` on **only** the stuck slot, followed
    by transparent slot restart so sibling slots keep running unaffected.
  - **Crash recovery & clean shutdown:** Dead slots return
    `worker_process_crashed` and respawn automatically; shutdown broadcasts
    `{"type": "shutdown"}`, drains queued waiters with `worker_pool_closed`,
    closes all IPC queues with `cancel_join_thread()`, closes all `Process`
    handles, and leaves zero orphan child processes.
  - **Backward compatibility:** `execute_unit_isolated(...)` stays exported
    with an optional `pool=` parameter; `execute_unit_spawn_once(...)` is
    retained strictly for controlled baseline benchmarking.

## 2. Controlled Benchmark Results (Physical Windows Host)

Host: `Windows 11`, `8` logical / `6` physical cores, `7,863.9 MiB` total RAM
(`~945 MiB` free at inspection time). All runs executed via
`scripts/benchmark_pool_stage42.py` against an isolated dual-listener
coordinator & temporary SQLite DB (`1` warm-up + `3` measured reps per config;
live DB and PID `15472` untouched).

| Workload | Units | `spawn_once` Baseline | `pool_size=1` (`init_ms`) | `pool_size=2` (`init_ms`) | `pool_size=4` (`init_ms`) | Speedup (`pool_1` vs spawn) | All Hashes Valid |
|---|---|---|---|---|---|---|---|
| **`sherlock_scandal_excerpt.txt`** (`19,972` B, PG #1661, Public Domain) | 5 chunks (`4096` B) | `6,548.83 ms` (`5` PIDs) | **`849.76 ms`** (`998.98 ms`, `1` PID) | `915.65 ms` (`2,185.90 ms`, `2` PIDs) | `873.26 ms` (`3,885.20 ms`, `4` PIDs) | **7.71×** | **YES** (`3/3` each) |
| **`iris.csv`** (`4,551` B, UCI Iris, CC BY 4.0) | 4 chunks (`1200` B) | `4,869.57 ms` (`4` PIDs) | **`920.99 ms`** (`952.62 ms`, `1` PID) | `881.65 ms` (`1,799.82 ms`, `2` PIDs) | *not run* | **5.29×** | **YES** (`3/3` each) |
| **`mandelbrot_128x128_16tiles`** (synthetic Q28 CPU compute) | 16 tiles (`32x32`) | `22,179.59 ms` (`16` PIDs) | **`4,264.90 ms`** (`1,194.92 ms`, `1` PID) | `4,407.58 ms` (`1,863.92 ms`, `2` PIDs) | `4,337.66 ms` (`3,537.59 ms`, `4` PIDs) | **5.20×** | **YES** (`3/3` each) |

### Reference Hashes & In-Process Baselines

- `sherlock_scandal_excerpt.txt`: dataset `sha256:31d67d8d279909e4bb78e91baeff2c070f8aa17f4ca11717f2cef362ede4d680`, result `sha256:7d69e6f693678f893c1321124cd9c011a5bc54e2bf4030bcda20c0e105ad4e56` (`468` lines, `3,521` tokens, `1,136` unique, in-process ref `9.82 ms`).
- `iris.csv`: dataset `sha256:6f608b71a7317216319b4d27b4d9bc84e6abd734eda7872b71a458569e2656c0`, result `sha256:02d0bff45d5a17dfda02a0df795249a286d1a111dfb640c23804585e281a29d3` (`151` lines, `1,500` tokens, `14` unique, in-process ref `1.16 ms`).
- `mandelbrot_128x128_16tiles`: result `sha256:2edb37c80b68d677cdd384178cbadc4c6c4fbc6055567fdd68811c8345962f69` (in-process ref `220.39 ms`).

### Key Finding: Why `DEFAULT_POOL_SIZE = 1` Wins
Because the coordinator enforces the Stage 4 **single-active-unit-per-worker**
invariant, `WindowsLocalWorker.run_once()` claims one unit at a time. Spawning
2 or 4 child processes adds startup time (`~1.9–3.9 s` vs `~1.0–1.2 s`) and RAM
pressure on this 8 GB host without parallelizing a single worker's claims.
Accordingly, `DEFAULT_POOL_SIZE` was set to **`1`** (`MAX_ALLOWED_POOL_SIZE = 4`
remains available for concurrent callers).

## 3. Physical Android-Only & Distributed Benchmark Status

- Live coordinator PID `15472` (`127.0.0.1:8000`/`8001`) already serves both
  `pocketcompute.mandelbrot.fixed_point@1.0.0` and
  `pocketcompute.text.wordcount@1.0.0`.
- Physical `Infinix X6815B` (`0788731237162842`) is attached via USB with
  `adb reverse tcp:8000 tcp:8000` and already has the updated APK installed
  (`lastUpdateTime=2026-12-28 19:02:38`, `firstInstallTime=2026-12-22 21:47:38`).
- **Status:** **`BLOCKED`** — PID `15472` holds an ephemeral in-memory admin
  token unavailable to this session (and must not be silently killed). No
  fixture peer was substituted or claimed as physical Android execution.

## 4. Dashboard Integration

Updated `tools/dashboard/server.py` and `tools/dashboard/ui.py` (no mock/DEMO
data) to surface live **Windows Worker Pool** telemetry on the Windows worker
card: `active_processes / max_workers`, `busy_workers`, `idle_workers`,
`queue_depth`, `total_restarts`, `total_failed`, `total_startup_ms`, and
`total_exec_ms`.

## 5. Verification Summary

- **Python 3.15.2 `pytest -q`:** **298 passed, 1 warning in 144.37s**
  (includes 7 new tests in `tests/test_stage42_worker_pool.py`).
- **`compileall -q shared services tests scripts tools`:** exit `0`.
- **`pip check`:** `No broken requirements found.` (exit `0`).
- **`git diff --check`:** exit `0`.
- **Android (`apps/android-worker`):** unchanged in Stage 4.2; Stage 4.1
  verification (`103/103` JVM tests passed, `BUILD SUCCESSFUL`) remains valid.
- **Remote CI:** Not pushed (awaiting owner authorization).

## 6. Recommendation for Stage 5

1. Run the three-mode physical benchmark (`windows`, `android`, `distributed`)
   on `sherlock_scandal_excerpt.txt` and `iris.csv` using the coordinator's
   admin token file to establish final Android-only and distributed baselines.
2. Add bounded multi-unit worker leases only if distributed benchmarks show
   Windows single-unit claim latency dominates over cross-device overlap.
3. Introduce binary blob streaming and a cost-based scheduler using the
   measured Stage 4.2 baselines.
