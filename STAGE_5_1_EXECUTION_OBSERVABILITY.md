# PocketCompute — Stage 5.1: Execution Pipeline Observability & Latency Analysis

**Date:** 2026-12-30  
**Branch:** `fix/idle-429-backoff-recovery` (based on `8157650`)  
**Runtime:** Python `3.15.2`  
**Handler:** `pocketcompute.text.wordcount@1.0.0`  
**Dataset:** `sherlock_scandal_excerpt.txt` (`19,972` B, `5` units, `sha256:7d69e6f693678f893c1321124cd9c011a5bc54e2bf4030bcda20c0e105ad4e56`)

---

## 1. Architecture & Trace Schema

Added a lightweight, bounded, privacy-safe SQLite execution trace store (`execution_traces`) without introducing external monitoring dependencies or bumping `PRAGMA user_version` (existing v3 databases create the table non-destructively via `Database._ensure_execution_traces_table()` called unconditionally in `Database.initialize()`).

- **Columns:** `trace_id`, `task_id`, `work_unit_id`, `attempt_id`, `node_id`, `handler_id`, `handler_version`, `stage`, `status`, `duration_ms`, `correlation_id`, `occurred_at`, `metadata_json`.
- **Indexes:** `(task_id, trace_id)` and `(occurred_at)`.
- **Retention:** Bounded at `10,000` rows (oldest pruned periodically on every 100th insert).
- **Privacy:** `metadata_json` allow-lists only safe numeric/short-enum keys (`total_units`, `attempt_number`, `worker_duration_ms`, `progress_percent`, `error_code`, `target_role`, `created`, `accepted`, `reason`, `reclaimed_count`, `unit_count`); strings truncated to 80 chars. Tokens, auth headers, payloads, and dataset contents are never persisted.
- **Reliability:** `record_execution_trace()` is best-effort so trace write failures never abort task execution.

### Instrumented Lifecycle Stages
Measured with `time.perf_counter()` for durations and UTC timestamps for chronology:
- `task.submitted`, `task.validated` (partition duration), `task.persisted` (SQLite write duration)
- `work.assigned` (DB claim duration, `attempt_id`, `attempt_number`, `node_id`)
- `work.progress` (accepted progress updates)
- `work.result_received`, `work.result_validated` (handler validation duration), `work.completed` / `work.failed` (DB commit duration + worker-reported `duration_ms`)
- `task.aggregation_completed` (aggregation duration), `task.completed`, `task.cancelled`

### Endpoints & Dashboard Integration
- **Coordinator (admin loopback + `X-Coordinator-Token`):** `GET /api/v1/tasks/{task_id}/trace?limit=200` (`401` unauthenticated, `404` unknown task).
- **Dashboard (`tools/dashboard/server.py`, `ui.py`):** `GET /api/dashboard/tasks/{task_id}/trace` (server-side proxy, sanitized via `sanitize_output`). Exposed via an on-demand **Load Trace** button (**never** auto-polled) showing summary stage metrics and a per-unit table (`queue_wait_ms`, `assign_to_result_ms`, `worker_duration_ms`, `validate_ms`, `commit_ms`).

---

## 2. Controlled Physical Sherlock Benchmarks (1 Warm-Up + 3 Measured / Mode, 8 s Spacing)

All 12 runs completed (`status=COMPLETED`, exact reference hash match).

| Mode | Run | Task ID | Wall (ms) | Server (ms) | Validate (ms) | Persist (ms) | Avg Queue→Claim (ms) | Worker Exec (ms) | Agg (ms) | Split (And/Win) |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `windows` | `warmup-1` | `task-126b1ec8c2c5490882af` | `2,201.3` | `2,130.5` | `0.49` | `16.40` | `1,191.21` | `22.0` | `11.56` | `0 / 5` |
| `windows` | `measured-1` | `task-1bc4795f34f44e248aa3` | `1,514.9` | `1,397.36` | `0.46` | `21.61` | `649.55` | `11.0` | `11.54` | `0 / 5` |
| `windows` | `measured-2` | `task-f993626f130749778eb5` | `1,633.6` | `1,411.31` | `0.69` | `22.49` | `654.27` | `23.0` | `11.45` | `0 / 5` |
| `windows` | `measured-3` | `task-afd2acfafa7c44f48c14` | `1,618.6` | `1,410.70` | `0.44` | `23.29` | `624.99` | `20.0` | `12.09` | `0 / 5` |
| `android` | `warmup-1` | `task-458bbf423e314f9a9df5` | `2,104.9` | `1,847.85` | `0.40` | `19.87` | `805.88` | `504.0` | `10.05` | `5 / 0` |
| `android` | `measured-1` | `task-ec70a639514c4d81ac98` | `12,779.0` | `12,624.94` | `0.40` | `19.41` | `2,510.35` | `474.0` | `11.26` | `5 / 0` |
| `android` | `measured-2` | `task-886ac521c4434e1cbd60` | `2,165.5` | `1,992.66` | `0.41` | `17.20` | `862.22` | `539.0` | `13.82` | `5 / 0` |
| `android` | `measured-3` | `task-b52d59fb75014eab9ea7` | `2,119.6` | `1,956.12` | `0.48` | `18.58` | `842.09` | `544.0` | `11.85` | `5 / 0` |
| `distributed` | `warmup-1` | `task-a631719b419a4213912d` | `1,903.7` | `1,698.83` | `0.41` | `56.71` | `821.78` | `426.0` | `13.95` | `2 / 3` |
| `distributed` | `measured-1` | `task-062f540c47ad434996e6` | `1,277.2` | `1,020.18` | `1.15` | `23.86` | `367.06` | `231.0` | `12.49` | `2 / 3` |
| `distributed` | `measured-2` | `task-2c20a8f183274ad9818f` | `1,309.5` | `1,040.93` | `0.63` | `22.13` | `394.23` | `233.0` | `11.83` | `2 / 3` |
| `distributed` | `measured-3` | `task-a83770df16684f19956a` | `16,496.7` | `16,299.36` | `0.52` | `23.55` | `6,884.01` | `94.0` | `11.59` | `1 / 4` |

### Summary Statistics (3 Measured Runs / Mode)
- **`windows`:** median **`1,618.64 ms`**, mean `1,589.03 ms`, min `1,514.88`, max `1,633.58` (`server_median = 1,410.70 ms`).
- **`android`:** median **`2,165.53 ms`**, mean `5,688.05 ms`, min `2,119.59`, max `12,779.02` (`server_median = 1,992.66 ms`).
- **`distributed`:** median **`1,309.52 ms`**, mean `6,361.14 ms`, min `1,277.24`, max `16,496.65` (`server_median = 1,040.93 ms`).

---

## 3. Evidence-Backed Bottlenecks

1. **Coordinator DB/CPU overhead is negligible (`~35 ms` total, <3% of wall time):**
   - Validation: `0.40–1.15 ms`
   - SQLite persist: `17.20–23.86 ms`
   - Aggregation: `11.26–13.82 ms`
2. **Queue→Claim latency dominates uncontended runs (~40–46% of wall time):**
   - `windows`: `625–654 ms` average across 5 units (largely `100 ms` pacing + sequential HTTP round-trips).
   - `android`: `842–862 ms` average across 5 units.
   - `distributed`: `367–394 ms` average across 5 units.
3. **Tail spikes (`12.8 s` Android, `16.5 s` Distributed) still happen under the shared `120 req/60 s` limiter** even with `8 s` inter-run spacing; Windows-only showed `0` spikes in these 4 runs.

No speculative scheduler or concurrency optimizations were added in Stage 5.1.

---

## 4. Security & Limitations
- Trace endpoint requires loopback + `X-Coordinator-Token`.
- Dataset contents, tokens, and raw payloads are never persisted in `execution_traces`.
- Android worker does not yet emit client-side sub-stage timestamps (compute vs transfer) or client-side progress throttling / shared cooldown.
- PR #1 CI note: Windows CI passed on `8157650`, while Ubuntu and Android jobs failed in run `52797246356` (outside Stage 5.1 scope; not pushed).
