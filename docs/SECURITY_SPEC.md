# PocketCompute Initial-Release Security Specification

Status: engineering specification for review. It defines mandatory controls
for the Windows coordinator and Android worker; it does not claim all controls
are implemented today.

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

### Sessions

Use scoped bearer sessions with expiry, hash-at-rest storage, per-request
revocation checks, coordinator revocation, unpairing, and re-pairing rotation.
Never place tokens in URLs, logs, filenames, or error messages.

### LAN transport

TLS is mandatory before non-loopback LAN deployment. Use an established TLS
implementation and certificate fingerprint/public-key verification during
Android pairing. A LAN address or ADB forwarding connection is not proof of
identity. Plain HTTP may exist only as explicitly documented development mode.

Certificate enrollment and rotation require project-owner approval before
Android integration.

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
