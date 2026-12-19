# Milestone 1 Review and Milestone 1.5 Preparation

Review date: 2026-12-17. This is a read-only engineering review of the
existing source and tests. The companion specifications define future work and
are not implementation claims.

## Inspected

- `services/coordinator/`: routes, configuration, SQLite repository, security,
  and Uvicorn entry point.
- `shared/protocol/`: Pydantic v2 models and typed WebSocket messages.
- `tests/`: pairing, lifecycle, SQLite, and WebSocket tests.
- `DECISIONS.md`, `PROGRESS.md`, `README.md`, `PROJECT_MEMORY.md`,
  `POCKETCOMPUTE_AI_PROJECT_MEMORY.md`, and `docs/development.md`.
- Git status, recent commits, working-tree diff, and the Python 3.15.2 `.venv`.

## Verified functionality

The source and tests verify health/handshake, strict Pydantic validation,
worker-side one-time credential claiming, hashed expiring claims, session
expiration/revocation, unpairing/re-pairing, SQLite commit/rollback/close,
WAL, threadpool-safe synchronous HTTP database routes, typed WebSocket
connection/heartbeat/error messages, idle/disconnect status updates, node
ownership checks, active-pairing cleanup/limits, and temporary database tests.

## Test evidence

Command:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Result: **34 passed** with one non-failing `StarletteDeprecationWarning` because
the installed Starlette `TestClient` expects the `httpx2` compatibility path.
HTTP tests use `httpx.AsyncClient` with ASGI transport; WebSocket tests use
`TestClient` because an in-process WebSocket client is required.

## Findings

### Secure pairing and worker claim — Fixed

`app.py::pair_request`, `pair_confirm`, and `pair_claim` separate admin
approval from worker credential claiming. Approval does not return a bearer
token. `db.py::claim_pairing` makes claim consumption and session creation
atomic.

### Session lifecycle and re-pairing — Fixed

Session expiration, revocation, unpairing, and prior-session rotation are
implemented and covered by tests.

### SQLite lifecycle and blocking calls — Fixed

`Database.connection` explicitly commits/rolls back and closes in `finally`.
HTTP database routes are synchronous FastAPI handlers; WebSocket database calls
use `asyncio.to_thread`.

### N+1 listing and WAL — Fixed

Node listing joins profile timestamps and initialization enables WAL.

### Protocol compatibility and typed WebSockets — Fixed for current scope

SemVer-shaped versions and major compatibility checks are present. Typed
connection/heartbeat infrastructure, idle timeout, and disconnect handling are
tested. Task messages remain future work by design.

### Pairing limits and cleanup — Fixed

Expired active requests are cleaned, active requests are bounded, and a partial
unique index protects against concurrent duplicate requests per node.

### Import-time database creation — Fixed

The module exposes `create_app`; the entry point uses Uvicorn factory mode.

### Admin-token usability — Fixed

`POCKETCOMPUTE_ADMIN_TOKEN` and `POCKETCOMPUTE_ADMIN_TOKEN_FILE` are supported,
startup fails clearly without either one, and the default bind is
`127.0.0.1:8000`; LAN host/port selection is explicit.

### Final hardening lifecycle findings — Fixed

Active WebSocket connections are tracked by node, session, and unique
connection ID. Re-pairing, revocation, and unpairing invalidate the current
connection, while stale disconnects cannot overwrite replacement status.
Unknown-node unpairing is a transactional 404 with no unrelated state change.
Expired-session cleanup writes are throttled, while expired sessions are still
rejected immediately.

### LAN TLS and certificate verification — Not implemented

The current source does not implement LAN TLS or Android certificate-fingerprint
verification. These are specified in `SECURITY_SPEC.md` and block advertising
non-loopback LAN security.

### Task execution and binary transfer — Not implemented by design

No scheduler, registered task execution, work-unit leasing, object transfer, or
result aggregation exists yet. These are specified in the two Milestone 1.5
documents and must not be treated as current functionality.

## Conflicts and limitations

1. The WebSocket test path emits one known Starlette/httpx deprecation warning.
2. TLS, certificate enrollment, Android secure storage, and transfer
   authentication are specified but not implemented.
3. Task execution and result acceptance are not wired to the API.
4. Physical Android, Wi-Fi, and USB ADB behavior remains unverified.

## Recommended implementation order

1. Approve the TLS/fingerprint enrollment design.
2. Implement the registered task manifest and work-unit state machine.
3. Implement authenticated content-addressed transfer and lease interaction.
4. Add measured, explainable pull-based scheduling with local fallback.
5. Implement Android pairing/claim/session storage.
6. Test the complete vertical slice on physical hardware over Wi-Fi and ADB.

## Tests required before Milestone 2

- Task registration, schemas, eligibility, leases, retries, duplicate results.
- Transfer chunking, resume, integrity, quotas, cleanup, authorization.
- TLS enrollment and fingerprint mismatch handling.
- Android private credential storage and sign-out/unpair cleanup.
- Scheduler transfer/compute decisions and local fallback.
- Coordinator restart recovery and stale lease handling.
- Real Windows-to-Android end-to-end execution and aggregation.

## Decisions requiring owner approval

- Which free TLS provisioning and fingerprint enrollment workflow should be
  used?
- What object size, cache, concurrency, and lease defaults should measurements
  establish on the target laptop and phone?
- Should the first registered handler be text preprocessing or CV preprocessing?
