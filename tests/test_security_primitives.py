"""Focused tests for Phase 2A security primitives, config, models, and admin UI."""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from services.coordinator.admin_ui import admin_csp, render_admin_html
from services.coordinator.config import CoordinatorConfig, validate_loopback_host
from services.coordinator.identity import (
    SIGNATURE_ALGORITHM,
    CoordinatorIdentity,
    compute_spki_fingerprint_sha256,
    generate_nonce,
    is_valid_nonce,
    verify_challenge_signature,
)
from services.coordinator.security import (
    admin_tokens_match,
    derive_pairing_verification_code,
    parse_bearer_token,
    tokens_match,
    validate_idempotency_key,
    validate_request_id,
)
from shared.protocol.models import (
    MAX_MEMORY_BYTES,
    MAX_STORAGE_BYTES,
    CapabilityProfile,
    CoordinatorChallengeRequest,
    CoordinatorChallengeResponse,
    HandshakeResponse,
    NodeIdentity,
    PairClaimRequest,
    PairConfirmRequest,
    PairRequestResponse,
    PairStatusRequest,
    PairStatusResponse,
    PendingPairingSummary,
)

ADMIN_TOKEN = "x" * 32


def test_identity_load_or_create_persists_and_signs(tmp_path: Path) -> None:
    key_path = tmp_path / "keys" / "coordinator_identity_p256.pem"
    first = CoordinatorIdentity.load_or_create(key_path)
    assert key_path.exists()
    assert "\n" not in first.public_key_spki_b64
    spki_der = base64.b64decode(first.public_key_spki_b64, validate=True)
    assert first.fingerprint_sha256 == compute_spki_fingerprint_sha256(spki_der)
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", first.fingerprint_sha256)

    second = CoordinatorIdentity.load_or_create(key_path)
    assert second.public_key_spki_b64 == first.public_key_spki_b64
    assert second.fingerprint_sha256 == first.fingerprint_sha256

    nonce = generate_nonce()
    assert is_valid_nonce(nonce)
    issued_at = "2026-12-27T15:00:00.000000+00:00"
    sig = first.sign_challenge("windows-coordinator", nonce, issued_at)
    assert verify_challenge_signature(first.public_key_spki_b64, "windows-coordinator", nonce, issued_at, sig)
    assert not verify_challenge_signature(first.public_key_spki_b64, "other-coordinator", nonce, issued_at, sig)
    assert not verify_challenge_signature(first.public_key_spki_b64, "windows-coordinator", generate_nonce(), issued_at, sig)
    assert not verify_challenge_signature(first.public_key_spki_b64, "windows-coordinator", nonce, "2026-12-27T15:00:01.000000+00:00", sig)
    other = CoordinatorIdentity.generate()
    assert not verify_challenge_signature(other.public_key_spki_b64, "windows-coordinator", nonce, issued_at, sig)


def test_identity_corrupt_key_fails_loudly_without_overwriting(tmp_path: Path) -> None:
    key_path = tmp_path / "coordinator_identity_p256.pem"
    key_path.write_bytes(b"not a valid pem")
    with pytest.raises(ValueError, match="corrupt or unsupported"):
        CoordinatorIdentity.load_or_create(key_path)
    assert key_path.read_bytes() == b"not a valid pem"


def test_identity_rejects_bad_nonce_and_invalid_signature_inputs() -> None:
    identity = CoordinatorIdentity.generate()
    assert not is_valid_nonce("not-hex")
    assert not is_valid_nonce("A" * 64)
    assert not is_valid_nonce("0" * 63)
    with pytest.raises(ValueError):
        identity.sign_challenge("coord", "bad", "2026-12-27T00:00:00+00:00")
    with pytest.raises(ValueError):
        identity.sign_challenge("coord\nspoof", generate_nonce(), "2026-12-27T00:00:00+00:00")
    assert not verify_challenge_signature("!!!", "coord", generate_nonce(), "2026-12-27T00:00:00+00:00", "!!!")


def test_admin_tokens_match_safe_against_non_ascii_empty_oversized_and_controls() -> None:
    assert admin_tokens_match(ADMIN_TOKEN, ADMIN_TOKEN)
    assert not admin_tokens_match(None, ADMIN_TOKEN)
    assert not admin_tokens_match("", ADMIN_TOKEN)
    assert not admin_tokens_match("   ", ADMIN_TOKEN)
    assert not admin_tokens_match("é" * 32, ADMIN_TOKEN)
    assert not admin_tokens_match("a" * 513, "a" * 513)
    assert not admin_tokens_match(ADMIN_TOKEN + "\r\n", ADMIN_TOKEN + "\r\n")
    assert not admin_tokens_match("y" * 32, ADMIN_TOKEN)
    # Existing UTF-8 hashing helper stays compatible.
    assert tokens_match("abc", hashlib.sha256(b"abc").hexdigest())
    assert not tokens_match("é" * 10, hashlib.sha256(b"abc").hexdigest())


def test_parse_bearer_token_case_insensitive_and_strict() -> None:
    assert parse_bearer_token("Bearer tok_123") == "tok_123"
    assert parse_bearer_token("bearer tok_123") == "tok_123"
    assert parse_bearer_token("BeArEr   tok_123  ") == "tok_123"
    assert parse_bearer_token(None) is None
    assert parse_bearer_token("") is None
    assert parse_bearer_token("Basic abc") is None
    assert parse_bearer_token("Bearer ") is None
    assert parse_bearer_token("Bearer tok with space") is None
    assert parse_bearer_token("Bearer tok\r\nX-Evil: 1") is None
    assert parse_bearer_token("Bearer " + "a" * 513) is None


def test_derive_pairing_verification_code_deterministic_and_bound() -> None:
    fp = "sha256:" + "a" * 64
    th = hashlib.sha256(b"claim-token").hexdigest()
    code1 = derive_pairing_verification_code("req-1", "node-1", fp, th)
    code2 = derive_pairing_verification_code("req-1", "node-1", fp, th)
    assert code1 == code2
    assert re.fullmatch(r"\d{3}-\d{3}", code1)
    assert code1 != derive_pairing_verification_code("req-2", "node-1", fp, th)
    assert code1 != derive_pairing_verification_code("req-1", "node-2", fp, th)
    assert code1 != derive_pairing_verification_code("req-1", "node-1", "sha256:" + "b" * 64, th)
    assert code1 != derive_pairing_verification_code("req-1", "node-1", fp, hashlib.sha256(b"other").hexdigest())


def test_request_id_and_idempotency_key_validators() -> None:
    assert validate_request_id("req_1.2-a") == "req_1.2-a"
    assert validate_request_id("bad\r\nid") is None
    assert validate_request_id("has space") is None
    assert validate_request_id("x" * 129) is None
    assert validate_idempotency_key("k" * 16) == "k" * 16
    assert validate_idempotency_key("short") is None
    assert validate_idempotency_key("k" * 15 + "\n") is None


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "192.168.1.5", "10.0.0.2", "evil.example", ""])
def test_config_rejects_non_loopback_hosts(tmp_path: Path, bad_host: str) -> None:
    with pytest.raises(ValueError):
        validate_loopback_host(bad_host)
    with pytest.raises(ValueError):
        CoordinatorConfig(database_path=tmp_path / "db.sqlite3", admin_token=ADMIN_TOKEN, host=bad_host)
    with pytest.raises(ValueError):
        CoordinatorConfig(database_path=tmp_path / "db.sqlite3", admin_token=ADMIN_TOKEN, admin_host=bad_host)


def test_config_accepts_loopback_and_rejects_port_collision(tmp_path: Path) -> None:
    cfg = CoordinatorConfig(
        database_path=tmp_path / "db.sqlite3",
        admin_token=ADMIN_TOKEN,
        host="localhost",
        admin_host="[::1]",
        port=8000,
        admin_port=8001,
    )
    assert cfg.host == "localhost"
    assert cfg.admin_host == "::1"
    assert cfg.resolved_identity_key_path == (tmp_path / "coordinator_identity_p256.pem").resolve()

    with pytest.raises(ValueError, match="admin_port must differ"):
        CoordinatorConfig(
            database_path=tmp_path / "db.sqlite3",
            admin_token=ADMIN_TOKEN,
            port=8000,
            admin_port=8000,
        )


def test_config_from_environment_enforces_loopback_and_new_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POCKETCOMPUTE_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("POCKETCOMPUTE_HOST", "0.0.0.0")
    with pytest.raises(ValueError, match="loopback"):
        CoordinatorConfig.from_environment(tmp_path / "db.sqlite3")

    monkeypatch.setenv("POCKETCOMPUTE_HOST", "127.0.0.1")
    monkeypatch.setenv("POCKETCOMPUTE_ADMIN_PORT", "8000")
    with pytest.raises(ValueError, match="differ"):
        CoordinatorConfig.from_environment(tmp_path / "db.sqlite3")

    monkeypatch.setenv("POCKETCOMPUTE_ADMIN_PORT", "8101")
    monkeypatch.setenv("POCKETCOMPUTE_HTTP_MAX_BODY_BYTES", "32768")
    monkeypatch.setenv("POCKETCOMPUTE_WS_MAX_QUEUE", "8")
    monkeypatch.setenv("POCKETCOMPUTE_SESSION_RENEWAL_GRACE_SECONDS", "45")
    monkeypatch.setenv("POCKETCOMPUTE_SESSION_RENEWAL_MAX_RETRIES", "2")
    monkeypatch.setenv("POCKETCOMPUTE_RETENTION_DAYS", "14")
    cfg = CoordinatorConfig.from_environment(tmp_path / "db.sqlite3")
    assert cfg.admin_port == 8101
    assert cfg.http_max_body_bytes == 32768
    assert cfg.ws_max_queue == 8
    assert cfg.session_renewal_grace_seconds == 45.0
    assert cfg.session_renewal_max_retries == 2
    assert cfg.retention_days == 14


def test_protocol_models_bounds_patterns_and_identity_fields() -> None:
    with pytest.raises(ValidationError):
        NodeIdentity(node_id="n1", display_name="bad\nname", agent_version="0.1.0")
    with pytest.raises(ValidationError):
        NodeIdentity(node_id="n1", display_name="spoof\u202ename", agent_version="0.1.0")

    with pytest.raises(ValidationError):
        CapabilityProfile(
            os_name="Android",
            os_version="12",
            cpu_architecture="arm64-v8a",
            logical_cores=4,
            total_memory_bytes=MAX_MEMORY_BYTES + 1,
            available_memory_bytes=1024,
        )
    with pytest.raises(ValidationError):
        CapabilityProfile(
            os_name="Android",
            os_version="12",
            cpu_architecture="arm64-v8a",
            logical_cores=4,
            total_memory_bytes=4096,
            available_memory_bytes=1024,
            storage_free_bytes=MAX_STORAGE_BYTES + 1,
        )

    for model_cls in (PairStatusRequest, PairClaimRequest):
        with pytest.raises(ValidationError):
            model_cls(request_id="../bad", node_id="n1", claim_token="t" * 24)
    with pytest.raises(ValidationError):
        PairConfirmRequest(request_id="req-1", node_id="node-1", approve=True, verification_code="123456")

    req_ok = PairConfirmRequest(request_id="req-1", node_id="node-1", approve=True, verification_code="123-456")
    assert req_ok.verification_code == "123-456"

    hs = HandshakeResponse(
        coordinator_id="windows-coordinator",
        supported_endpoints=["GET /health"],
        coordinator_public_key_spki_b64="AAAA",
        coordinator_fingerprint_sha256="sha256:" + "0" * 64,
    )
    assert hs.coordinator_fingerprint_sha256 is not None

    nonce = generate_nonce()
    assert CoordinatorChallengeRequest(nonce=nonce).nonce == nonce
    chal = CoordinatorChallengeResponse(
        coordinator_id="windows-coordinator",
        coordinator_public_key_spki_b64="AAAA",
        coordinator_fingerprint_sha256="sha256:" + "0" * 64,
        nonce=nonce,
        issued_at_utc="2026-12-27T15:00:00+00:00",
        signature_b64="BBBB",
    )
    assert chal.signature_algorithm == SIGNATURE_ALGORITHM

    # Ensure additive optional fields remain backward-compatible.
    pr = PairRequestResponse(
        request_id="req-1",
        node_id="node-1",
        status="pending",
        expires_at="2026-12-27T15:05:00+00:00",
        claim_token="c" * 32,
        verification_code="042-999",
    )
    assert pr.verification_code == "042-999"
    ps = PairStatusResponse(
        request_id="req-1",
        node_id="node-1",
        status="pending",
        expires_at="2026-12-27T15:05:00+00:00",
        verification_code="042-999",
    )
    assert ps.verification_code == "042-999"
    summary = PendingPairingSummary(
        request_id="req-1",
        node_id="node-1",
        display_name="Phone",
        role="worker",
        agent_version="0.1.0",
        protocol_version="1.0.0",
        status="pending",
        created_at="2026-12-27T15:00:00+00:00",
        expires_at="2026-12-27T15:05:00+00:00",
        verification_code="042-999",
    )
    assert summary.verification_code == "042-999"


def test_admin_ui_renders_sas_controls_and_strict_csp() -> None:
    nonce = "abc123_XYZ-789"
    csp = admin_csp(nonce)
    assert f"script-src 'nonce-{nonce}'" in csp
    assert "connect-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp

    html_doc = render_admin_html(nonce)
    assert f'nonce="{nonce}"' in html_doc
    assert "Verification Code" in html_doc
    assert "Separate loopback-only admin listener" in html_doc
    assert "verification_code" in html_doc
    assert "sasDrafts" in html_doc
    assert "innerHTML" not in html_doc


def test_session_cleanup_gate_claims_immediately_at_low_monotonic_uptime(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.coordinator.security import SessionCleanupGate

    current = 12.5  # Simulate fresh CI VM with monotonic uptime < 60s.
    monkeypatch.setattr("services.coordinator.security.time.monotonic", lambda: current)
    gate = SessionCleanupGate(interval_seconds=60.0)

    assert gate.claim() is True
    assert gate.claim() is False
    current = 72.4
    assert gate.claim() is False
    current = 72.5
    assert gate.claim() is True
