# PocketCompute LAN TLS Design Proposal

> **Status: PROPOSAL ONLY — NOT IMPLEMENTED.**
> Stage 3 operates exclusively over local USB loopback (`adb reverse` to
> `http://127.0.0.1:<port>` and `ws://127.0.0.1:<port>`) with **no TLS**.
> This document defines the proposed future transport-security architecture for
> non-loopback LAN deployments. It requires explicit project-owner approval and
> a separate implementation milestone before any TLS code or dependencies are
> added.

## Goals and Constraints

- Provide confidentiality, integrity, and server authentication for PC–Android
  communication over untrusted local Wi-Fi / LAN networks.
- Use free, open-source, standard cryptographic primitives only (no paid CAs,
  cloud PKI, or proprietary dependencies).
- Never rely on Trust-On-First-Use (TOFU) over a hostile LAN.
- Never downgrade silently from TLS (`https://` / `wss://`) to plaintext HTTP
  (`http://` / `ws://`) on a non-loopback interface.
- Keep the existing loopback USB development transport isolated and explicitly
  gated.

## 1. TLS Certificate Generation and Trust

- **Key type:** Coordinator generates an **ECDSA P-256** (secp256r1) key pair
  using a standard TLS/crypto library (e.g., `cryptography` / OpenSSL).
- **Certificate structure:** Either:
  1. A coordinator-local root CA + short-lived leaf server certificate, or
  2. A pinned self-signed leaf certificate (simpler for single-coordinator v1;
     root CA preferred if multiple endpoints/services are introduced later).
- **Subject Alternative Names (SANs):** Leaf certificate includes the
  coordinator's configured LAN IP(s) and/or local hostname (e.g., `IP:192.168.x.x`,
  `DNS:<hostname>.local`). Certificates without matching SANs are rejected.
- **Validity window:** Bounded lifetime (e.g., 90–365 days for leaf certs) with
  automated expiry warnings before expiration.
- **Private key storage:** Coordinator private key stored outside the repository
  in an app-private directory with restrictive OS permissions (ACL restricted to
  the current Windows user). Future hardening may integrate Windows DPAPI /
  Certificate Store.
- **TLS protocol floor:** **TLS 1.3** preferred, minimum **TLS 1.2** with modern
  AEAD cipher suites only. Disable SSLv3/TLS 1.0/1.1, compression, and
  renegotiation.
- **No paid CA required:** Trust is established explicitly during device
  enrollment rather than via public WebPKI roots.

## 2. Android Certificate Validation and SPKI Fingerprint Enrollment

- **Out-of-band fingerprint enrollment:** During initial LAN pairing, the
  Windows coordinator displays a **SHA-256 Subject Public Key Info (SPKI)
  fingerprint** (encoded as hex/Base32 or inside a QR code) alongside the
  coordinator's LAN address and port.
  - QR payload (future): `{ "host": "...", "port": 8443, "spki_sha256": "...",
    "coordinator_id": "...", "pairing_nonce": "..." }`.
  - Manual fallback: User compares and confirms the short SAS/fingerprint string
    on both screens before enrolling.
- **Never TOFU on hostile LAN:** The Android worker must **never** accept an
  unverified certificate on first connection and silently pin it without
  explicit out-of-band verification.
- **Strict verification on every connection:**
  - Verify standard certificate validity window (`notBefore` / `notAfter`) and
    basic constraints/key usage.
  - Verify the server certificate's **SHA-256 SPKI fingerprint** using
    constant-time comparison against the enrolled pin stored in
    `AndroidKeystoreCredentialStore`.
  - Verify SAN/hostname or IP matches the configured coordinator endpoint (no
    wildcard bypass, no disabled hostname verifier).
  - Never install a permissive `TrustManager` or `HostnameVerifier` that returns
    `true` unconditionally.

## 3. Device Identity and Session Binding

- The Android worker retains its `AndroidKeyStore`-backed AES/GCM credential
  store and `SecureRandom` `node_id` (`android-<32 hex>`). MAC address, IMEI,
  and `ANDROID_ID` are never used as trust identity.
- All REST and WebSocket traffic over LAN uses the pinned TLS channel. Bearer
  session tokens are sent solely in the `Authorization: Bearer <token>` header
  (never in query strings or URLs).
- Each stored worker session is bound to the enrolled coordinator's
  `coordinator_id` and `spki_sha256` pin. A token issued by Coordinator A must
  never be sent over a connection pinned to Coordinator B.
- **Future optional mTLS:** A later hardening phase may add per-worker
  `AndroidKeyStore` ECDSA client certificates signed by the coordinator CA to
  cryptographically bind bearer sessions to the device's non-exportable hardware
  key at the TLS layer.

## 4. Secure Pairing Over LAN

- Pairing requests (`POST /api/v1/pair/request`), status checks
  (`POST /api/v1/pair/status`), and claim exchanges (`POST /api/v1/pair/claim`)
  occur **only after** the Android worker has verified the coordinator's pinned
  TLS certificate.
- Pairing retains all existing Stage 2 controls:
  - Short pairing TTL (`pairing_ttl_seconds`, default 300s).
  - Explicit admin approval in the coordinator UI (never auto-approve).
  - Separate IP and `node_id` sliding-window rate limiting (`429` +
    `Retry-After`).
  - Constant-time `claim_token` verification and atomic single-use claiming.
  - Immediate deletion of `claim_token` on Android after claim.
- Optional LAN discovery (e.g., mDNS) may only *hint* a candidate address; it
  never grants trust or bypasses SPKI verification and explicit pairing.

## 5. Certificate Rotation and Revocation

- **Planned rotation (dual-pin grace window):**
  1. Coordinator generates a new key pair/certificate while continuing to serve
     the current certificate (or presenting both `current_spki_sha256` and
     `next_spki_sha256`).
  2. Over the already-authenticated, pinned TLS channel, the coordinator sends a
     signed rotation notice (authenticated by the existing key or explicit user
     confirmation).
  3. Android stores `next_spki_sha256` alongside `current_spki_sha256` during the
     bounded grace window.
  4. Once cut over, old certificates expire/retire and the old pin is removed.
- **Compromise / unscheduled rotation:**
  - Treat an unexpected fingerprint mismatch as a hard security failure.
  - Require explicit user **re-enrollment** out-of-band (never prompt a one-tap
    "trust anyway" bypass without displaying the new fingerprint and warning).
- **Device unpairing:**
  - Unpairing on Windows revokes all active sessions, invalidates any open
    WebSocket (`4001`/`4401`), and removes node state.
  - Clearing pairing on Android deletes `access_token`, `claim_token`, session
    metadata, and the pinned coordinator SPKI fingerprint.

## 6. Threat Model and Failure Handling

| Threat | Proposed Mitigation |
|---|---|
| Active MITM on Wi-Fi | Mandatory TLS 1.2+/1.3 + out-of-band SHA-256 SPKI pin verification |
| Rogue coordinator on LAN | Reject any server whose SPKI fingerprint does not match the enrolled pin |
| Expired certificate | Reject connection with explicit expiry error; require rotation/re-enrollment |
| Hostname / IP mismatch | Enforce SAN validation matching configured endpoint |
| SSL-stripping / downgrade | Hard prohibition against plaintext `http://` / `ws://` on non-loopback hosts |
| Stolen bearer token replay | Token bound to pinned coordinator + expiry + rotation + revocation + future optional mTLS |
| Token leakage in URLs/logs | Header-only auth (`Authorization: Bearer`), query-param rejection (`4401`), redacted logging |
| Rate/DoS exhaustion on LAN | Bounded IP/node rate limiters, payload caps, idle timeouts, connection limits |

### Non-Negotiable Failure Rules

1. **Fail closed:** On TLS handshake error, expired cert, SAN mismatch, or pin
   mismatch, abort the connection immediately without transmitting any token,
   `claim_token`, or capability payload.
2. **No silent fallback:** Never fall back from `https://` to `http://` or from
   `wss://` to `ws://` on non-loopback addresses.
3. **Clear diagnostics without leaking secrets:** Surface actionable categories
   (`TLS_PIN_MISMATCH`, `TLS_CERT_EXPIRED`, `TLS_HOST_MISMATCH`,
   `TLS_HANDSHAKE_FAILED`) to the UI without logging credentials or raw
   authorization headers.

## Approval Checklist Before Implementation

- [ ] Project owner approves CA + leaf vs. self-signed pinned leaf strategy.
- [ ] Approve TLS dependency selection (e.g., `cryptography` compatibility with
      Python 3.15.2) and zero-cost packaging.
- [ ] Approve QR / manual fingerprint enrollment UX for Tauri desktop + Android
      Compose UIs.
- [ ] Approve certificate lifetime and rotation grace period defaults.
- [ ] Confirm Stage 1–2 loopback HTTP exception remains scoped strictly to
      `127.0.0.1` / `localhost` USB development.
