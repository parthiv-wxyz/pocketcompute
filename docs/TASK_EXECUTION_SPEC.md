# PocketCompute Task Execution Specification

Status: engineering specification for review. This defines the future
execution layer; it is not evidence that scheduling or task execution exists.

## Scope

The initial layer supports registered, deterministic, CPU-first, task-level
parallelism. It does not split arbitrary programs, execute remote shell/Python
payloads, split model layers, synchronize gradients, or claim exactly-once
physical execution.

The guarantee is at-least-once physical execution with exactly-once result
acceptance. A worker may execute a unit more than once; an atomic idempotency
commit accepts at most one valid result.

## Task registration

Tasks are coordinator-side allow-listed registrations. `task_id` and immutable
SemVer `task_version` identify a registration. A new version is required for
changes.

Required fields:

| Field | Requirement |
|---|---|
| `task_id` | Stable project identifier |
| `task_version` | Immutable SemVer |
| `handler_id` | Registered handler name, never source code |
| `input_schema` / `output_schema` | Versioned logical input/output schemas |
| `requirements` | OS, architecture, runtime, memory, CPU, capabilities |
| `split_policy` | Whether independent units can be formed |
| `aggregation_policy` | Registered deterministic merge rule |
| `limits` | Size, timeout, memory, retry, concurrency limits |

Task messages carry identifiers and validated parameters only. They never carry
Python source, shell text, arbitrary module paths, or serialized callables.

## Work-unit contract

Each unit has a job-scoped `work_unit_id`, immutable `input_manifest_hash`,
registered task/version, validated parameters, and ordered content-addressed
input references. Replacing an input creates a new hash and unit.

```json
{
  "job_id": "job-01J...",
  "work_unit_id": "wu-000042",
  "task_id": "pocketcompute.text.normalize",
  "task_version": "1.0.0",
  "input_manifest_hash": "sha256:...",
  "inputs": [{"name": "records.jsonl", "sha256": "sha256:...", "size_bytes": 18342}],
  "parameters": {"unicode_normalization": "NFKC"}
}
```

Eligibility evaluates exact task/version, protocol and handler compatibility,
OS/architecture, runtime capabilities, available memory, worker status,
battery/thermal policy, measured transfer cost, and queue capacity. Outcomes
are `eligible`, `ineligible`, or `unknown`; unknown is not eligible.

## State machine

```text
CREATED -> READY -> LEASED -> VERIFYING -> ACCEPTED -> AGGREGATED
             ^       |            |
             |       +---------->FAILED --retry--> READY
             |       |
             +-- EXPIRED --retry-+

READY or LEASED --cancel--> CANCELLED
```

`EXPIRED` is transitional. Terminal states are `AGGREGATED`, `FAILED`, and
`CANCELLED`; `ACCEPTED` is terminal for result acceptance but precedes merge.

## Leases, attempts, and retries

Every assignment creates a unique `attempt_id`, lease owner, `leased_at`,
`lease_expires_at`, and attempt number. Renewal is allowed only for the
authenticated owner and assigned unit. Retry policy defines maximum attempts,
bounded backoff, retryable error codes, and safe-retry behavior. Each retry gets
a new attempt ID.

Result acceptance atomically verifies job/task version, unit/attempt/manifest
IDs, object integrity, output schema, cancellation state, and absence of an
earlier accepted result. A unique constraint on `work_unit_id` prevents a second
acceptance. This is not exactly-once physical execution.

## Example registration and result

```json
{
  "task_id": "pocketcompute.text.normalize",
  "task_version": "1.0.0",
  "handler_id": "builtin.text.normalize",
  "input_schema": "pocketcompute.text.records.v1",
  "output_schema": "pocketcompute.text.normalized.v1",
  "requirements": {"os": ["windows", "android"], "architecture": ["x86_64", "arm64"], "memory_bytes": 268435456},
  "split_policy": {"kind": "record_batch", "independent": true},
  "aggregation_policy": {"kind": "ordered_concatenation", "key": "record_index"},
  "limits": {"max_unit_input_bytes": 10485760, "timeout_seconds": 120, "max_attempts": 3}
}
```

```json
{
  "job_id": "job-01J...",
  "work_unit_id": "wu-000042",
  "attempt_id": "attempt-01J...",
  "input_manifest_hash": "sha256:...",
  "status": "completed",
  "output": {"sha256": "sha256:...", "size_bytes": 9200, "content_type": "application/json"},
  "metrics": {"compute_ms": 318, "peak_memory_bytes": 73400320}
}
```

## Cancellation, checkpointing, and fallback

Cancellation marks the unit cancelled, sends a typed cancel message, stops
accepting progress/results for that attempt, invalidates the lease after a
grace period, and removes temporary output. Checkpoints are optional,
task-specific, immutable, content-addressed, schema-versioned, and tied to an
attempt. Resume only from a validated checkpoint; otherwise return to `READY`.

The Windows coordinator may execute locally when no eligible remote worker
exists, offloading is not beneficial, or retry policy permits fallback. Local
execution uses the same handler allow-list, validation, idempotency, and metrics.

## Preliminary scheduling recommendation

Use pull-based scheduling initially: an eligible worker requests work, and the
coordinator assigns the highest-priority ready unit only when the worker has
capacity. The rule-based decision compares measured device-specific compute time
with estimated upload, remote compute, result download, queue, and coordination
time. It also considers queue length, available memory, battery/charging state,
thermal restrictions, current load, and resource budget. If remote total cost is
not lower for the selected objective, keep the unit local. Every assignment
exposes its inputs and decision reason for diagnostics; no learned scheduler is
required in the first version.

## Errors and acceptance criteria

Unknown task/version, unknown eligibility, missing input, hash mismatch, lease
expiry, invalid output, duplicate result, cancellation race, and coordinator
restart must have deterministic states and retry behavior. Partial input must
never reach a handler.

Acceptance requires tests proving registered-handler enforcement, compatibility
decisions, atomic lease renewal/expiry, distinct retry IDs, one accepted result
for duplicate execution, schema/hash validation, deterministic cancellation,
restart recovery, local fallback, and absence of arbitrary code execution.
