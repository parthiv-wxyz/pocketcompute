# PocketCompute — Stage 4.3 Physical Cross-Device Verification & Controlled Benchmarking

**Date:** 2026-12-30  
**Branch:** `fix/idle-429-backoff-recovery` (based on `fd80fbe` + uncommitted in-page dashboard admin token update)  
**Runtime:** Python `3.15.2`  
**Handler:** `pocketcompute.text.wordcount@1.0.0`  
**Primary Dataset:** `sherlock_scandal_excerpt.txt` (`19,972` bytes, `468` lines, `chunk_max_bytes=4096`, `5` units)  
**Dataset SHA-256:** `sha256:31d67d8d279909e4bb78e91baeff2c070f8aa17f4ca11717f2cef362ede4d680`  
**Independent Reference Result SHA-256:** `sha256:7d69e6f693678f893c1321124cd9c011a5bc54e2bf4030bcda20c0e105ad4e56` (`3,521` tokens, `1,136` unique)

---

## 1. Historical Evidence (Preserved — Excluded from Stage 4.3 Stats)

| Task ID | Mode | Units (Android / Windows) | Result SHA-256 | Created → Completed (UTC) |
| --- | --- | --- | --- | --- |
| `task-00906acdc46e4d5e98a4` | `distributed` | `4 / 1` (5/5 completed, 0 failed, 0 retries) | `sha256:7d69e6f693678f893c1321124cd9c011a5bc54e2bf4030bcda20c0e105ad4e56` | `2026-12-28T14:23:56.038Z` → `14:23:58.184Z` |

Per-unit execution recorded in SQLite: `u0000` Android `148 ms`, `u0001` Windows `6 ms`, `u0002` Android `168 ms`, `u0003` Android `120 ms`, `u0004` Android `143 ms`.

---

## 2. Phase A — Preflight Results

- **Python:** `Python 3.15.2` (`.venv`).
- **Coordinator:** `PID 5236`, worker `127.0.0.1:8000` (`200`), admin `127.0.0.1:8001` (`200`), instance `26f70cea0b9f4aa3aa3da7ef7db4fdf0`, `12` pre-existing tasks preserved in `data/pocketcompute.sqlite3`.
- **Dashboard:** `PID 11272`, `127.0.0.1:8090` (`200`), `admin_token_configured=true` (entered in-page in server memory).
- **Android Worker:** Physical **Infinix X6815B** (`0788731237162842`), Android `12 (API 31)`, `arm64-v8a`, `adb reverse tcp:8000 tcp:8000`, `AUTHENTICATED`, WS `CONNECTED`, `IDLE`, handlers `pocketcompute.mandelbrot.fixed_point@1.0.0, pocketcompute.text.wordcount@1.0.0`.
- **Android Battery / Temp (preflight):** `99%`, `35.2 °C`, USB powered (`status: 2`).
- **Windows Worker:** Started via `POST /api/dashboard/worker/start` (`windows-dashboard-local`, reusable pool `max_workers=1`, handlers `mandelbrot@1.0.0, wordcount@1.0.0`).

---

## 3. Phases B–E — Controlled Sherlock Benchmarks (1 Warm-Up + 3 Measured per Mode)

All 12 runs returned `status=COMPLETED`, `5/5` units completed, `0` failed attempts, `0` retries, `dashboard /health = 200`, and exact reference hash match (`sha256:7d69e6f693678f893c1321124cd9c011a5bc54e2bf4030bcda20c0e105ad4e56`).

### Individual Measurements

| Mode | Run | Task ID | Elapsed (ms) | Server (ms) | Units (Android / Win) | Exec Time (And / Win ms) | Android Bat / Temp | Hash Match |
| --- | --- | --- | ---: | ---: | --- | --- | --- | --- |
| Android-only | `warmup-1` | `task-3c10b8a95eca4069a0df` | `2,511.08` | `2,091.36` | `5 / 0` | `733 / 0` | `99% / 35.3 °C` | MATCH |
| Android-only | `measured-1` | `task-5058363d86f54ec9bfcc` | `2,300.55` | `2,103.65` | `5 / 0` | `645 / 0` | `99% / 35.3 °C` | MATCH |
| Android-only | `measured-2` | `task-11cfcda9f759492c8395` | `2,321.20` | `2,046.29` | `5 / 0` | `587 / 0` | `99% / 35.3 °C` | MATCH |
| Android-only | `measured-3` | `task-ee2b17b1d13f4c369fd5` | `2,003.81` | `1,747.67` | `5 / 0` | `501 / 0` | `99% / 35.3 °C` | MATCH |
| Windows-only | `warmup-1` | `task-1f5050b3adab4089a756` | `46,738.93` | `46,487.00` | `0 / 5` | `0 / 24` | `99% / 35.3 °C` | MATCH |
| Windows-only | `measured-1` | `task-f2c5053ac13b44458461` | `1,906.21` | `1,632.63` | `0 / 5` | `0 / 26` | `99% / 35.3 °C` | MATCH |
| Windows-only | `measured-2` | `task-d4980ba5dbcf4cfea5cf` | `2,038.52` | `1,752.15` | `0 / 5` | `0 / 22` | `99% / 35.3 °C` | MATCH |
| Windows-only | `measured-3` | `task-3033f5487ad5416c9725` | `3,837.14` | `3,574.38` | `0 / 5` | `0 / 23` | `99% / 35.3 °C` | MATCH |
| Distributed | `warmup-1` | `task-e0c002eb53cf424594f2` | `28,743.97` | `28,419.86` | `1 / 4` | `106 / 22` | `99% / 35.3 °C` | MATCH |
| Distributed | `measured-1` | `task-c0c573436d1f439793f3` | `20,980.16` | `20,627.89` | `1 / 4` | `203 / 20` | `99% / 35.3 °C` | MATCH |
| Distributed | `measured-2` | `task-d6d3dba6e2cb4eadbb96` | `1,741.56` | `1,488.54` | `2 / 3` | `363 / 25` | `99% / 35.3 °C` | MATCH |
| Distributed | `measured-3` | `task-6e99804965124ab183ce` | `1,901.41` | `1,561.55` | `2 / 3` | `303 / 14` | `99% / 35.3 °C` | MATCH |

### Summary Statistics (3 Measured Runs per Mode; Warm-Ups Excluded)

| Mode | Mean (ms) | Median (ms) | Min (ms) | Max (ms) | Stdev (ms) | Server Median (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Android-only | `2,208.52` | `2,300.55` | `2,003.81` | `2,321.20` | `177.58` | `2,046.29` |
| Windows-only | `2,593.96` | `2,038.52` | `1,906.21` | `3,837.14` | `1,078.66` | `1,752.15` |
| Distributed | `8,207.71` | `1,901.41` | `1,741.56` | `20,980.16` | `11,061.55` | `1,561.55` |

### Relative Speedup (Using Median End-to-End Elapsed Time)

- `distributed` vs `android`: **`1.21×`** (`2,300.55 / 1,901.41`)
- `distributed` vs `windows`: **`1.072×`** (`2,038.52 / 1,901.41`)
- `windows` vs `android`: **`1.129×`** (`2,300.55 / 2,038.52`)

### Honest Latency & Outlier Analysis

- Actual CPU compute per 5-chunk Sherlock task is tiny on both platforms: **`22–26 ms`** total on Windows (`4–7 ms`/unit) and **`501–733 ms`** total on Android (`100–203 ms`/unit).
- End-to-end wall time is therefore dominated by coordination, polling, HTTP round-trips, and host scheduling—not CPU execution.
- Multi-second tail spikes were observed on Windows-involved runs (`windows warmup-1` `46.7 s`, `distributed warmup-1` `28.7 s`, `distributed measured-1` `20.98 s`, `iris windows` `16.7 s`, `iris distributed` `18.3 s`). Inspecting `work_attempts` confirmed that actual unit compute remained `4–7 ms` during those spikes (e.g., `u0004` in `distributed warmup-1` reported `duration_ms=7` across a `23.19 s` `started_at → finished_at` span). Because the existing live coordinator PID `5236` was started without redirecting stdout access logs, whether those gaps came from transient Windows HTTP/coordinator overhead or loopback scheduling cannot be attributed definitively without a dedicated trace.
- **Do not claim general distributed acceleration from this workload.** While median distributed time (`1,901.41 ms`) edged out both single-device medians, **mean** distributed time (`8,207.71 ms`) was slower than both single-device means due to the `20.98 s` outlier.
- Android battery stayed at `99%` and temperature at `35.3 °C` (USB-powered) across all 12 Sherlock runs; `~20 KB` word-count is too short/light to measure meaningful battery discharge.

---

## 4. Phase F — Iris CSV Validation (`pocketcompute.text.wordcount@1.0.0`)

- **Dataset:** `iris.csv` (`4,551` bytes, `151` lines, `chunk_max_bytes=1200`, `4` units)
- **Dataset SHA-256:** `sha256:6f608b71a7317216319b4d27b4d9bc84e6abd734eda7872b71a458569e2656c0`
- **Reference Result SHA-256:** `sha256:02d0bff45d5a17dfda02a0df795249a286d1a111dfb640c23804585e281a29d3` (`1,500` tokens, `14` unique)

| Mode | Task ID | Elapsed (ms) | Server (ms) | Units (Android / Win) | Retries / Failed | Hash Match |
| --- | --- | ---: | ---: | --- | --- | --- |
| Android-only | `task-a51178ee8b954c81901a` | `1,642.97` | `1,439.00` | `4 / 0` | `0 / 0` | MATCH |
| Windows-only | `task-3798eeb72c9645fb95a4` | `16,685.43` | `16,502.42` | `0 / 4` | `0 / 0` | MATCH |
| Distributed | `task-f3a6c98900e642728ab7` | `18,340.61` | `18,187.50` | `4 / 0` | `0 / 0` | MATCH |

All three runs produced exact byte-for-byte matching output hashes against the independent reference. On the `distributed` run, Android claimed all 4 small units during a window when Windows did not claim any.

---

## 5. Automated Test & Quality Gate Results

- **Android (`.\gradlew.bat :app:testDebugUnitTest :app:assembleDebug`):** `BUILD SUCCESSFUL in 17s` (`124` JVM tests up-to-date, `0` failed).
- **Python (`compileall`, `pip check`, `git diff --check`):** All exit `0` (`No broken requirements found.`).
- **Full Python suite (`pytest -v`):** **`313 passed, 1 warning in 187.74s (0:03:07)`** (pre-existing `StarletteDeprecationWarning`).

---

## 6. Stage 5 Technical Assessment (Recommendation)

Now that both physical devices execute deterministically with verified cross-platform SHA-256 parity and zero idle HTTP `429`s, Stage 5 should prioritize **payload scale and transport efficiency** before building a complex ML scheduler:

1. **HTTP streaming binary transfer** for datasets and results (replacing inline JSON text payloads capped at `40 KiB`), with chunked SHA-256 integrity verification.
2. **Eliminate Windows poll/claim latency tail** (instrument coordinator-to-worker HTTP timing with access/perf logs and investigate the `16–46 s` Windows `started_at → finished_at` gaps observed here).
3. **Larger real datasets (`1–10 MB+`)** where compute + transfer actually outweigh fixed `~1.5–2 s` coordination overhead, so distributed speedup becomes genuinely meaningful.
4. **Practical CPU preprocessing & ML handlers** (e.g., CSV statistics/normalization, TF-IDF/bag-of-words matrix construction, batched NumPy/Kotlin CPU inference) registered strictly as versioned, allow-listed handlers with golden parity fixtures.
5. **Measured cost-aware scheduling** only *after* collecting per-device compute throughput and USB/LAN transfer bandwidth curves on larger payloads.
