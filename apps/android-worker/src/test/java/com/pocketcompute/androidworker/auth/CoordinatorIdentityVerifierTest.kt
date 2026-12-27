package com.pocketcompute.androidworker.auth

import java.security.KeyPair
import java.security.KeyPairGenerator
import java.security.Signature
import java.security.spec.ECGenParameterSpec
import java.time.Instant
import java.util.Base64
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertIs
import kotlin.test.assertTrue

class CoordinatorIdentityVerifierTest {
    private fun generateP256KeyPair(): KeyPair =
        KeyPairGenerator.getInstance("EC").apply {
            initialize(ECGenParameterSpec("secp256r1"))
        }.generateKeyPair()

    private fun signChallenge(
        keyPair: KeyPair,
        coordinatorId: String = "windows-coordinator",
        nonce: String = generateChallengeNonce(),
        issuedAtUtc: String = "2026-12-27T12:00:00Z",
    ): CoordinatorIdentityChallenge {
        val spkiDer = keyPair.public.encoded
        val spkiB64 = Base64.getEncoder().encodeToString(spkiDer)
        val fingerprint = computeSpkiFingerprintSha256(spkiDer)
        val signingBytes = buildChallengeSigningBytes(coordinatorId, nonce, issuedAtUtc)
        val sig = Signature.getInstance("SHA256withECDSA").apply {
            initSign(keyPair.private)
            update(signingBytes)
        }.sign()
        return CoordinatorIdentityChallenge(
            coordinatorId = coordinatorId,
            coordinatorPublicKeySpkiB64 = spkiB64,
            coordinatorFingerprintSha256 = fingerprint,
            nonce = nonce,
            issuedAtUtc = issuedAtUtc,
            signatureAlgorithm = SIGNATURE_ALGORITHM_ECDSA_P256_SHA256,
            signatureB64 = Base64.getEncoder().encodeToString(sig),
        )
    }

    @Test
    fun validP256ChallengeVerifiesWithAndWithoutPin() {
        val now = Instant.parse("2026-12-27T12:01:00Z")
        val nonce = generateChallengeNonce()
        assertTrue(CHALLENGE_NONCE_PATTERN.matches(nonce))
        val kp = generateP256KeyPair()
        val challenge = signChallenge(kp, nonce = nonce, issuedAtUtc = "2026-12-27T12:00:00Z")

        val unpinned = CoordinatorIdentityVerifier.verifyChallengeResponse(
            challenge = challenge,
            expectedNonce = nonce,
            expectedCoordinatorId = "windows-coordinator",
            pinnedFingerprintSha256 = null,
            now = now,
        )
        assertIs<IdentityVerificationResult.Verified>(unpinned)
        assertEquals(challenge.coordinatorFingerprintSha256, unpinned.pin.fingerprintSha256)

        val pinned = CoordinatorIdentityVerifier.verifyChallengeResponse(
            challenge = challenge,
            expectedNonce = nonce,
            expectedCoordinatorId = "windows-coordinator",
            pinnedFingerprintSha256 = challenge.coordinatorFingerprintSha256,
            now = now,
        )
        assertIs<IdentityVerificationResult.Verified>(pinned)
    }

    @Test
    fun rejectsNonceMismatchCoordinatorMismatchAlgorithmAndSkew() {
        val now = Instant.parse("2026-12-27T12:00:00Z")
        val kp = generateP256KeyPair()
        val nonce = generateChallengeNonce()
        val otherNonce = generateChallengeNonce()
        val valid = signChallenge(kp, nonce = nonce, issuedAtUtc = "2026-12-27T12:00:00Z")

        val badNonce = CoordinatorIdentityVerifier.verifyChallengeResponse(
            valid, expectedNonce = otherNonce, expectedCoordinatorId = "windows-coordinator", pinnedFingerprintSha256 = null, now = now,
        )
        assertEquals("invalid_challenge_nonce", assertIs<IdentityVerificationResult.Rejected>(badNonce).code)

        val badId = CoordinatorIdentityVerifier.verifyChallengeResponse(
            valid, expectedNonce = nonce, expectedCoordinatorId = "other-coord", pinnedFingerprintSha256 = null, now = now,
        )
        assertEquals("coordinator_identity_mismatch", assertIs<IdentityVerificationResult.Rejected>(badId).code)

        val badAlg = CoordinatorIdentityVerifier.verifyChallengeResponse(
            valid.copy(signatureAlgorithm = "RS256"), expectedNonce = nonce, expectedCoordinatorId = "windows-coordinator", pinnedFingerprintSha256 = null, now = now,
        )
        assertEquals("unsupported_signature_algorithm", assertIs<IdentityVerificationResult.Rejected>(badAlg).code)

        val stale = signChallenge(kp, nonce = nonce, issuedAtUtc = "2026-12-27T11:54:59Z")
        val staleResult = CoordinatorIdentityVerifier.verifyChallengeResponse(
            stale, expectedNonce = nonce, expectedCoordinatorId = "windows-coordinator", pinnedFingerprintSha256 = null, now = now,
        )
        assertEquals("stale_challenge_timestamp", assertIs<IdentityVerificationResult.Rejected>(staleResult).code)

        val future = signChallenge(kp, nonce = nonce, issuedAtUtc = "2026-12-27T12:05:01Z")
        val futureResult = CoordinatorIdentityVerifier.verifyChallengeResponse(
            future, expectedNonce = nonce, expectedCoordinatorId = "windows-coordinator", pinnedFingerprintSha256 = null, now = now,
        )
        assertEquals("stale_challenge_timestamp", assertIs<IdentityVerificationResult.Rejected>(futureResult).code)
    }

    @Test
    fun rejectsTamperedFingerprintPinnedMismatchAndBadSignature() {
        val now = Instant.parse("2026-12-27T12:00:00Z")
        val kp1 = generateP256KeyPair()
        val kp2 = generateP256KeyPair()
        val nonce = generateChallengeNonce()
        val valid = signChallenge(kp1, nonce = nonce, issuedAtUtc = "2026-12-27T12:00:00Z")

        val wrongFp = computeSpkiFingerprintSha256(kp2.public.encoded)
        val fpMismatch = CoordinatorIdentityVerifier.verifyChallengeResponse(
            valid.copy(coordinatorFingerprintSha256 = wrongFp),
            expectedNonce = nonce,
            expectedCoordinatorId = "windows-coordinator",
            pinnedFingerprintSha256 = null,
            now = now,
        )
        assertEquals("coordinator_fingerprint_mismatch", assertIs<IdentityVerificationResult.Rejected>(fpMismatch).code)

        val pinMismatch = CoordinatorIdentityVerifier.verifyChallengeResponse(
            valid,
            expectedNonce = nonce,
            expectedCoordinatorId = "windows-coordinator",
            pinnedFingerprintSha256 = wrongFp,
            now = now,
        )
        assertEquals("coordinator_identity_mismatch", assertIs<IdentityVerificationResult.Rejected>(pinMismatch).code)

        val otherSigned = signChallenge(kp2, nonce = nonce, issuedAtUtc = "2026-12-27T12:00:00Z")
        val badSig = CoordinatorIdentityVerifier.verifyChallengeResponse(
            valid.copy(signatureB64 = otherSigned.signatureB64),
            expectedNonce = nonce,
            expectedCoordinatorId = "windows-coordinator",
            pinnedFingerprintSha256 = null,
            now = now,
        )
        assertEquals("invalid_challenge_signature", assertIs<IdentityVerificationResult.Rejected>(badSig).code)
    }

    @Test
    fun derivePairingVerificationCodeIsDeterministicAndMatchesFormat() {
        val code1 = derivePairingVerificationCode(
            requestId = "req-123",
            nodeId = "android-abcdef",
            coordinatorFingerprintSha256 = "sha256:" + "a".repeat(64),
            tokenHashHex = "b".repeat(64),
        )
        val code2 = derivePairingVerificationCode(
            requestId = "req-123",
            nodeId = "android-abcdef",
            coordinatorFingerprintSha256 = "sha256:" + "a".repeat(64),
            tokenHashHex = "b".repeat(64),
        )
        val codeDifferent = derivePairingVerificationCode(
            requestId = "req-124",
            nodeId = "android-abcdef",
            coordinatorFingerprintSha256 = "sha256:" + "a".repeat(64),
            tokenHashHex = "b".repeat(64),
        )
        assertEquals(code1, code2)
        assertTrue(PAIRING_SAS_PATTERN.matches(code1))
        assertTrue(code1 != codeDifferent)
    }
}
