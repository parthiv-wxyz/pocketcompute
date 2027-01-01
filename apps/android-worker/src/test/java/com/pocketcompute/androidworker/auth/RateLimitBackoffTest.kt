package com.pocketcompute.androidworker.auth

import java.security.KeyPair
import java.security.KeyPairGenerator
import java.security.Signature
import java.security.spec.ECGenParameterSpec
import java.time.Duration
import java.time.Instant
import java.util.Base64
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertIs
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import org.json.JSONObject

class RateLimitBackoffTest {
    private fun generateP256KeyPair(): KeyPair =
        KeyPairGenerator.getInstance("EC").apply {
            initialize(ECGenParameterSpec("secp256r1"))
        }.generateKeyPair()

    private fun challengeResponseJson(
        keyPair: KeyPair,
        nonce: String,
        coordinatorId: String = "windows-coordinator",
        issuedAtUtc: String,
        tamperSignature: Boolean = false,
    ): JSONObject {
        val spkiDer = keyPair.public.encoded
        val spkiB64 = Base64.getEncoder().encodeToString(spkiDer)
        val fp = computeSpkiFingerprintSha256(spkiDer)
        val signingBytes = buildChallengeSigningBytes(coordinatorId, nonce, issuedAtUtc)
        val sig = Signature.getInstance("SHA256withECDSA").apply {
            initSign(keyPair.private)
            update(signingBytes)
        }.sign()
        if (tamperSignature) {
            sig[sig.lastIndex] = (sig[sig.lastIndex].toInt() xor 0xFF).toByte()
        }
        return JSONObject().apply {
            put("coordinator_id", coordinatorId)
            put("coordinator_public_key_spki_b64", spkiB64)
            put("coordinator_fingerprint_sha256", fp)
            put("nonce", nonce)
            put("issued_at_utc", issuedAtUtc)
            put("signature_algorithm", SIGNATURE_ALGORITHM_ECDSA_P256_SHA256)
            put("signature_b64", Base64.getEncoder().encodeToString(sig))
        }
    }

    private fun seededStore(keyPair: KeyPair, expiresAt: String, nodeId: String = "android-test-0001"): InMemoryCredentialStore {
        val spkiDer = keyPair.public.encoded
        val store = InMemoryCredentialStore()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                requestId = null,
                claimToken = null,
                sessionId = "sess-1",
                accessToken = "tok-1-secret-1234567890",
                sessionExpiresAt = expiresAt,
                pairingStatus = null,
                coordinatorPublicKeySpkiB64 = Base64.getEncoder().encodeToString(spkiDer),
                coordinatorFingerprintSha256 = computeSpkiFingerprintSha256(spkiDer),
            ),
        )
        return store
    }

    private fun errorJson(code: String, message: String): String = JSONObject()
        .put("error", JSONObject().put("code", code).put("message", message))
        .toString()

    @Test
    fun parseRetryAfterSecondsAcceptsOnlyNonNegativeIntegersCappedAt120() {
        assertEquals(0L, parseRetryAfterSeconds("0"))
        assertEquals(0L, parseRetryAfterSeconds("000000000000000"))
        assertEquals(1L, parseRetryAfterSeconds("0000000000001"))
        assertEquals(5L, parseRetryAfterSeconds("5"))
        assertEquals(42L, parseRetryAfterSeconds(" 42 "))
        assertEquals(120L, parseRetryAfterSeconds("120"))
        assertEquals(120L, parseRetryAfterSeconds("000000000000120"))
        assertEquals(120L, parseRetryAfterSeconds("999"))
        assertEquals(120L, parseRetryAfterSeconds("000000000000999"))
        assertEquals(120L, parseRetryAfterSeconds("99999999999999999999999999999"))

        assertNull(parseRetryAfterSeconds(null))
        assertNull(parseRetryAfterSeconds(""))
        assertNull(parseRetryAfterSeconds("   "))
        assertNull(parseRetryAfterSeconds("-1"))
        assertNull(parseRetryAfterSeconds("+5"))
        assertNull(parseRetryAfterSeconds("1.5"))
        assertNull(parseRetryAfterSeconds("Wed, 21 Oct 2015 07:28:00 GMT"))
        assertNull(parseRetryAfterSeconds("5s"))
        assertNull(parseRetryAfterSeconds("5\r\nX-Injected: 1"))
    }

    @Test
    fun backoffFollowsScheduleHonorsRetryAfterAndResetsPerOperationOnly() {
        var nowMs = 1_000_000L
        val backoff = OperationBackoffController(
            clockMillis = { nowMs },
            jitterMillis = { 0L },
        )

        val expectedSec = listOf(2L, 4L, 8L, 16L, 32L, 60L, 60L)
        for (sec in expectedSec) {
            val d = backoff.recordTransientFailure("claim", retryAfterSeconds = null, nowMillis = nowMs)
            assertEquals(sec * 1_000L, d)
            nowMs += d
        }

        // Retry-After floor overrides smaller base delay, capped at 120s.
        val floorDelay = backoff.recordTransientFailure("challenge", retryAfterSeconds = 45L, nowMillis = nowMs)
        assertEquals(45_000L, floorDelay)
        val cappedDelay = backoff.recordTransientFailure("challenge", retryAfterSeconds = 999L, nowMillis = nowMs)
        assertEquals(120_000L, cappedDelay)

        // Strict reset rule: challenge success MUST NOT reset claim backoff.
        val claimFailureBefore = backoff.recordTransientFailure("claim", retryAfterSeconds = null, nowMillis = nowMs)
        assertEquals(60_000L, claimFailureBefore)
        backoff.recordSuccess("challenge")
        assertEquals(0L, backoff.remainingDelayMillis("challenge", nowMillis = nowMs))
        assertEquals(60_000L, backoff.remainingDelayMillis("claim", nowMillis = nowMs))
        val claimFailureAfter = backoff.recordTransientFailure("claim", retryAfterSeconds = null, nowMillis = nowMs)
        assertEquals(60_000L, claimFailureAfter)

        // Resetting claim clears only claim.
        val renewDelay = backoff.recordTransientFailure("renew", retryAfterSeconds = null, nowMillis = nowMs)
        assertEquals(2_000L, renewDelay)
        backoff.recordSuccess("claim")
        assertEquals(0L, backoff.remainingDelayMillis("claim", nowMillis = nowMs))
        assertEquals(2_000L, backoff.remainingDelayMillis("renew", nowMillis = nowMs))
    }

    @Test
    fun backoffAddsPositiveJitterAndDoesNotDropBelowRetryAfter() {
        val nowMs = 5_000L
        val backoff = OperationBackoffController(
            clockMillis = { nowMs },
            jitterMillis = { base -> base / 4 },
        )
        assertEquals(2_500L, backoff.recordTransientFailure("claim", retryAfterSeconds = null, nowMillis = nowMs))
        assertEquals(15_000L, backoff.recordTransientFailure("claim", retryAfterSeconds = 15L, nowMillis = nowMs))
    }

    @Test
    fun challengeTransientHttpStatusesDoNotLatchIdentityMismatch() = runBlocking {
        val now = Instant.parse("2026-12-28T14:00:00Z")
        val kp = generateP256KeyPair()
        val statuses = listOf(0, 408, 425, 429, 500, 503)

        for (status in statuses) {
            val store = seededStore(kp, now.plus(Duration.ofHours(2)).toString())
            val client = WorkerPairingClient(
                endpointBaseUrl = "http://127.0.0.1:8000",
                transport = AuthorizedHttpTransport { _, _, _, _, _, _ ->
                    if (status == 0) {
                        throw java.io.IOException("network down")
                    }
                    AuthHttpResponse(
                        statusCode = status,
                        body = errorJson("rate_limit_exceeded", "Too many requests; retry later"),
                        retryAfterSeconds = if (status == 429) 12L else null,
                    )
                },
                clock = { now },
            )
            val coord = WorkerAuthCoordinator(
                store = store,
                client = client,
                displayName = "Infinix",
                agentVersion = "0.1.0",
                clock = { now },
                requireCoordinatorIdentityVerification = true,
            )
            val res = coord.verifyCoordinatorIdentity()
            val transient = assertIs<CoordinatorVerifyResult.TransientError>(res, "status=$status should be transient")
            assertFalse(coord.coordinatorIdentityMismatch.value, "status=$status must not latch mismatch")
            if (status == 429) {
                assertEquals(12L, transient.retryAfterSeconds)
            }
        }
    }

    @Test
    fun badSignatureAndPinMismatchStillLatchIdentityMismatch() = runBlocking {
        val now = Instant.parse("2026-12-28T14:00:00Z")
        val kp = generateP256KeyPair()
        val otherKp = generateP256KeyPair()

        // Bad signature
        val storeBadSig = seededStore(kp, now.plus(Duration.ofHours(2)).toString())
        val badSigCoord = WorkerAuthCoordinator(
            store = storeBadSig,
            client = WorkerPairingClient(
                endpointBaseUrl = "http://127.0.0.1:8000",
                transport = AuthorizedHttpTransport { _, _, body, _, _, _ ->
                    val nonce = JSONObject(body!!).getString("nonce")
                    AuthHttpResponse(200, challengeResponseJson(kp, nonce, issuedAtUtc = now.toString(), tamperSignature = true).toString())
                },
                clock = { now },
            ),
            displayName = "Infinix",
            agentVersion = "0.1.0",
            clock = { now },
            requireCoordinatorIdentityVerification = true,
        )
        assertIs<CoordinatorVerifyResult.IdentityMismatch>(badSigCoord.verifyCoordinatorIdentity())
        assertTrue(badSigCoord.coordinatorIdentityMismatch.value)

        // Pin mismatch (different coordinator key)
        val storeBadPin = seededStore(kp, now.plus(Duration.ofHours(2)).toString())
        val badPinCoord = WorkerAuthCoordinator(
            store = storeBadPin,
            client = WorkerPairingClient(
                endpointBaseUrl = "http://127.0.0.1:8000",
                transport = AuthorizedHttpTransport { _, _, body, _, _, _ ->
                    val nonce = JSONObject(body!!).getString("nonce")
                    AuthHttpResponse(200, challengeResponseJson(otherKp, nonce, issuedAtUtc = now.toString()).toString())
                },
                clock = { now },
            ),
            displayName = "Infinix",
            agentVersion = "0.1.0",
            clock = { now },
            requireCoordinatorIdentityVerification = true,
        )
        assertIs<CoordinatorVerifyResult.IdentityMismatch>(badPinCoord.verifyCoordinatorIdentity())
        assertTrue(badPinCoord.coordinatorIdentityMismatch.value)
    }

    @Test
    fun backoffPersistsAcrossAuthenticatingBounceAndChallengeSuccessDoesNotResetRenewBackoff() = runBlocking {
        val now = Instant.parse("2026-12-28T14:00:00Z")
        var nowMs = 10_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        val kp = generateP256KeyPair()
        val store = seededStore(kp, now.plus(Duration.ofMinutes(2)).toString())
        var renewCalls = 0
        var challengeCalls = 0

        val coord = WorkerAuthCoordinator(
            store = store,
            client = WorkerPairingClient(
                endpointBaseUrl = "http://127.0.0.1:8000",
                transport = AuthorizedHttpTransport { _, url, body, _, _, _ ->
                    when {
                        url.endsWith("/api/v1/auth/challenge") -> {
                            challengeCalls += 1
                            val nonce = JSONObject(body!!).getString("nonce")
                            AuthHttpResponse(200, challengeResponseJson(kp, nonce, issuedAtUtc = now.toString()).toString())
                        }
                        url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                            200,
                            JSONObject()
                                .put("session_id", "sess-1")
                                .put("node_id", "android-test-0001")
                                .put("expires_at", now.plus(Duration.ofMinutes(2)).toString())
                                .put("status", "authenticated")
                                .put("protocol_version", "1.0.0")
                                .toString(),
                        )
                        url.endsWith("/api/v1/sessions/renew") -> {
                            renewCalls += 1
                            AuthHttpResponse(
                                statusCode = 429,
                                body = errorJson("rate_limit_exceeded", "Too many requests; retry later"),
                                retryAfterSeconds = if (renewCalls == 1) 1L else null,
                            )
                        }
                        else -> error("Unexpected url=$url")
                    }
                },
                clock = { now },
            ),
            displayName = "Infinix",
            agentVersion = "0.1.0",
            clock = { now },
            requireCoordinatorIdentityVerification = true,
            backoffController = backoff,
        )

        // First sync: challenge succeeds, renew gets 429 (base=2s, retryAfter=1s => 2s).
        val first = coord.syncWithCoordinatorOutcome()
        assertEquals(WorkerAuthState.PAIRED, first.state)
        assertTrue(first.transientRenewalFailure)
        assertEquals("tok-1-secret-1234567890", store.load().accessToken) // session preserved!
        assertEquals(2_000L, backoff.remainingDelayMillis(AuthBackoffOps.RENEW, nowMs))
        assertEquals(0L, backoff.remainingDelayMillis(AuthBackoffOps.CHALLENGE, nowMs))

        // Successful challenge alone must NOT reset renew backoff!
        assertIs<CoordinatorVerifyResult.Ok>(coord.verifyCoordinatorIdentity())
        assertEquals(2_000L, backoff.remainingDelayMillis(AuthBackoffOps.RENEW, nowMs))

        // Advance 2s and sync again -> hits renew 429 again, delay grows to 4s (not reset to 2s!).
        nowMs += 2_000L
        val second = coord.syncWithCoordinatorOutcome()
        assertEquals(WorkerAuthState.PAIRED, second.state)
        assertTrue(second.transientRenewalFailure)
        assertEquals(4_000L, backoff.remainingDelayMillis(AuthBackoffOps.RENEW, nowMs))
        assertTrue(challengeCalls >= 2)
        assertEquals(2, renewCalls)

        // Continue bouncing PAIRED -> AUTHENTICATING -> PAIRED: grows 8 -> 16 -> 32 -> 60s (no retry storm).
        for (expectedMs in listOf(8_000L, 16_000L, 32_000L, 60_000L, 60_000L)) {
            val step = backoff.remainingDelayMillis(AuthBackoffOps.RENEW, nowMs)
            nowMs += step
            val outcome = coord.syncWithCoordinatorOutcome()
            assertEquals(WorkerAuthState.PAIRED, outcome.state)
            assertEquals(expectedMs, backoff.remainingDelayMillis(AuthBackoffOps.RENEW, nowMs))
        }
    }

    @Test
    fun revocationStillClearsSessionImmediatelyEvenWhenBackoffActive() = runBlocking {
        val now = Instant.parse("2026-12-28T14:00:00Z")
        val nowMs = 50_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        backoff.recordTransientFailure(AuthBackoffOps.RENEW, retryAfterSeconds = 60L, nowMillis = nowMs)
        val kp = generateP256KeyPair()
        val store = seededStore(kp, now.plus(Duration.ofHours(2)).toString())

        val coord = WorkerAuthCoordinator(
            store = store,
            client = WorkerPairingClient(
                endpointBaseUrl = "http://127.0.0.1:8000",
                transport = AuthorizedHttpTransport { _, url, body, _, _, _ ->
                    when {
                        url.endsWith("/api/v1/auth/challenge") -> {
                            val nonce = JSONObject(body!!).getString("nonce")
                            AuthHttpResponse(200, challengeResponseJson(kp, nonce, issuedAtUtc = now.toString()).toString())
                        }
                        url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                            401,
                            errorJson("session_revoked", "Worker session has been revoked"),
                        )
                        else -> error("Unexpected url=$url")
                    }
                },
                clock = { now },
            ),
            displayName = "Infinix",
            agentVersion = "0.1.0",
            clock = { now },
            requireCoordinatorIdentityVerification = true,
            backoffController = backoff,
        )

        val outcome = coord.syncWithCoordinatorOutcome()
        assertEquals(WorkerAuthState.ACCESS_REVOKED, outcome.state)
        assertNull(store.load().accessToken)
    }

    @Test
    fun heartbeat429PreservesSessionAndRecordsBackoffWithoutClearingAuth() = runBlocking {
        val now = Instant.parse("2026-12-28T14:00:00Z")
        val nowMs = 20_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        val kp = generateP256KeyPair()
        val store = seededStore(kp, now.plus(Duration.ofHours(2)).toString())
        val coord = WorkerAuthCoordinator(
            store = store,
            client = WorkerPairingClient(
                endpointBaseUrl = "http://127.0.0.1:8000",
                transport = AuthorizedHttpTransport { _, url, body, _, _, _ ->
                    when {
                        url.endsWith("/api/v1/auth/challenge") -> {
                            val nonce = JSONObject(body!!).getString("nonce")
                            AuthHttpResponse(200, challengeResponseJson(kp, nonce, issuedAtUtc = now.toString()).toString())
                        }
                        url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                            200,
                            JSONObject()
                                .put("session_id", "sess-1")
                                .put("node_id", "android-test-0001")
                                .put("expires_at", now.plus(Duration.ofHours(2)).toString())
                                .put("status", "authenticated")
                                .put("protocol_version", "1.0.0")
                                .toString(),
                        )
                        url.endsWith("/profile") -> AuthHttpResponse(
                            200,
                            JSONObject().put("node", JSONObject().put("node_id", "android-test-0001")).toString(),
                        )
                        url.endsWith("/heartbeat") -> AuthHttpResponse(
                            429,
                            errorJson("rate_limit_exceeded", "Too many requests; retry later"),
                            retryAfterSeconds = 7L,
                        )
                        else -> error("Unexpected url=$url")
                    }
                },
                clock = { now },
            ),
            displayName = "Infinix",
            agentVersion = "0.1.0",
            clock = { now },
            requireCoordinatorIdentityVerification = true,
            backoffController = backoff,
        )

        val outcome = coord.syncWithCoordinatorOutcome()
        assertEquals(WorkerAuthState.AUTHENTICATED, outcome.state)
        assertEquals("tok-1-secret-1234567890", store.load().accessToken)
        assertEquals(7_000L, backoff.remainingDelayMillis(AuthBackoffOps.HEARTBEAT, nowMs))
    }

    @Test
    fun challengeSoftRejectionDoesNotResetChallengeBackoff() = runBlocking {
        val now = Instant.parse("2026-12-30T14:00:00Z")
        val nowMs = 100_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        val kp = generateP256KeyPair()
        val store = seededStore(kp, now.plus(Duration.ofHours(2)).toString())
        var step = 0

        val coord = WorkerAuthCoordinator(
            store = store,
            client = WorkerPairingClient(
                endpointBaseUrl = "http://127.0.0.1:8000",
                transport = AuthorizedHttpTransport { _, _, body, _, _, _ ->
                    step += 1
                    val nonce = JSONObject(body!!).getString("nonce")
                    if (step == 1) {
                        AuthHttpResponse(429, errorJson("rate_limit_exceeded", "Too many requests"), retryAfterSeconds = 10L)
                    } else if (step == 2) {
                        // HTTP 200 but stale timestamp (>300s skew) -> soft rejection, NOT Verified!
                        val staleTime = now.minus(Duration.ofMinutes(15)).toString()
                        AuthHttpResponse(200, challengeResponseJson(kp, nonce, issuedAtUtc = staleTime).toString())
                    } else {
                        AuthHttpResponse(200, challengeResponseJson(kp, nonce, issuedAtUtc = now.toString()).toString())
                    }
                },
                clock = { now },
            ),
            displayName = "Infinix",
            agentVersion = "0.1.0",
            clock = { now },
            requireCoordinatorIdentityVerification = true,
            backoffController = backoff,
        )

        // Step 1: 429 records 10s challenge backoff.
        assertIs<CoordinatorVerifyResult.TransientError>(coord.verifyCoordinatorIdentity())
        assertEquals(10_000L, backoff.remainingDelayMillis(AuthBackoffOps.CHALLENGE, nowMs))

        // Step 2: HTTP 200 with stale timestamp MUST NOT reset challenge backoff.
        assertIs<CoordinatorVerifyResult.IdentityMismatch>(coord.verifyCoordinatorIdentity())
        assertEquals(10_000L, backoff.remainingDelayMillis(AuthBackoffOps.CHALLENGE, nowMs))

        // Step 3: Valid signed challenge DOES reset challenge backoff.
        assertIs<CoordinatorVerifyResult.Ok>(coord.verifyCoordinatorIdentity())
        assertEquals(0L, backoff.remainingDelayMillis(AuthBackoffOps.CHALLENGE, nowMs))
    }

    @Test
    fun delayedAuthSyncSchedulerRunsOnceAfterBackoffAndCancelsImmediately() = runBlocking {
        val gate = kotlinx.coroutines.CompletableDeferred<Unit>()
        val scheduledDelay = kotlinx.coroutines.CompletableDeferred<Long>()
        val runs = java.util.concurrent.atomic.AtomicInteger(0)
        val scheduler = DelayedAuthSyncScheduler(
            delayFn = { ms ->
                scheduledDelay.complete(ms)
                gate.await()
            },
        )
        val scope = kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.SupervisorJob() + kotlinx.coroutines.Dispatchers.Default)
        try {
            // Multiple signals during backoff coalesce into ONE delayed sync.
            assertTrue(scheduler.schedule(scope, 5_000L) { runs.incrementAndGet() })
            assertFalse(scheduler.schedule(scope, 5_000L) { runs.incrementAndGet() })
            assertEquals(5_000L, scheduledDelay.await())
            assertEquals(0, runs.get())

            gate.complete(Unit)
            val ran = kotlinx.coroutines.CompletableDeferred<Unit>()
            // Wait deterministically for completion via join.
            scheduler.awaitCurrent()
            assertEquals(1, runs.get())
            ran.complete(Unit)

            // Cancel prevents pending sync from running (e.g., revocation bypass or disconnect).
            val cancelGate = kotlinx.coroutines.CompletableDeferred<Unit>()
            val cancelStarted = kotlinx.coroutines.CompletableDeferred<Unit>()
            val cancelScheduler = DelayedAuthSyncScheduler(
                delayFn = {
                    cancelStarted.complete(Unit)
                    cancelGate.await()
                },
            )
            assertTrue(cancelScheduler.schedule(scope, 60_000L) { runs.incrementAndGet() })
            cancelStarted.await()
            cancelScheduler.cancel()
            cancelScheduler.awaitCurrent()
            assertEquals(1, runs.get())
        } finally {
            scope.coroutineContext[kotlinx.coroutines.Job]?.cancel()
        }
    }

    @Test
    fun cancellableDelayCancelsPromptlyDuringBackoff() = runBlocking {
        val started = kotlinx.coroutines.CompletableDeferred<Unit>()
        val job = async {
            started.complete(Unit)
            delay(60_000L)
        }
        started.await()
        job.cancel()
        var cancelled = false
        try {
            job.await()
        } catch (_: CancellationException) {
            cancelled = true
        }
        assertTrue(cancelled)
    }
}
