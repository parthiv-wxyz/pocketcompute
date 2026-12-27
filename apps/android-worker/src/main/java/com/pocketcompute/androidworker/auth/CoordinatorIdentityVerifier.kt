package com.pocketcompute.androidworker.auth

import java.math.BigInteger
import java.security.KeyFactory
import java.security.MessageDigest
import java.security.PublicKey
import java.security.SecureRandom
import java.security.Signature
import java.security.interfaces.ECPublicKey
import java.security.spec.X509EncodedKeySpec
import java.time.Duration
import java.time.Instant
import java.time.format.DateTimeParseException
import java.util.Base64
import java.util.Locale

const val COORDINATOR_CHALLENGE_DOMAIN_PREFIX = "pocketcompute-coord-challenge-v1"
const val SIGNATURE_ALGORITHM_ECDSA_P256_SHA256 = "ECDSA_P256_SHA256"
const val MAX_CHALLENGE_CLOCK_SKEW_SECONDS = 300L

private const val HEX_DIGITS = "0123456789abcdef"
private const val MAX_SPKI_DER_BYTES = 512
private const val MAX_SIGNATURE_DER_BYTES = 128

internal val CHALLENGE_NONCE_PATTERN = Regex("^[0-9a-f]{64}$")
internal val COORDINATOR_FINGERPRINT_PATTERN = Regex("^sha256:[0-9a-f]{64}$")
internal val PAIRING_SAS_PATTERN = Regex("^\\d{3}-\\d{3}$")

data class CoordinatorPin(
    val publicKeySpkiB64: String,
    val fingerprintSha256: String,
)

data class CoordinatorIdentityChallenge(
    val coordinatorId: String,
    val coordinatorPublicKeySpkiB64: String,
    val coordinatorFingerprintSha256: String,
    val nonce: String,
    val issuedAtUtc: String,
    val signatureAlgorithm: String,
    val signatureB64: String,
)

sealed class IdentityVerificationResult {
    data class Verified(val pin: CoordinatorPin) : IdentityVerificationResult()
    data class Rejected(val code: String, val message: String) : IdentityVerificationResult()
}

internal fun generateChallengeNonce(random: SecureRandom = SecureRandom()): String {
    val bytes = ByteArray(32)
    random.nextBytes(bytes)
    return bytesToHex(bytes)
}

internal fun bytesToHex(bytes: ByteArray): String = buildString(bytes.size * 2) {
    for (byte in bytes) {
        val value = byte.toInt() and 0xFF
        append(HEX_DIGITS[value ushr 4])
        append(HEX_DIGITS[value and 0x0F])
    }
}

internal fun sha256Hex(value: String): String {
    val digest = MessageDigest.getInstance("SHA-256").digest(value.toByteArray(Charsets.UTF_8))
    return bytesToHex(digest)
}

internal fun computeSpkiFingerprintSha256(spkiDer: ByteArray): String {
    val digest = MessageDigest.getInstance("SHA-256").digest(spkiDer)
    return "sha256:${bytesToHex(digest)}"
}

internal fun decodeStrictBase64(encoded: String): ByteArray? {
    if (encoded.isEmpty() || encoded.any { it.isWhitespace() || it.code < 0x20 || it.code == 0x7F }) {
        return null
    }
    return try {
        Base64.getDecoder().decode(encoded)
    } catch (_: IllegalArgumentException) {
        null
    }
}

internal fun validateSpkiPublicKeyAndFingerprint(
    publicKeySpkiB64: String,
    claimedFingerprintSha256: String,
): CoordinatorPin? {
    if (!COORDINATOR_FINGERPRINT_PATTERN.matches(claimedFingerprintSha256)) {
        return null
    }
    val spkiDer = decodeStrictBase64(publicKeySpkiB64) ?: return null
    if (spkiDer.isEmpty() || spkiDer.size > MAX_SPKI_DER_BYTES) {
        return null
    }
    val computedFingerprint = computeSpkiFingerprintSha256(spkiDer)
    if (!MessageDigest.isEqual(
            computedFingerprint.toByteArray(Charsets.US_ASCII),
            claimedFingerprintSha256.toByteArray(Charsets.US_ASCII),
        )
    ) {
        return null
    }
    val publicKey = parseP256PublicKey(spkiDer) ?: return null
    // Touch key parameters to confirm valid EC P-256 point representation.
    if (publicKey.params.curve.field.fieldSize != 256) {
        return null
    }
    return CoordinatorPin(
        publicKeySpkiB64 = publicKeySpkiB64,
        fingerprintSha256 = computedFingerprint,
    )
}

internal fun parseP256PublicKey(spkiDer: ByteArray): ECPublicKey? {
    return try {
        val key: PublicKey = KeyFactory.getInstance("EC").generatePublic(X509EncodedKeySpec(spkiDer))
        val ecKey = key as? ECPublicKey ?: return null
        val fieldSize = ecKey.params?.curve?.field?.fieldSize ?: return null
        if (fieldSize != 256) return null
        val p256Order = P256_ORDER
        if (ecKey.params.order != p256Order) return null
        ecKey
    } catch (_: Exception) {
        null
    }
}

internal fun derivePairingVerificationCode(
    requestId: String,
    nodeId: String,
    coordinatorFingerprintSha256: String,
    tokenHashHex: String,
): String {
    val material = "pocketcompute-pair-sas-v1\n$requestId\n$nodeId\n$coordinatorFingerprintSha256\n$tokenHashHex"
        .toByteArray(Charsets.UTF_8)
    val digest = MessageDigest.getInstance("SHA-256").digest(material)
    val unsignedInt = ((digest[0].toLong() and 0xFFL) shl 24) or
        ((digest[1].toLong() and 0xFFL) shl 16) or
        ((digest[2].toLong() and 0xFFL) shl 8) or
        (digest[3].toLong() and 0xFFL)
    val codeInt = (unsignedInt % 1_000_000L).toInt()
    return String.format(Locale.US, "%03d-%03d", codeInt / 1000, codeInt % 1000)
}

private val P256_ORDER = BigInteger(
    "FFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551",
    16,
)

internal fun buildChallengeSigningBytes(
    coordinatorId: String,
    nonce: String,
    issuedAtUtc: String,
): ByteArray =
    "$COORDINATOR_CHALLENGE_DOMAIN_PREFIX\n$coordinatorId\n$nonce\n$issuedAtUtc"
        .toByteArray(Charsets.UTF_8)

object CoordinatorIdentityVerifier {
    fun verifyChallengeResponse(
        challenge: CoordinatorIdentityChallenge,
        expectedNonce: String,
        expectedCoordinatorId: String,
        pinnedFingerprintSha256: String?,
        now: Instant = Instant.now(),
        maxClockSkewSeconds: Long = MAX_CHALLENGE_CLOCK_SKEW_SECONDS,
    ): IdentityVerificationResult {
        if (!CHALLENGE_NONCE_PATTERN.matches(expectedNonce) || challenge.nonce != expectedNonce) {
            return IdentityVerificationResult.Rejected(
                code = "invalid_challenge_nonce",
                message = "Coordinator challenge nonce mismatch",
            )
        }
        if (challenge.coordinatorId != expectedCoordinatorId) {
            return IdentityVerificationResult.Rejected(
                code = "coordinator_identity_mismatch",
                message = "Coordinator ID did not match expected identity",
            )
        }
        if (challenge.signatureAlgorithm != SIGNATURE_ALGORITHM_ECDSA_P256_SHA256) {
            return IdentityVerificationResult.Rejected(
                code = "unsupported_signature_algorithm",
                message = "Unsupported coordinator signature algorithm",
            )
        }
        val issuedAt = try {
            Instant.parse(challenge.issuedAtUtc)
        } catch (_: DateTimeParseException) {
            return IdentityVerificationResult.Rejected(
                code = "invalid_challenge_timestamp",
                message = "Coordinator challenge timestamp is invalid",
            )
        }
        val skew = Duration.between(issuedAt, now).abs()
        if (skew > Duration.ofSeconds(maxClockSkewSeconds)) {
            return IdentityVerificationResult.Rejected(
                code = "stale_challenge_timestamp",
                message = "Coordinator challenge timestamp is outside allowed skew window",
            )
        }
        if (!COORDINATOR_FINGERPRINT_PATTERN.matches(challenge.coordinatorFingerprintSha256)) {
            return IdentityVerificationResult.Rejected(
                code = "invalid_coordinator_fingerprint",
                message = "Coordinator fingerprint format is invalid",
            )
        }
        val spkiDer = decodeStrictBase64(challenge.coordinatorPublicKeySpkiB64)
            ?: return IdentityVerificationResult.Rejected(
                code = "invalid_coordinator_public_key",
                message = "Coordinator public key encoding is invalid",
            )
        if (spkiDer.isEmpty() || spkiDer.size > MAX_SPKI_DER_BYTES) {
            return IdentityVerificationResult.Rejected(
                code = "invalid_coordinator_public_key",
                message = "Coordinator public key length is invalid",
            )
        }
        val computedFingerprint = computeSpkiFingerprintSha256(spkiDer)
        if (!MessageDigest.isEqual(
                computedFingerprint.toByteArray(Charsets.US_ASCII),
                challenge.coordinatorFingerprintSha256.toByteArray(Charsets.US_ASCII),
            )
        ) {
            return IdentityVerificationResult.Rejected(
                code = "coordinator_fingerprint_mismatch",
                message = "Coordinator fingerprint does not match public key",
            )
        }
        if (pinnedFingerprintSha256 != null) {
            if (!COORDINATOR_FINGERPRINT_PATTERN.matches(pinnedFingerprintSha256) ||
                !MessageDigest.isEqual(
                    computedFingerprint.toByteArray(Charsets.US_ASCII),
                    pinnedFingerprintSha256.toByteArray(Charsets.US_ASCII),
                )
            ) {
                return IdentityVerificationResult.Rejected(
                    code = "coordinator_identity_mismatch",
                    message = "Coordinator fingerprint does not match pinned coordinator",
                )
            }
        }
        val publicKey = parseP256PublicKey(spkiDer)
            ?: return IdentityVerificationResult.Rejected(
                code = "invalid_coordinator_public_key",
                message = "Coordinator public key is not a valid ECDSA P-256 key",
            )
        val signatureDer = decodeStrictBase64(challenge.signatureB64)
            ?: return IdentityVerificationResult.Rejected(
                code = "invalid_challenge_signature",
                message = "Coordinator challenge signature encoding is invalid",
            )
        if (signatureDer.isEmpty() || signatureDer.size > MAX_SIGNATURE_DER_BYTES) {
            return IdentityVerificationResult.Rejected(
                code = "invalid_challenge_signature",
                message = "Coordinator challenge signature length is invalid",
            )
        }
        val signingBytes = buildChallengeSigningBytes(
            coordinatorId = challenge.coordinatorId,
            nonce = challenge.nonce,
            issuedAtUtc = challenge.issuedAtUtc,
        )
        val signatureValid = try {
            val verifier = Signature.getInstance("SHA256withECDSA")
            verifier.initVerify(publicKey)
            verifier.update(signingBytes)
            verifier.verify(signatureDer)
        } catch (_: Exception) {
            false
        }
        if (!signatureValid) {
            return IdentityVerificationResult.Rejected(
                code = "invalid_challenge_signature",
                message = "Coordinator challenge signature verification failed",
            )
        }
        return IdentityVerificationResult.Verified(
            CoordinatorPin(
                publicKeySpkiB64 = challenge.coordinatorPublicKeySpkiB64,
                fingerprintSha256 = computedFingerprint,
            ),
        )
    }
}
