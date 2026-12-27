# PocketCompute Agent Instructions

This file is the practical guide for AI coding agents working in PocketCompute.
The detailed product source of truth is
`POCKETCOMPUTE_AI_PROJECT_MEMORY.md`; current implementation status is in
`PROGRESS.md`; lasting decisions are in `DECISIONS.md`.

## Project overview

PocketCompute is a local-first heterogeneous computing platform. A Windows PC
acts as coordinator and local worker; an Android device is a secondary native
worker. The system distributes compatible independent work units, profiles
capabilities, measures transfer/compute cost, executes registered handlers, and
validates and aggregates results. Initial execution is CPU-first and uses
task-level parallelism. Privacy, correctness, and measurable performance take
priority over claiming that offloading is always faster.

## Approved technology decisions

Use the existing decisions unless the project owner explicitly approves a
change:

- Python 3.15.2 for the coordinator and Python workers.
- FastAPI, Uvicorn, Pydantic v2, and SQLite.
- Versioned HTTP/WebSocket protocol; HTTP streaming for binary data.
- React + TypeScript and Tauri 2 for the Windows desktop application.
  Preferred desktop direction (ADR-010, planned): Rust for native Windows
  integration, system monitoring, USB/ADB, bounded-memory transfer
  infrastructure, and process lifecycle; Vite, Tailwind CSS, Zustand, and
  uPlot (lightweight telemetry charting option) for the frontend. Keep Python
  as the authoritative scheduler, avoid duplicating Rust/Python functionality,
  do not move ML execution into the frontend, and keep the coordinator
  independently managed initially.
- Kotlin + Jetpack Compose for the Android worker.
- Initial Android workload execution is CPU-only. GPU acceleration is future
  scope and must use a separate optional backend; OpenGL ES UI support is not
  evidence of GPU compute capability.
- Free and open-source tools only; no paid APIs, subscriptions, or proprietary
  cloud dependencies.

Do not silently upgrade or replace runtimes, frameworks, or dependencies.

## Architecture rules

- Keep `shared/protocol/` platform-neutral and versioned.
- Preserve the coordinator-worker separation and transport abstraction.
- Allow only registered, versioned task handlers with validated parameters.
- Never execute arbitrary remote shell, Python, JavaScript, native code,
  `eval`, `exec`, module paths, or serialized callables.
- Require explicit device pairing and authenticated sessions; LAN presence or
  ADB forwarding is not trust.
- Use capability-based eligibility. Unknown compatibility is not eligibility.
- Keep initial scheduling deterministic, explainable, rule-based, and informed
  by measured compute, transfer, queue, memory, battery, and thermal costs.
- Stream binary data over HTTP, use content hashes and integrity verification,
  and keep control messages separate from payloads.
- Respect memory, storage, concurrency, battery, thermal, timeout, and
  cancellation limits.
- Keep Android execution interfaces extensible for future CPU and GPU backends,
  but do not add GPU compute dependencies or implementations without explicit
  project-owner approval.

## Required workflow

1. Read the project memory, current progress, decisions, README, and relevant
   development specifications.
2. Inspect `git status`, recent commits, the directory structure, source,
   dependencies, and tests before editing.
3. Preserve existing user changes and working architecture. Make focused,
   incremental changes; avoid rewrites and unrelated placeholders.
4. Add meaningful tests for new behavior and use isolated temporary data in
   tests.
5. Run relevant verification, normally:

   ```powershell
   .\.venv\Scripts\python.exe -m pytest -v
   .\.venv\Scripts\python.exe -m compileall -q shared services tests
   .\.venv\Scripts\python.exe -m pip check
   git diff --check
   ```

6. Inspect the complete diff and working-tree status before reporting.
7. Update documentation when implementation status, architecture, limitations,
   dependencies, or test evidence changes.
8. Never claim planned, mocked, assumed, or untested behavior is implemented.
   Report failures, warnings, compatibility assumptions, and limitations.

## Git and collaboration rules

- Never commit, push, reset, discard, or overwrite user changes without
  explicit approval.
- Inspect Git status before and after work. Preserve the `main` branch as the
  integration source of truth.
- Use descriptive commit messages only after approval is granted.
- Codex is the primary implementation owner and final integration/verifier.
- Antigravity is an independent reviewer and may handle isolated tasks only
  when explicitly assigned; review its findings before integration.
- Claude is a strategic technical advisor; review recommendations against the
  source and tests before implementation.
- Avoid simultaneous edits to the same files and do not silently restructure
  another assistant's implementation.

## Milestone discipline

Follow `PROGRESS.md`. Distinguish completed, in-progress, planned, blocked, and
unverified work. Do not start a future milestone without project-owner approval.
The initial release targets Windows and Android only; do not implement Linux,
macOS, iOS, server, VM, container, or edge clients without an explicit scope
change.

## CI and repository policy

The initial GitHub Actions workflow validates the existing Python coordinator
and shared protocol with Python 3.15.2, runtime requirements, test-only
`pytest`/`httpx`, pytest, compileall, and pip check. It has read-only contents
permission and no deployment, publishing, secret, or auto-commit steps.

Future CI may add Android Gradle tests, Windows Tauri builds, TypeScript checks,
protocol contract tests, coordinator-worker integration tests, and benchmarks.
Those are not part of the initial workflow.

Recommended GitHub branch protection, subject to repository-owner approval:
require pull requests for `main`, require the CI check before merging, prevent
direct pushes where appropriate, and require review before merge. Do not change
GitHub repository settings or branch protection rules without explicit owner
approval.
