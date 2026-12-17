# PocketCompute Data Transfer Specification

Status: engineering specification for review. Binary transfer is not implemented
by the current Milestone 1 source.

## Transport separation

WebSocket carries authenticated control/status envelopes only. Binary payloads
use authenticated HTTP streaming. Large objects must never be Base64-encoded in
JSON.

- `HEAD /api/v1/blobs/{sha256}` checks content-addressed cache presence.
- `GET`/`PUT /api/v1/blobs/{sha256}` stream complete objects.
- `POST /api/v1/transfers` creates a resumable transfer.
- `PUT /api/v1/transfers/{transfer_id}/chunks/{index}` sends one chunk.

Wi-Fi LAN and USB ADB forwarding use the same protocol and authorization; only
the endpoint address changes. USB may use `adb reverse tcp:<port> tcp:<port>`.

## Content-addressed objects

Every object uses lowercase SHA-256 in the form `sha256:<64 hex digits>`.
Metadata contains hash, byte length, content type, optional compression, job,
work-unit and attempt references, creator/receiver nodes, timestamps, and
retention class. Object paths derive only from validated hashes; filenames are
metadata and never filesystem paths.

## Initial limits

These are proposed defaults and require measurement:

| Limit | Initial policy |
|---|---|
| Maximum object | 512 MiB unless a registered task explicitly permits more |
| Maximum chunk | 4 MiB |
| Concurrent transfers per worker | 2 |
| Coordinator-wide transfers | 4 |
| Idle timeout | 30 seconds |
| Attempt timeout | 10 minutes, task-specific |
| Retries | 3 with bounded exponential backoff |
| Staging reserve | At least 2x incoming object or configured reserve |

Reject over-limit requests before allocating large buffers. Stream through
bounded buffers with backpressure and temporary files.

## Upload flow

1. Authenticated worker declares direction, hash, size, content type, and
   purpose.
2. Coordinator validates authorization, size, disk reserve, and cache presence.
3. Existing verified objects return `already_present`.
4. Otherwise coordinator returns transfer ID, chunk size, expiry, and resumable
   progress.
5. Worker uploads chunks with index, offset, length, and per-chunk hash.
6. Coordinator rejects conflicting bytes, accepts idempotent repeats, and
   verifies final size and whole-object SHA-256.
7. Only then is the staging file atomically promoted.

```http
POST /api/v1/transfers
Authorization: Bearer <worker-session>
Content-Type: application/json

{"direction":"upload","sha256":"sha256:...","size_bytes":18342,"content_type":"application/jsonl"}
```

```json
{"transfer_id":"tr-01J...","chunk_size_bytes":4194304,"status":"uploading","expires_at":"2026-12-17T12:00:00Z"}
```

## Download flow

The worker checks `HEAD`, requests an object grant when absent, receives bounded
HTTP/range streams, writes to app-private temporary storage, verifies the full
hash, and atomically renames the object into its cache. Execution cannot begin
from a partial file.

## State and failure interaction

Transfer states are `CREATED`, `ACTIVE`, `VERIFYING`, `COMPLETE`, `FAILED`,
`EXPIRED`, and `CANCELLED`. Records include transfer ID, object hash/size,
sender/receiver, job/work-unit/attempt, chunks, timestamps, retries, and error.

On retryable transfer failure, the coordinator resumes verified chunks or issues
a new transfer within the work-unit lease. On lease expiry it cancels staging
and returns the unit to the execution retry policy. Partial objects are never
promoted or passed to a handler.

## Security and cleanup

Require a paired-node session and authorize every object against node, job,
unit, attempt, direction, and hash. Validate hashes, sizes, ranges, chunk
indexes, content types, quotas, and disk reserve. Use generated staging names
outside served paths, atomic promotion, bounded cleanup of orphan/expired
staging, and no token or sensitive payload logging.

## Acceptance criteria

Binary uploads/downloads use no Base64; repeated chunks are idempotent and
conflicting chunks fail; interrupted transfers resume only from verified chunks;
hash/size checks precede promotion and execution; unauthorized nodes cannot
read/write objects; disk, cleanup, and concurrency limits are tested; Wi-Fi and
ADB use identical behavior; and transfer failures deterministically affect
leases and retries.
