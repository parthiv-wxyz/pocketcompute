"""Persistent ECDSA P-256 coordinator identity and challenge signing."""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
import secrets
import subprocess
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

logger = logging.getLogger(__name__)

SIGNATURE_ALGORITHM = "ECDSA_P256_SHA256"
CHALLENGE_DOMAIN_PREFIX = "pocketcompute-coord-challenge-v1"
DEFAULT_IDENTITY_KEY_FILENAME = "coordinator_identity_p256.pem"
NONCE_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def generate_nonce() -> str:
    """Return a 256-bit random challenge nonce encoded as 64 lowercase hex chars."""
    return secrets.token_hex(32)


def is_valid_nonce(nonce: str | None) -> bool:
    """Return True if nonce is exactly 64 lowercase hex characters."""
    return isinstance(nonce, str) and bool(NONCE_PATTERN.fullmatch(nonce))


def compute_spki_fingerprint_sha256(spki_der: bytes) -> str:
    """Return the canonical lowercase SHA-256 fingerprint for raw SPKI DER bytes."""
    return f"sha256:{hashlib.sha256(spki_der).hexdigest()}"


def canonical_challenge_bytes(coordinator_id: str, nonce: str, issued_at_utc: str) -> bytes:
    """Build the domain-separated UTF-8 payload signed by the coordinator key."""
    if not coordinator_id or "\n" in coordinator_id or "\r" in coordinator_id:
        raise ValueError("coordinator_id must be non-empty and must not contain line breaks")
    if not is_valid_nonce(nonce):
        raise ValueError("nonce must be 64 lowercase hexadecimal characters")
    if not issued_at_utc or "\n" in issued_at_utc or "\r" in issued_at_utc:
        raise ValueError("issued_at_utc must be non-empty and must not contain line breaks")
    return f"{CHALLENGE_DOMAIN_PREFIX}\n{coordinator_id}\n{nonce}\n{issued_at_utc}".encode("utf-8")


def _restrict_key_permissions(path: Path) -> None:
    """Apply restrictive owner-only permissions best-effort across POSIX and Windows."""
    if os.name == "nt":
        try:
            whoami = subprocess.run(
                ["whoami", "/user", "/fo", "csv", "/nh"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                shell=False,
            )
            if whoami.returncode != 0 or not whoami.stdout.strip():
                logger.warning("Could not determine Windows user SID to restrict identity key ACL: %s", path)
                return
            parts = [part.strip().strip('"') for part in whoami.stdout.strip().splitlines()[0].split(",")]
            sid = parts[-1] if parts else ""
            if not sid.startswith("S-1-"):
                logger.warning("Unexpected whoami SID output; skipping ACL restriction for %s", path)
                return
            acl = subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                shell=False,
            )
            if acl.returncode != 0:
                logger.warning("Failed to restrict ACL on coordinator identity key %s", path)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Unable to restrict Windows ACL on %s: %s", path, type(exc).__name__)
        return

    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        logger.warning("Unable to chmod 0600 on %s: %s", path, type(exc).__name__)


class CoordinatorIdentity:
    """Holds the coordinator's ECDSA P-256 identity keypair for challenge signing."""

    def __init__(self, private_key: ec.EllipticCurvePrivateKey, path: Path | None = None) -> None:
        if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(
            private_key.curve, ec.SECP256R1
        ):
            raise ValueError("Coordinator identity key must be an ECDSA P-256 (secp256r1) private key")
        self._private_key = private_key
        self.path = path
        self._spki_der = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        self._public_key_spki_b64 = base64.b64encode(self._spki_der).decode("ascii")
        self._fingerprint_sha256 = compute_spki_fingerprint_sha256(self._spki_der)

    @property
    def public_key_spki_der(self) -> bytes:
        return self._spki_der

    @property
    def public_key_spki_b64(self) -> str:
        return self._public_key_spki_b64

    @property
    def fingerprint_sha256(self) -> str:
        return self._fingerprint_sha256

    @classmethod
    def generate(cls, path: Path | None = None) -> "CoordinatorIdentity":
        """Generate an ephemeral ECDSA P-256 identity keypair."""
        return cls(ec.generate_private_key(ec.SECP256R1()), path=path)

    @classmethod
    def load_or_create(cls, path: Path) -> "CoordinatorIdentity":
        """Load an existing PEM identity key or atomically create a new one if absent.

        Fails loudly on corrupt, unreadable, or wrong-curve key files rather than
        silently regenerating a new key and breaking pinned Android workers.
        """
        resolved = Path(path).expanduser().resolve()
        if resolved.exists():
            if not resolved.is_file():
                raise ValueError(f"Coordinator identity key path is not a regular file: {resolved}")
            pem_bytes = resolved.read_bytes()
            try:
                loaded = serialization.load_pem_private_key(pem_bytes, password=None)
            except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
                raise ValueError(
                    f"Coordinator identity key at {resolved} is corrupt or unsupported; "
                    "refusing to regenerate automatically to preserve pinned workers"
                ) from exc
            if not isinstance(loaded, ec.EllipticCurvePrivateKey) or not isinstance(
                loaded.curve, ec.SECP256R1
            ):
                raise ValueError(
                    f"Coordinator identity key at {resolved} must be an ECDSA P-256 (secp256r1) private key"
                )
            return cls(loaded, path=resolved)

        resolved.parent.mkdir(parents=True, exist_ok=True)
        private_key = ec.generate_private_key(ec.SECP256R1())
        pem_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=resolved.parent,
                prefix=".coordinator_identity_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(pem_bytes)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            _restrict_key_permissions(tmp_path)
            os.replace(tmp_path, resolved)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        _restrict_key_permissions(resolved)
        logger.info("Generated coordinator ECDSA P-256 identity key at %s", resolved)
        return cls(private_key, path=resolved)

    def sign_challenge(self, coordinator_id: str, nonce: str, issued_at_utc: str) -> str:
        """Sign the canonical coordinator challenge payload and return base64 DER signature."""
        message = canonical_challenge_bytes(coordinator_id, nonce, issued_at_utc)
        signature_der = self._private_key.sign(message, ec.ECDSA(hashes.SHA256()))
        return base64.b64encode(signature_der).decode("ascii")


def verify_challenge_signature(
    public_key_spki_b64: str,
    coordinator_id: str,
    nonce: str,
    issued_at_utc: str,
    signature_b64: str,
) -> bool:
    """Verify a base64 DER ECDSA P-256 SHA-256 signature over the canonical challenge."""
    try:
        message = canonical_challenge_bytes(coordinator_id, nonce, issued_at_utc)
        spki_der = base64.b64decode(public_key_spki_b64.encode("ascii"), validate=True)
        signature_der = base64.b64decode(signature_b64.encode("ascii"), validate=True)
        public_key = serialization.load_der_public_key(spki_der)
        if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(
            public_key.curve, ec.SECP256R1
        ):
            return False
        public_key.verify(signature_der, message, ec.ECDSA(hashes.SHA256()))
        return True
    except (ValueError, TypeError, binascii.Error, InvalidSignature, UnsupportedAlgorithm, UnicodeEncodeError):
        return False
