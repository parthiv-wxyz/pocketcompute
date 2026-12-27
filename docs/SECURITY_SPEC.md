# PocketCompute Initial-Release Security Specification

Status: engineering specification and control inventory. Mandatory controls
listed below remain the target baseline; Stage 2 pairing & authentication
controls implemented today are explicitly noted inline. Controls for task
execution, bulk transfer, and LAN TLS remain future milestones.

## Threat model

The LAN is hostile even when local. Threats include rogue pairing requests,
compromised workers, LAN users, replayed credentials, tampered payloads, path
traversal, resource exhaustion, and secret leakage. USB ADB is a privileged
developer channel and is not application authentication.

The coordinator enforces task registration, authorization, integrity, limits,
and result acceptance. A worker is trusted only for its authenticated node
identity and cannot select handlers, paths, resource limits, or other nodes.

## Mandatory initial-release controls

### Pairing and claiming

- Android requests pairing with node identity and protocol version.
- Windows requires explicit coordinator-admin approval.
- The worker receives a temporary claim credential; only its hash is persisted.
- The credential is bound to request/node, expires, and is single-use.
- Approval never returns the worker bearer token to the admin response.
- Android claims its own session using its credential.
- Concurrent claims produce one session and one accepted claim.

Use established cryptography such as Python `secrets` for random tokens and a
standard cryptographic hash/HMAC comparison. Do not invent a protocol.

> **Implemented in Stage 2 & Foundation Hardening:** `POST /api/v1/pair/request`
> accepts an optional `capability_profile`; `POST /api/v1/pair/status` verifies
> `claim_token` via constant-time comparison (`tokens_match`) before disclosing
> status; `GET /api/v1/pair/requests` requires `X-Coordinator-Token` on the
> separate loopback-only admin listener and never returns `claim_token` or
> `token_hash`. Both coordinator and Android worker compute a deterministic
> 6-digit SAS `verification_code` (`NNN-NNN`, domain
> `pocketcompute-pair-sas-v1` over `request_id`, `node_id`,
> `coordinator_fingerprint_sha256`, and `token_hash`). Android displays and
> verifies the SAS locally (plus short fingerprint snippet) during
> `PAIRING_PENDING`; `POST /api/v1/pair/confirm` requires a constant-time
> matching `verification_code` when `approve=True` (`409
> verification_code_required` / `verification_code_mismatch`).
> `approve_pairing` persists capability profiles and revokes prior sessions
> (`revoked_reason = 'repaired'`), clearing any renewal grace window. Bounded
> in-memory rate limiters throttle pairing, challenge, admin auth, and general
> endpoints with HTTP `429` + `Retry-After`. The loopback-only `GET /admin`
> console runs on its dedicated admin listener (default `127.0.0.1:8001`, never
> exposed through `adb reverse`) with a per-request CSP nonce,
> `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
> `Cache-Control: no-store`, `Referrer-Policy: no-referrer`, an in-memory
> password input (no Web Storage, URL, or cookies), and strict `textContent`
> DOM rendering.

### Coordinator identity verification

- The coordinator persists an ECDSA P-256 (`secp256r1`, `SHA256withECDSA`)
  keypair (`coordinator_identity_p256.pem`, owner-only permissions) and exposes
  its X.509 SPKI DER public key and `sha256:<64 hex>` fingerprint on
  `GET /api/v1/handshake` and pairing responses.
- `POST /api/v1/auth/challenge` signs a client-supplied 32-byte random hex
  nonce with canonical domain separation
  (`pocketcompute-coord-challenge-v1\n{coordinator_id}\n{nonce}\n{issued_at_utc}`).
- Android verifies the signature, nonce echo, bounded clock skew (±300s), and
  constant-time pinned SPKI fingerprint before transmitting `Authorization: Bearer`
  credentials on **both** HTTP requests and every WebSocket connect/reconnect.
- On pinned-identity mismatch, Android refuses to send credentials, preserves
  stored credentials, and stops background auto-retries until user action.
  Existing paired devices without a stored pin enter a non-destructive
  `"Trust & Pin Coordinator"` confirmation flow rather than silent TOFU or
  credential wiping.
- Limitation: without TLS, challenge-response proves private-key possession at
  handshake time only; it does not encrypt traffic or defend against stream
  hijacking on an untrusted LAN. `docs/LAN_TLS_PROPOSAL.md` remains mandatory
  before non-loopback deployment.

### Listener isolation, input limits, and header hardening

- Coordinator binding is strictly loopback-only (`127.0.0.1`, `::1`,
  `localhost`); non-loopback bindings (`0.0.0.0`, `::`, LAN IPs) are rejected
  at config validation and startup script level.
- Worker (`127.0.0.1:8000`) and admin (`127.0.0.1:8001`) run as separate ASGI
  apps and Uvicorn listeners sharing one `CoordinatorRuntime`. Worker
  `/api/v1/handshake` advertises worker routes only; every admin route requires
  both loopback client IP and constant-time UTF-8 `admin_tokens_match` (safe
  against non-ASCII HTTP 500s, control chars, and oversized headers).
- Streaming ASGI `SecurityBoundaryMiddleware` enforces a strict `Host`
  allowlist, worker `Origin` rejection / admin exact same-origin validation,
  64 KiB pre-buffer HTTP body cap (`413 payload_too_large` for both
  `Content-Length` and chunked bodies), `X-Request-ID` sanitization, and
  security headers on all HTTP responses.
- Uvicorn transport sets `ws_max_size=65536`, `ws_max_queue=16`,
  `ws_per_message_deflate=False`, `server_header=False`, and bounded
  `limit_concurrency`. WebSocket bearer parsing is RFC 7235 case-insensitive
  with CRLF/control-char rejection and expanded forbidden query-param keys.

### Sessions

Use scoped bearer sessions with expiry, hash-at-rest storage, per-request
revocation checks, coordinator revocation, unpairing, and re-pairing rotation.
Never place tokens in URLs, logs, filenames, or error messages.

> **Implemented in Stage 2–3:** `GET /api/v1/sessions/me` and atomic
> `POST /api/v1/sessions/renew` (`revoked_reason = 'renewed'`, invalidates open
> WebSockets). Authentication distinguishes `invalid_authentication`,
> `session_expired`, `session_revoked`, and `access_revoked` (`401` HTTP /
> `4401` WS). `sessions.revoked_reason` tracks `'expired'`, `'revoked'`,
> `'renewed'`, and `'repaired'`. On `WS /api/v1/ws/worker/{node_id}`, tokens in
> URL query parameters are rejected before accept (`4401
> token_in_query_forbidden`), sessions are re-validated on every heartbeat,
> `message_id` duplicates are rejected (bounded 128-entry tracker), frames are
> capped at 64 KiB (`1009 message_too_large`), and messages are rate-limited
> (`1008 rate_limit_exceeded`). The Android client uses RFC 6455 with strict
> `Sec-WebSocket-Accept` verification (`MessageDigest.isEqual`) and never places
> tokens in URLs.

### LAN transport

TLS is mandatory before non-loopback LAN deployment. Use an established TLS
implementation and certificate fingerprint/public-key verification during
Android pairing. A LAN address or ADB forwarding connection is not proof of
identity. Plain HTTP may exist only as explicitly documented development mode.

Certificate enrollment and rotation require project-owner approval before
Android integration.

> **Current dev exception:** Stage 1–3 USB development uses plain HTTP/WS over
> `adb reverse` on loopback (`http://127.0.0.1:<port>`, `ws://127.0.0.1:<port>`)
> with **no TLS**. The Android clients (`WorkerPairingClient`,
> `WorkerWebSocketClient`) enforce loopback-only URLs and the coordinator
> restricts `/admin` and `/api/v1/connectivity/announce` to loopback client
> addresses. LAN TLS ([LAN_TLS_PROPOSAL.md](LAN_TLS_PROPOSAL.md)) is a design
> proposal only (not implemented) and remains mandatory prior to non-loopback
> deployment.

### Task and parameter authorization

Accept only registered task IDs and immutable versions. Validate parameters and
resource limits. Never deserialize or execute received Python, shell,
JavaScript, native code, `eval`, `exec`, arbitrary module paths, or serialized
callables. Handler selection is coordinator-controlled and allow-listed.

### Files and payloads

Use content-addressed SHA-256 objects and binary HTTP streaming. Validate object
size, hash, range, chunk index, content type, and ownership. Use generated
staging names and app-private directories. Reject path separators, drive
prefixes, traversal segments, and canonical-path escapes. Promote only after
full integrity verification. Bound memory, disk, queue, rate, and concurrency.
Treat decompression and image parsing as hostile operations with resource caps.

### Android storage and shutdown

Store claim/session credentials in Android app-private storage with Android
Keystore-backed protection where available. Keep staging and caches private.
Delete claim credentials after successful claim, clear temporary files after
success/failure/cancellation, and revoke local sessions on sign-out/unpair.
Cancellation must stop handlers safely and never promote partial results.

> **Implemented in Stage 2:** `AndroidKeystoreCredentialStore` encrypts worker
> credentials with an `AndroidKeyStore` `AES/GCM/NoPadding` 256-bit key
> (`setRandomizedEncryptionRequired(true)`, 12-byte GCM IV in `MODE_PRIVATE`
> SharedPreferences). Worker identity uses a `SecureRandom`-generated `node_id`
> (`android-<32 hex>`) — never MAC, IMEI, or `ANDROID_ID`. `claim_token` is
> deleted immediately upon successful claim. Secret-bearing Kotlin models
> redact `toString()`, and `CancellationException` is always propagated.

### Logging

Logs may contain request, node, task, transfer IDs, sizes, durations, status,
and failure categories. Logs must not contain admin tokens, claim credentials,
bearer tokens, private keys, raw sensitive payloads, or full authorization
headers. Redact exception fields that may carry request data.

## Attack scenarios and mitigations

| Attack | Mitigation |
|---|---|
| Rogue LAN pairing | Explicit admin approval plus worker claim |
| Admin endpoint abuse | Separate coordinator authentication |
| Claim replay | Hash, expiry, binding, atomic single-use state |
| Old session after reinstall | Expiry, revocation, unpair, rotation |
| Cross-node access | Session subject and path-node ownership check |
| Malicious task payload | Registered handler allow-list and schemas |
| Path traversal | Hash-derived paths, generated names, canonical checks |
| Corrupt file | Per-chunk and whole-object SHA-256 |
| Resource exhaustion | Size quotas, bounded streams, rate/concurrency limits |
| Duplicate result | Attempt IDs and atomic idempotent acceptance |
| ADB misuse | USB debugging approval plus application pairing |
| Secret logging | Structured redaction and header filtering |

## Later enhancements

Certificate rotation UX, Windows OS-backed secret storage, persistent rate-limit
counters, malware scanning/sandboxing, signed audit logs, and Android hardware
attestation are later enhancements requiring review.

## Security acceptance criteria

- Workers never receive or need the coordinator admin token.
- No session exists without explicit approval and valid worker claim.
- Wrong, expired, replayed, revoked, and cross-node credentials are rejected.
- All remote execution uses registered handlers only.
- Paths, hashes, sizes, ranges, quotas, and resources are validated.
- TLS and the development-only HTTP exception are documented before LAN use.
- Secrets are absent from logs, URLs, errors, and persisted plaintext fields.
- Disconnect, cancellation, timeout, and shutdown paths clean resources.
