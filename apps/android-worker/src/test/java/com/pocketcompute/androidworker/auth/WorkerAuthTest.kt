package com.pocketcompute.androidworker.auth

import java.io.IOException
import java.time.Duration
import java.time.Instant
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNotEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

class WorkerAuthTest {
    private val sampleProfile = JSONObject().apply {
        put("os_name", "Android")
        put("os_version", "14")
        put("cpu_architecture", "arm64-v8a")
        put("logical_cores", 8)
        put("total_memory_bytes", 8_000_000_000L)
        put("available_memory_bytes", 4_000_000_000L)
    }

    private fun sampleProfileResponse(nodeId: String): String = JSONObject().apply {
        put("node", sampleNodeSummaryJson(nodeId))
        put("profile", sampleProfile)
    }.toString()

    private fun sampleNodeSummaryJson(nodeId: String): JSONObject = JSONObject().apply {
        put("node_id", nodeId)
        put("display_name", "Pixel Test")
        put("role", "worker")
        put("agent_version", "0.1.0")
        put("protocol_version", "1.0.0")
        put("status", "available")
        put("created_at", "2026-12-26T10:00:00Z")
    }

    private fun errorEnvelope(code: String, message: String): String = JSONObject().apply {
        put(
            "error",
            JSONObject().apply {
                put("code", code)
                put("message", message)
            },
        )
    }.toString()

    @Test
    fun inMemoryStoreGeneratesStableRandomNodeIdAndPreservesAcrossClears() {
        val storeA = InMemoryCredentialStore()
        val storeB = InMemoryCredentialStore()
        val nodeIdA = storeA.getOrCreateNodeId()
        val nodeIdB = storeB.getOrCreateNodeId()

        assertTrue(nodeIdA.matches(Regex("^android-[0-9a-f]{32}$")))
        assertTrue(nodeIdB.matches(Regex("^android-[0-9a-f]{32}$")))
        assertNotEquals(nodeIdA, nodeIdB)
        assertEquals(nodeIdA, storeA.getOrCreateNodeId())

        storeA.save(
            WorkerCredentials(
                nodeId = nodeIdA,
                requestId = "req-1",
                claimToken = "claim-secret-1234567890",
                sessionId = "sess-1",
                accessToken = "access-secret-1234567890",
                sessionExpiresAt = "2026-12-27T10:00:00Z",
                pairingStatus = "pending",
            ),
        )
        storeA.clearPairing()
        val afterClearPairing = storeA.load()
        assertEquals(nodeIdA, afterClearPairing.nodeId)
        assertNull(afterClearPairing.requestId)
        assertNull(afterClearPairing.claimToken)
        assertNull(afterClearPairing.pairingStatus)
        assertEquals("access-secret-1234567890", afterClearPairing.accessToken)

        storeA.clearSession()
        val afterClearSession = storeA.load()
        assertEquals(nodeIdA, afterClearSession.nodeId)
        assertNull(afterClearSession.sessionId)
        assertNull(afterClearSession.accessToken)
        assertNull(afterClearSession.sessionExpiresAt)
    }

    @Test
    fun fullPairingLifecycleDeletesClaimTokenAndAuthenticatesAndUploadsProfileOnce() = runBlocking {
        val now = Instant.parse("2026-12-26T10:00:00Z")
        val expiresAt = now.plus(Duration.ofHours(2)).toString()
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        var statusStep = 0
        var profileUploads = 0
        var heartbeats = 0
        val recordedCalls = mutableListOf<String>()

        val transport = AuthorizedHttpTransport { method, url, body, headers, _, _ ->
            recordedCalls += "$method $url"
            when {
                url.endsWith("/api/v1/pair/request") -> {
                    val req = JSONObject(body!!)
                    assertEquals(nodeId, req.getJSONObject("node").getString("node_id"))
                    assertTrue(req.has("capability_profile"))
                    AuthHttpResponse(
                        201,
                        JSONObject().apply {
                            put("request_id", "req-1")
                            put("node_id", nodeId)
                            put("status", "pending")
                            put("expires_at", expiresAt)
                            put("claim_token", "claim-token-super-secret-001")
                        }.toString(),
                    )
                }
                url.endsWith("/api/v1/pair/status") -> {
                    statusStep += 1
                    val status = if (statusStep == 1) "pending" else "approved"
                    AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("request_id", "req-1")
                            put("node_id", nodeId)
                            put("status", status)
                            put("expires_at", expiresAt)
                        }.toString(),
                    )
                }
                url.endsWith("/api/v1/pair/claim") -> {
                    val req = JSONObject(body!!)
                    assertEquals("claim-token-super-secret-001", req.getString("claim_token"))
                    AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("request_id", "req-1")
                            put("node_id", nodeId)
                            put("status", "claimed")
                            put(
                                "session",
                                JSONObject().apply {
                                    put("session_id", "sess-1")
                                    put("expires_at", expiresAt)
                                },
                            )
                            put("access_token", "access-token-super-secret-001")
                        }.toString(),
                    )
                }
                url.endsWith("/api/v1/sessions/me") -> {
                    assertEquals("Bearer access-token-super-secret-001", headers["Authorization"])
                    AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("session_id", "sess-1")
                            put("node_id", nodeId)
                            put("expires_at", expiresAt)
                            put("status", "authenticated")
                            put("protocol_version", "1.0.0")
                        }.toString(),
                    )
                }
                url.endsWith("/api/v1/nodes/$nodeId/profile") -> {
                    profileUploads += 1
                    assertEquals("Bearer access-token-super-secret-001", headers["Authorization"])
                    AuthHttpResponse(200, sampleProfileResponse(nodeId))
                }
                url.endsWith("/api/v1/nodes/$nodeId/heartbeat") -> {
                    heartbeats += 1
                    val hb = JSONObject(body!!)
                    assertEquals("heartbeat", hb.getString("type"))
                    assertEquals("1.0.0", hb.getString("protocol_version"))
                    assertTrue(hb.getString("message_id").isNotBlank())
                    Instant.parse(hb.getString("timestamp_utc"))
                    Instant.parse(hb.getJSONObject("payload").getString("sent_at"))
                    AuthHttpResponse(200, sampleNodeSummaryJson(nodeId).toString())
                }
                else -> error("Unexpected request: $method $url")
            }
        }

        val client = WorkerPairingClient("http://127.0.0.1:8000", transport, clock = { now })
        val coordinator = WorkerAuthCoordinator(
            store = store,
            client = client,
            displayName = "Pixel Test",
            agentVersion = "0.1.0",
            capabilityProfileProvider = { sampleProfile },
            clock = { now },
            requireCoordinatorIdentityVerification = false,
        )

        coordinator.initialize()
        assertEquals(WorkerAuthState.UNPAIRED, coordinator.state.value)

        assertEquals(WorkerAuthState.PAIRING_PENDING, coordinator.requestPairing())
        assertNotNull(store.load().claimToken)

        assertEquals(WorkerAuthState.PAIRING_PENDING, coordinator.syncWithCoordinator())
        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.syncWithCoordinator())

        // claimToken and requestId MUST be deleted after claim succeeds.
        val credsAfterClaim = store.load()
        assertNull(credsAfterClaim.claimToken)
        assertNull(credsAfterClaim.requestId)
        assertEquals("access-token-super-secret-001", credsAfterClaim.accessToken)
        assertEquals("sess-1", credsAfterClaim.sessionId)
        assertEquals(1, profileUploads)

        // Subsequent sync verifies session and sends heartbeat without re-uploading profile.
        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.syncWithCoordinator())
        assertEquals(1, profileUploads)
        assertEquals(1, heartbeats)
    }

    @Test
    fun pairingRejectionClearsPairingAndSetsRejectedState() = runBlocking {
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                requestId = "req-rej",
                claimToken = "claim-token-rejected-123456",
                pairingStatus = "pending",
            ),
        )
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(
                    200,
                    JSONObject().apply {
                        put("request_id", "req-rej")
                        put("node_id", nodeId)
                        put("status", "rejected")
                        put("expires_at", "2026-12-26T12:00:00Z")
                    }.toString(),
                )
            },
        )
        val coordinator = WorkerAuthCoordinator(store, client, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.PAIRING_REJECTED, coordinator.syncWithCoordinator())
        assertNull(store.load().claimToken)
        assertNull(store.load().requestId)
    }

    @Test
    fun pairingExpiryClearsPairingAndReturnsUnpairedWithExpiryMessage() = runBlocking {
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                requestId = "req-exp",
                claimToken = "claim-token-expired-123456",
                pairingStatus = "pending",
            ),
        )
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(
                    200,
                    JSONObject().apply {
                        put("request_id", "req-exp")
                        put("node_id", nodeId)
                        put("status", "expired")
                        put("expires_at", "2026-12-26T09:00:00Z")
                    }.toString(),
                )
            },
        )
        val coordinator = WorkerAuthCoordinator(store, client, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.UNPAIRED, coordinator.syncWithCoordinator())
        assertNull(store.load().claimToken)
        assertTrue(coordinator.message.value!!.contains("expired", ignoreCase = true))
    }

    @Test
    fun reconnectPreservesTokenAndReauthenticatesWithoutRepairing() = runBlocking {
        val now = Instant.parse("2026-12-26T10:00:00Z")
        val expiresAt = now.plus(Duration.ofHours(1)).toString()
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-1",
                accessToken = "persisted-access-token-12345",
                sessionExpiresAt = expiresAt,
            ),
        )
        var pairRequestCount = 0
        var verifyCount = 0
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, _, _, _, _ ->
                when {
                    url.endsWith("/api/v1/pair/request") -> {
                        pairRequestCount += 1
                        AuthHttpResponse(500, "")
                    }
                    url.endsWith("/api/v1/sessions/me") -> {
                        verifyCount += 1
                        AuthHttpResponse(
                            200,
                            JSONObject().apply {
                                put("session_id", "sess-1")
                                put("node_id", nodeId)
                                put("expires_at", expiresAt)
                                put("status", "authenticated")
                                put("protocol_version", "1.0.0")
                            }.toString(),
                        )
                    }
                    url.endsWith("/api/v1/nodes/$nodeId/heartbeat") -> {
                        AuthHttpResponse(200, sampleNodeSummaryJson(nodeId).toString())
                    }
                    else -> error("Unexpected $url")
                }
            },
            clock = { now },
        )
        val coordinator = WorkerAuthCoordinator(store, client, "Pixel", "0.1.0", clock = { now }, requireCoordinatorIdentityVerification = false)

        coordinator.initialize()
        assertEquals(WorkerAuthState.PAIRED, coordinator.state.value)
        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.syncWithCoordinator())

        coordinator.onTransportDisconnected()
        assertEquals(WorkerAuthState.PAIRED, coordinator.state.value)
        assertEquals("persisted-access-token-12345", store.load().accessToken)
        assertEquals(nodeId, store.load().nodeId)

        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.syncWithCoordinator())
        assertEquals(0, pairRequestCount)
        assertEquals(2, verifyCount)
    }

    @Test
    fun sessionExpiredAndAccessRevokedClearSessionAndSetDistinctStates() = runBlocking {
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()

        store.save(WorkerCredentials(nodeId = nodeId, sessionId = "s1", accessToken = "tok-expired-123456789"))
        val expiredClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(401, errorEnvelope("session_expired", "Session has expired"))
            },
        )
        val expiredCoord = WorkerAuthCoordinator(store, expiredClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.SESSION_EXPIRED, expiredCoord.syncWithCoordinator())
        assertNull(store.load().accessToken)
        assertEquals(nodeId, store.load().nodeId)

        for (code in listOf("session_revoked", "access_revoked", "invalid_authentication")) {
            store.save(WorkerCredentials(nodeId = nodeId, sessionId = "s2", accessToken = "tok-revoked-123456789"))
            val revokedClient = WorkerPairingClient(
                "http://127.0.0.1:8000",
                AuthorizedHttpTransport { _, _, _, _, _, _ ->
                    AuthHttpResponse(401, errorEnvelope(code, "Session revoked"))
                },
            )
            val revokedCoord = WorkerAuthCoordinator(store, revokedClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
            assertEquals(WorkerAuthState.ACCESS_REVOKED, revokedCoord.syncWithCoordinator())
            assertNull(store.load().accessToken)
            assertEquals(nodeId, store.load().nodeId)
        }
    }

    @Test
    fun autoRenewalRotatesTokenWithinFiveMinutesOfExpiry() = runBlocking {
        val now = Instant.parse("2026-12-26T10:00:00Z")
        val soonExpiry = now.plus(Duration.ofMinutes(3)).toString()
        val renewedExpiry = now.plus(Duration.ofHours(2)).toString()
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-old",
                accessToken = "old-access-token-123456789",
                sessionExpiresAt = soonExpiry,
            ),
        )
        var renewCalled = false
        var heartbeatAuthHeader: String? = null
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, _, headers, _, _ ->
                when {
                    url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("session_id", "sess-old")
                            put("node_id", nodeId)
                            put("expires_at", soonExpiry)
                            put("status", "authenticated")
                            put("protocol_version", "1.0.0")
                        }.toString(),
                    )
                    url.endsWith("/api/v1/sessions/renew") -> {
                        renewCalled = true
                        assertEquals("Bearer old-access-token-123456789", headers["Authorization"])
                        AuthHttpResponse(
                            200,
                            JSONObject().apply {
                                put("node_id", nodeId)
                                put("status", "renewed")
                                put(
                                    "session",
                                    JSONObject().apply {
                                        put("session_id", "sess-new")
                                        put("expires_at", renewedExpiry)
                                    },
                                )
                                put("access_token", "new-access-token-987654321")
                            }.toString(),
                        )
                    }
                    url.endsWith("/api/v1/nodes/$nodeId/heartbeat") -> {
                        heartbeatAuthHeader = headers["Authorization"]
                        AuthHttpResponse(200, sampleNodeSummaryJson(nodeId).toString())
                    }
                    else -> error("Unexpected $url")
                }
            },
            clock = { now },
        )
        val coordinator = WorkerAuthCoordinator(store, client, "Pixel", "0.1.0", clock = { now }, requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.syncWithCoordinator())
        assertTrue(renewCalled)
        assertEquals("sess-new", store.load().sessionId)
        assertEquals("new-access-token-987654321", store.load().accessToken)
        assertEquals(renewedExpiry, coordinator.sessionExpiresAt.value)
        assertEquals("Bearer new-access-token-987654321", heartbeatAuthHeader)
    }

    @Test
    fun transientErrorsPreserveStoredToken() = runBlocking {
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-1",
                accessToken = "keep-this-token-123456789",
            ),
        )
        val ioClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ -> throw IOException("network unreachable") },
        )
        val coord = WorkerAuthCoordinator(store, ioClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.PAIRED, coord.syncWithCoordinator())
        assertEquals("keep-this-token-123456789", store.load().accessToken)

        val serverErrorClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(503, errorEnvelope("service_unavailable", "Try again later"))
            },
        )
        val coord2 = WorkerAuthCoordinator(store, serverErrorClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.PAIRED, coord2.syncWithCoordinator())
        assertEquals("keep-this-token-123456789", store.load().accessToken)
    }

    @Test
    fun clearLocalPairingClearsTokensAndPreservesNodeId() = runBlocking {
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                requestId = "req-1",
                claimToken = "claim-12345678901234567890",
                sessionId = "sess-1",
                accessToken = "access-12345678901234567890",
                sessionExpiresAt = "2026-12-27T00:00:00Z",
                pairingStatus = "approved",
            ),
        )
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ -> AuthHttpResponse(200, "{}") },
        )
        val coord = WorkerAuthCoordinator(store, client, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        coord.clearLocalPairing()
        assertEquals(WorkerAuthState.UNPAIRED, coord.state.value)
        assertNull(coord.sessionExpiresAt.value)
        val loaded = store.load()
        assertEquals(nodeId, loaded.nodeId)
        assertNull(loaded.requestId)
        assertNull(loaded.claimToken)
        assertNull(loaded.sessionId)
        assertNull(loaded.accessToken)
        assertNull(loaded.sessionExpiresAt)
        assertNull(loaded.pairingStatus)
    }

    @Test
    fun clientEnforcesLoopbackUrlsOnly() {
        val noop = AuthorizedHttpTransport { _, _, _, _, _, _ -> AuthHttpResponse(200, "{}") }
        // Valid loopback URLs
        WorkerPairingClient("http://127.0.0.1:8000", noop)
        WorkerPairingClient("http://localhost:8765/", noop)
        WorkerPairingClient("http://127.0.0.1", noop)

        // Rejected URLs
        val rejected = listOf(
            "http://192.168.1.10:8000",
            "http://10.0.0.5:8000",
            "http://example.com:8000",
            "https://127.0.0.1:8000",
            "http://user:pass@127.0.0.1:8000",
            "http://127.0.0.1:8000/api",
            "http://127.0.0.1:8000?debug=1",
            "http://127.0.0.1:8000#frag",
            "http://127.0.0.1:70000",
            "not a url",
        )
        for (url in rejected) {
            assertFailsWith<IllegalArgumentException>("Should reject URL: $url") {
                WorkerPairingClient(url, noop)
            }
        }
    }

    @Test
    fun clientEnforces64KiBResponseCapAndRejectsMalformedJson() = runBlocking {
        val oversized = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(200, "x".repeat(MAX_AUTH_RESPONSE_BODY_BYTES + 1))
            },
        )
        val oversizedResult = oversized.verifySession("tok-12345678901234567890")
        assertTrue(oversizedResult is AuthApiResult.Failure)
        assertEquals("response_too_large", oversizedResult.error.code)

        val malformed = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ -> AuthHttpResponse(200, "{broken-json") },
        )
        val malformedResult = malformed.verifySession("tok-12345678901234567890")
        assertTrue(malformedResult is AuthApiResult.Failure)
        assertEquals("invalid_response", malformedResult.error.code)

        val missingFields = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ -> AuthHttpResponse(200, "{}") },
        )
        val missingResult = missingFields.verifySession("tok-12345678901234567890")
        assertTrue(missingResult is AuthApiResult.Failure)
        assertEquals("invalid_response", missingResult.error.code)
    }

    @Test
    fun cancellationExceptionPropagatesThroughClientAndCoordinator(): Unit = runBlocking {
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(WorkerCredentials(nodeId = nodeId, sessionId = "s1", accessToken = "tok-cancel-123456789"))
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ -> throw CancellationException("cancelled") },
        )
        assertFailsWith<CancellationException> {
            client.verifySession("tok-cancel-123456789")
        }
        val coordinator = WorkerAuthCoordinator(store, client, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertFailsWith<CancellationException> {
            coordinator.syncWithCoordinator()
        }
        assertEquals("tok-cancel-123456789", store.load().accessToken)
    }

    @Test
    fun tokensAreNeverLeakedInErrorsStatusMessagesOrToString() = runBlocking {
        val claimSecret = "claim-ultra-secret-value-99999"
        val accessSecret = "access-ultra-secret-value-88888"

        val creds = WorkerCredentials(
            nodeId = "android-0123456789abcdef0123456789abcdef",
            requestId = "req-1",
            claimToken = claimSecret,
            sessionId = "sess-1",
            accessToken = accessSecret,
        )
        assertFalse(creds.toString().contains(claimSecret))
        assertFalse(creds.toString().contains(accessSecret))

        val pairInfo = PairRequestInfo("req-1", creds.nodeId, "pending", "2026-12-26T12:00:00Z", claimSecret)
        assertFalse(pairInfo.toString().contains(claimSecret))

        val grant = SessionGrant(creds.nodeId, "claimed", "sess-1", "2026-12-26T12:00:00Z", accessSecret, "req-1")
        assertFalse(grant.toString().contains(accessSecret))

        val store = InMemoryCredentialStore(initialNodeId = creds.nodeId)
        store.save(WorkerCredentials(nodeId = creds.nodeId, sessionId = "sess-1", accessToken = accessSecret))
        val leakingClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(500, errorEnvelope("server_error", "echoed $accessSecret and $claimSecret"))
            },
        )
        val result = leakingClient.verifySession(accessSecret)
        assertTrue(result is AuthApiResult.Failure)
        assertFalse(result.error.message.contains(accessSecret))

        val leakingClaimResult = leakingClient.claimPairing("req-1", creds.nodeId, claimSecret)
        assertTrue(leakingClaimResult is AuthApiResult.Failure)
        assertFalse(leakingClaimResult.error.message.contains(claimSecret))

        val coord = WorkerAuthCoordinator(store, leakingClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        coord.syncWithCoordinator()
        assertFalse(coord.message.value.orEmpty().contains(accessSecret))
    }

    @Test
    fun manualDisconnectWhileAuthenticatedPreservesSessionAndReconnectReauthenticates() = runBlocking {
        val now = Instant.parse("2026-12-26T10:00:00Z")
        val expiresAt = now.plus(Duration.ofHours(2)).toString()
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        var verifyCalls = 0
        var pairRequests = 0
        var seenCustomHeader: String? = null
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, _, headers, _, _ ->
                when {
                    url.endsWith("/api/v1/pair/request") -> {
                        pairRequests += 1
                        AuthHttpResponse(500, "")
                    }
                    url.endsWith("/api/v1/sessions/me") -> {
                        verifyCalls += 1
                        seenCustomHeader = headers["Authorization"]
                        AuthHttpResponse(
                            200,
                            JSONObject().apply {
                                put("session_id", "sess-manual")
                                put("node_id", nodeId)
                                put("expires_at", expiresAt)
                                put("status", "authenticated")
                                put("protocol_version", "1.0.0")
                            }.toString(),
                        )
                    }
                    url.endsWith("/api/v1/nodes/$nodeId/heartbeat") -> {
                        AuthHttpResponse(200, sampleNodeSummaryJson(nodeId).toString())
                    }
                    else -> error("Unexpected $url")
                }
            },
            clock = { now },
        )
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-manual",
                accessToken = "manual-disconnect-token-12345",
                sessionExpiresAt = expiresAt,
            ),
        )
        val coordinator = WorkerAuthCoordinator(store, client, "Pixel", "0.1.0", clock = { now }, requireCoordinatorIdentityVerification = false)
        coordinator.initialize()
        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.syncWithCoordinator())
        assertEquals("Bearer manual-disconnect-token-12345", seenCustomHeader)

        // Manual disconnect preserves token and nodeId, transitions to PAIRED.
        coordinator.onTransportDisconnected()
        assertEquals(WorkerAuthState.PAIRED, coordinator.state.value)
        assertEquals("manual-disconnect-token-12345", store.load().accessToken)
        assertEquals(nodeId, store.load().nodeId)

        // Subsequent USB reconnect re-authenticates seamlessly without re-pairing.
        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.syncWithCoordinator())
        assertEquals(0, pairRequests)
        assertEquals(2, verifyCalls)
    }

    @Test
    fun undecryptableClaimTokenClearsOrphanedPairingMetadataAndPreservesNodeIdAndSessions() {
        val nodeId = "android-0123456789abcdef0123456789abcdef"
        val backing = mutableMapOf(
            AndroidKeystoreCredentialStore.KEY_NODE_ID to nodeId,
            AndroidKeystoreCredentialStore.KEY_REQUEST_ID to "req-orphan",
            AndroidKeystoreCredentialStore.KEY_CLAIM_TOKEN to "corrupt-ciphertext",
            AndroidKeystoreCredentialStore.KEY_PAIRING_STATUS to "pending",
            AndroidKeystoreCredentialStore.KEY_SESSION_ID to "sess-existing",
            AndroidKeystoreCredentialStore.KEY_ACCESS_TOKEN to "valid-encrypted-access",
            AndroidKeystoreCredentialStore.KEY_SESSION_EXPIRES_AT to "2026-12-27T10:00:00Z",
            "unrelated_key" to "keep-me",
        )
        val loaded = AndroidKeystoreCredentialStore.loadCredentialsFromStore(
            nodeId = nodeId,
            readString = { key -> backing[key] },
            removeKeys = { keys -> keys.forEach { backing.remove(it) } },
            decryptValue = { value -> if (value == "valid-encrypted-access") "access-ok-123456" else null },
        )
        assertEquals(nodeId, loaded.nodeId)
        assertNull(loaded.claimToken)
        assertNull(loaded.requestId)
        assertNull(loaded.pairingStatus)
        assertFalse(backing.containsKey(AndroidKeystoreCredentialStore.KEY_CLAIM_TOKEN))
        assertFalse(backing.containsKey(AndroidKeystoreCredentialStore.KEY_REQUEST_ID))
        assertFalse(backing.containsKey(AndroidKeystoreCredentialStore.KEY_PAIRING_STATUS))
        assertEquals(nodeId, backing[AndroidKeystoreCredentialStore.KEY_NODE_ID])
        assertEquals("access-ok-123456", loaded.accessToken)
        assertEquals("sess-existing", loaded.sessionId)
        assertEquals("keep-me", backing["unrelated_key"])
    }

    @Test
    fun disconnectResetsStale409MessageWhenUnpairedButPreservesTerminalAuthMessages() = runBlocking {
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()

        // 1. UNPAIRED with stale 409 message -> resets message on disconnect.
        val conflictClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(
                    409,
                    errorEnvelope("pairing_request_exists", "An active pairing request already exists for this node"),
                )
            },
        )
        val unpairedCoord = WorkerAuthCoordinator(store, conflictClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        unpairedCoord.initialize()
        assertEquals(WorkerAuthState.UNPAIRED, unpairedCoord.requestPairing())
        assertTrue(unpairedCoord.message.value.orEmpty().contains("already exists"))
        unpairedCoord.onTransportDisconnected()
        assertEquals(WorkerAuthState.UNPAIRED, unpairedCoord.state.value)
        assertEquals("Not paired with coordinator", unpairedCoord.message.value)

        // 2. PAIRING_REJECTED message preserved across disconnect.
        store.save(WorkerCredentials(nodeId = nodeId, requestId = "req-r", claimToken = "claim-rej-1234567890", pairingStatus = "pending"))
        val rejectedClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(
                    200,
                    JSONObject().apply {
                        put("request_id", "req-r")
                        put("node_id", nodeId)
                        put("status", "rejected")
                        put("expires_at", "2026-12-27T10:00:00Z")
                    }.toString(),
                )
            },
        )
        val rejectedCoord = WorkerAuthCoordinator(store, rejectedClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.PAIRING_REJECTED, rejectedCoord.syncWithCoordinator())
        val rejectedMsg = rejectedCoord.message.value
        rejectedCoord.onTransportDisconnected()
        assertEquals(WorkerAuthState.PAIRING_REJECTED, rejectedCoord.state.value)
        assertEquals(rejectedMsg, rejectedCoord.message.value)

        // 3. SESSION_EXPIRED message preserved across disconnect.
        store.save(WorkerCredentials(nodeId = nodeId, sessionId = "s-exp", accessToken = "tok-exp-123456789"))
        val expiredClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(401, errorEnvelope("session_expired", "Session has expired"))
            },
        )
        val expiredCoord = WorkerAuthCoordinator(store, expiredClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.SESSION_EXPIRED, expiredCoord.syncWithCoordinator())
        val expiredMsg = expiredCoord.message.value
        expiredCoord.onTransportDisconnected()
        assertEquals(WorkerAuthState.SESSION_EXPIRED, expiredCoord.state.value)
        assertEquals(expiredMsg, expiredCoord.message.value)

        // 4. ACCESS_REVOKED message preserved across disconnect.
        store.save(WorkerCredentials(nodeId = nodeId, sessionId = "s-rev", accessToken = "tok-rev-123456789"))
        val revokedClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(401, errorEnvelope("session_revoked", "Session revoked"))
            },
        )
        val revokedCoord = WorkerAuthCoordinator(store, revokedClient, "Pixel", "0.1.0", requireCoordinatorIdentityVerification = false)
        assertEquals(WorkerAuthState.ACCESS_REVOKED, revokedCoord.syncWithCoordinator())
        val revokedMsg = revokedCoord.message.value
        revokedCoord.onTransportDisconnected()
        assertEquals(WorkerAuthState.ACCESS_REVOKED, revokedCoord.state.value)
        assertEquals(revokedMsg, revokedCoord.message.value)
    }

    @Test
    fun staleDisconnectCannotOverwriteAuthenticatedState() = runBlocking {
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        val expiresAt = Instant.parse("2026-12-27T12:00:00Z").toString()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-1",
                accessToken = "valid-session-token-123456",
                sessionExpiresAt = expiresAt,
            ),
        )
        val coordinator = WorkerAuthCoordinator(
            store = store,
            client = WorkerPairingClient(
                "http://127.0.0.1:8000",
                AuthorizedHttpTransport { _, url, _, _, _, _ ->
                    when {
                        url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                            200,
                            JSONObject().apply {
                                put("session_id", "sess-1")
                                put("node_id", nodeId)
                                put("expires_at", expiresAt)
                                put("status", "active")
                                put("protocol_version", "1.0.0")
                            }.toString(),
                        )
                        url.endsWith("/heartbeat") -> AuthHttpResponse(
                            200,
                            sampleNodeSummaryJson(nodeId).toString(),
                        )
                        else -> AuthHttpResponse(404, "{}")
                    }
                },
            ),
            displayName = "Test Worker",
            agentVersion = "0.1.0",
            clock = { Instant.parse("2026-12-27T10:00:00Z") },
            requireCoordinatorIdentityVerification = false,
        )
        coordinator.initialize()
        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.syncWithCoordinator())
        // Stale disconnect whose lifecycle generation has already advanced must be ignored.
        coordinator.onTransportDisconnected(shouldApply = { false })
        assertEquals(WorkerAuthState.AUTHENTICATED, coordinator.state.value)
        // Current disconnect still transitions cleanly to PAIRED while preserving credentials.
        coordinator.onTransportDisconnected(shouldApply = { true })
        assertEquals(WorkerAuthState.PAIRED, coordinator.state.value)
        assertEquals("valid-session-token-123456", store.load().accessToken)
    }

    @Test
    fun syncWithinRenewWindowDoesNotEmitAuthenticatedBeforeRenewalCompletes() = runBlocking {
        val now = Instant.parse("2026-12-27T10:00:00Z")
        val expiringSoon = now.plus(Duration.ofMinutes(2)).toString()
        val renewedExpiry = now.plus(Duration.ofHours(2)).toString()
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-old",
                accessToken = "old-token-1234567890",
                sessionExpiresAt = expiringSoon,
            ),
        )
        var stateDuringRenew: WorkerAuthState? = null
        lateinit var coordinator: WorkerAuthCoordinator
        coordinator = WorkerAuthCoordinator(
            store = store,
            client = WorkerPairingClient(
                "http://127.0.0.1:8000",
                AuthorizedHttpTransport { _, url, _, _, _, _ ->
                    when {
                        url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                            200,
                            JSONObject().apply {
                                put("session_id", "sess-old")
                                put("node_id", nodeId)
                                put("expires_at", expiringSoon)
                                put("status", "active")
                                put("protocol_version", "1.0.0")
                            }.toString(),
                        )
                        url.endsWith("/api/v1/sessions/renew") -> {
                            stateDuringRenew = coordinator.state.value
                            AuthHttpResponse(
                                200,
                                JSONObject().apply {
                                    put("node_id", nodeId)
                                    put("status", "active")
                                    put("access_token", "new-token-9876543210")
                                    put(
                                        "session",
                                        JSONObject().apply {
                                            put("session_id", "sess-new")
                                            put("expires_at", renewedExpiry)
                                        },
                                    )
                                }.toString(),
                            )
                        }
                        url.endsWith("/heartbeat") -> AuthHttpResponse(
                            200,
                            sampleNodeSummaryJson(nodeId).toString(),
                        )
                        else -> AuthHttpResponse(404, "{}")
                    }
                },
            ),
            displayName = "Test Worker",
            agentVersion = "0.1.0",
            clock = { now },
            requireCoordinatorIdentityVerification = false,
        )
        coordinator.initialize()
        val finalState = coordinator.syncWithCoordinator()
        assertEquals(WorkerAuthState.AUTHENTICATING, stateDuringRenew)
        assertEquals(WorkerAuthState.AUTHENTICATED, finalState)
        assertEquals("new-token-9876543210", store.load().accessToken)
        assertEquals("sess-new", store.load().sessionId)
    }

    private fun testKeyPair(): java.security.KeyPair =
        java.security.KeyPairGenerator.getInstance("EC").apply {
            initialize(java.security.spec.ECGenParameterSpec("secp256r1"))
        }.generateKeyPair()

    private fun challengeJsonResponse(
        keyPair: java.security.KeyPair,
        requestBody: String,
        issuedAtUtc: String,
        coordinatorId: String = "windows-coordinator",
    ): AuthHttpResponse {
        val nonce = JSONObject(requestBody).getString("nonce")
        val spkiDer = keyPair.public.encoded
        val spkiB64 = java.util.Base64.getEncoder().encodeToString(spkiDer)
        val fingerprint = computeSpkiFingerprintSha256(spkiDer)
        val signingBytes = buildChallengeSigningBytes(coordinatorId, nonce, issuedAtUtc)
        val sig = java.security.Signature.getInstance("SHA256withECDSA").apply {
            initSign(keyPair.private)
            update(signingBytes)
        }.sign()
        return AuthHttpResponse(
            200,
            JSONObject().apply {
                put("coordinator_id", coordinatorId)
                put("coordinator_public_key_spki_b64", spkiB64)
                put("coordinator_fingerprint_sha256", fingerprint)
                put("nonce", nonce)
                put("issued_at_utc", issuedAtUtc)
                put("signature_algorithm", SIGNATURE_ALGORITHM_ECDSA_P256_SHA256)
                put("signature_b64", java.util.Base64.getEncoder().encodeToString(sig))
            }.toString(),
        )
    }

    @Test
    fun legacyUnpinnedCredentialsRequireExplicitPinWithoutWipingOrSendingBearer() = runBlocking {
        val now = Instant.parse("2026-12-27T10:00:00Z")
        val expiresAt = now.plus(Duration.ofHours(2)).toString()
        val kp = testKeyPair()
        val expectedFp = computeSpkiFingerprintSha256(kp.public.encoded)
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-legacy",
                accessToken = "legacy-infinix-token-123456",
                sessionExpiresAt = expiresAt,
            ),
        )
        var bearerSent = false
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, body, headers, _, _ ->
                if (headers["Authorization"] != null) bearerSent = true
                when {
                    url.endsWith("/api/v1/auth/challenge") -> challengeJsonResponse(kp, body!!, now.toString())
                    url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("session_id", "sess-legacy")
                            put("node_id", nodeId)
                            put("expires_at", expiresAt)
                            put("status", "authenticated")
                            put("protocol_version", "1.0.0")
                        }.toString(),
                    )
                    url.endsWith("/heartbeat") -> AuthHttpResponse(200, sampleNodeSummaryJson(nodeId).toString())
                    else -> error("Unexpected $url")
                }
            },
            clock = { now },
        )
        val coord = WorkerAuthCoordinator(store, client, "Infinix", "0.1.0", clock = { now })
        coord.initialize()
        val syncState = coord.syncWithCoordinator()
        assertEquals(WorkerAuthState.PAIRED, syncState)
        assertFalse(bearerSent, "Must NOT send bearer token before explicit coordinator pin")
        assertTrue(coord.coordinatorTrustRequired.value)
        assertEquals(expectedFp, coord.pendingCoordinatorFingerprint.value)
        assertEquals("legacy-infinix-token-123456", store.load().accessToken)

        val pinnedOutcome = coord.trustAndPinCoordinator()
        assertEquals(WorkerAuthState.AUTHENTICATED, pinnedOutcome.state)
        assertTrue(bearerSent)
        assertFalse(coord.coordinatorTrustRequired.value)
        assertEquals(expectedFp, store.load().coordinatorFingerprintSha256)
    }

    @Test
    fun pinnedFingerprintMismatchRefusesBearerAndPreservesCredentials() = runBlocking {
        val now = Instant.parse("2026-12-27T10:00:00Z")
        val expiresAt = now.plus(Duration.ofHours(2)).toString()
        val pinnedKp = testKeyPair()
        val rogueKp = testKeyPair()
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-pinned",
                accessToken = "pinned-token-123456789",
                sessionExpiresAt = expiresAt,
                coordinatorPublicKeySpkiB64 = java.util.Base64.getEncoder().encodeToString(pinnedKp.public.encoded),
                coordinatorFingerprintSha256 = computeSpkiFingerprintSha256(pinnedKp.public.encoded),
            ),
        )
        var bearerSent = false
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, body, headers, _, _ ->
                if (headers["Authorization"] != null) bearerSent = true
                if (url.endsWith("/api/v1/auth/challenge")) {
                    challengeJsonResponse(rogueKp, body!!, now.toString())
                } else {
                    error("Should never call $url on identity mismatch")
                }
            },
            clock = { now },
        )
        val coord = WorkerAuthCoordinator(store, client, "Infinix", "0.1.0", clock = { now })
        coord.initialize()
        assertEquals(WorkerAuthState.PAIRED, coord.syncWithCoordinator())
        assertFalse(bearerSent)
        assertTrue(coord.coordinatorIdentityMismatch.value)
        assertEquals("pinned-token-123456789", store.load().accessToken)
        assertTrue(coord.message.value.orEmpty().contains("mismatch", ignoreCase = true))
    }

    @Test
    fun pairingExposesSasVerificationCodeAndPinsCoordinatorOnClaim() = runBlocking {
        val now = Instant.parse("2026-12-27T10:00:00Z")
        val expiresAt = now.plus(Duration.ofHours(2)).toString()
        val kp = testKeyPair()
        val spkiB64 = java.util.Base64.getEncoder().encodeToString(kp.public.encoded)
        val fp = computeSpkiFingerprintSha256(kp.public.encoded)
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        val claimToken = "claim-sas-secret-12345"
        val expectedSas = derivePairingVerificationCode("req-sas", nodeId, fp, sha256Hex(claimToken))
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, body, _, _, _ ->
                when {
                    url.endsWith("/api/v1/pair/request") -> AuthHttpResponse(
                        201,
                        JSONObject().apply {
                            put("request_id", "req-sas")
                            put("node_id", nodeId)
                            put("status", "pending")
                            put("expires_at", expiresAt)
                            put("claim_token", claimToken)
                            put("verification_code", expectedSas)
                            put("coordinator_public_key_spki_b64", spkiB64)
                            put("coordinator_fingerprint_sha256", fp)
                        }.toString(),
                    )
                    url.endsWith("/api/v1/pair/status") -> AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("request_id", "req-sas")
                            put("node_id", nodeId)
                            put("status", "approved")
                            put("expires_at", expiresAt)
                            put("verification_code", expectedSas)
                        }.toString(),
                    )
                    url.endsWith("/api/v1/auth/challenge") -> challengeJsonResponse(kp, body!!, now.toString())
                    url.endsWith("/api/v1/pair/claim") -> AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("request_id", "req-sas")
                            put("node_id", nodeId)
                            put("status", "claimed")
                            put("session", JSONObject().apply {
                                put("session_id", "sess-sas")
                                put("expires_at", expiresAt)
                            })
                            put("access_token", "access-sas-token-12345")
                        }.toString(),
                    )
                    else -> error("Unexpected $url")
                }
            },
            clock = { now },
        )
        val coord = WorkerAuthCoordinator(store, client, "Infinix", "0.1.0", clock = { now })
        assertEquals(WorkerAuthState.PAIRING_PENDING, coord.requestPairing())
        assertEquals(expectedSas, coord.verificationCode.value)
        assertEquals(fp, coord.pendingCoordinatorFingerprint.value)
        assertEquals(WorkerAuthState.AUTHENTICATED, coord.syncWithCoordinator())
        assertNull(coord.verificationCode.value)
        assertEquals(fp, store.load().coordinatorFingerprintSha256)
        assertNull(store.load().claimToken)
    }

    @Test
    fun pairingRejectsMismatchedSasOrMissingCoordinatorKeyAndSetsNonRetryingMismatchFlag() = runBlocking {
        val now = Instant.parse("2026-12-27T10:00:00Z")
        val expiresAt = now.plus(Duration.ofHours(2)).toString()
        val kp = testKeyPair()
        val spkiB64 = java.util.Base64.getEncoder().encodeToString(kp.public.encoded)
        val fp = computeSpkiFingerprintSha256(kp.public.encoded)

        // 1. Missing coordinator key fails closed.
        val store1 = InMemoryCredentialStore()
        val node1 = store1.getOrCreateNodeId()
        val missingKeyClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(
                    201,
                    JSONObject().apply {
                        put("request_id", "req-nokey")
                        put("node_id", node1)
                        put("status", "pending")
                        put("expires_at", expiresAt)
                        put("claim_token", "claim-nokey-12345")
                    }.toString(),
                )
            },
            clock = { now },
        )
        val coord1 = WorkerAuthCoordinator(store1, missingKeyClient, "Infinix", "0.1.0", clock = { now })
        assertEquals(WorkerAuthState.UNPAIRED, coord1.requestPairing())
        assertTrue(coord1.coordinatorIdentityMismatch.value)
        assertNull(store1.load().claimToken)

        // 2. Mismatched SAS fails closed without persisting pairing.
        val store2 = InMemoryCredentialStore()
        val node2 = store2.getOrCreateNodeId()
        val claim2 = "claim-badsas-12345"
        val realSas = derivePairingVerificationCode("req-badsas", node2, fp, sha256Hex(claim2))
        val wrongSas = if (realSas == "000-000") "999-999" else "000-000"
        val badSasClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ ->
                AuthHttpResponse(
                    201,
                    JSONObject().apply {
                        put("request_id", "req-badsas")
                        put("node_id", node2)
                        put("status", "pending")
                        put("expires_at", expiresAt)
                        put("claim_token", claim2)
                        put("verification_code", wrongSas)
                        put("coordinator_public_key_spki_b64", spkiB64)
                        put("coordinator_fingerprint_sha256", fp)
                    }.toString(),
                )
            },
            clock = { now },
        )
        val coord2 = WorkerAuthCoordinator(store2, badSasClient, "Infinix", "0.1.0", clock = { now })
        assertEquals(WorkerAuthState.UNPAIRED, coord2.requestPairing())
        assertTrue(coord2.coordinatorIdentityMismatch.value)
        assertNull(store2.load().claimToken)
        assertNull(coord2.verificationCode.value)

        // 3. verifyCoordinatorIdentity reports IdentityMismatch, sets flag, and clears on retry helper.
        val rogueKp = testKeyPair()
        store2.save(
            WorkerCredentials(
                nodeId = node2,
                sessionId = "sess-ws",
                accessToken = "tok-ws-pin-12345",
                sessionExpiresAt = expiresAt,
                coordinatorPublicKeySpkiB64 = spkiB64,
                coordinatorFingerprintSha256 = fp,
            ),
        )
        var useRogue = true
        val wsVerifyClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, body, _, _, _ ->
                challengeJsonResponse(if (useRogue) rogueKp else kp, body!!, now.toString())
            },
            clock = { now },
        )
        val coord3 = WorkerAuthCoordinator(store2, wsVerifyClient, "Infinix", "0.1.0", clock = { now })
        val mismatchResult = coord3.verifyCoordinatorIdentity()
        assertTrue(mismatchResult is CoordinatorVerifyResult.IdentityMismatch)
        assertTrue(coord3.coordinatorIdentityMismatch.value)

        coord3.clearIdentityMismatchForRetry()
        assertFalse(coord3.coordinatorIdentityMismatch.value)
        useRogue = false
        assertTrue(coord3.verifyCoordinatorIdentity() is CoordinatorVerifyResult.Ok)
        assertFalse(coord3.coordinatorIdentityMismatch.value)
    }

    @Test
    fun renewalPersistsIdempotencyKeyReusesOnRetryClearsOnConfirmAndBlocksAuthenticating() = runBlocking {
        val now = Instant.parse("2026-12-27T10:00:00Z")
        val expiringSoon = now.plus(Duration.ofMinutes(2)).toString()
        val renewedExpiry = now.plus(Duration.ofHours(2)).toString()
        val kp = testKeyPair()
        val fp = computeSpkiFingerprintSha256(kp.public.encoded)
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-old",
                accessToken = "old-token-retry-123456",
                sessionExpiresAt = expiringSoon,
                coordinatorPublicKeySpkiB64 = java.util.Base64.getEncoder().encodeToString(kp.public.encoded),
                coordinatorFingerprintSha256 = fp,
            ),
        )
        val seenKeys = mutableListOf<String?>()
        var stateDuringRenew: WorkerAuthState? = null
        var renewCalls = 0
        lateinit var coord: WorkerAuthCoordinator
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, body, headers, _, _ ->
                when {
                    url.endsWith("/api/v1/auth/challenge") -> challengeJsonResponse(kp, body!!, now.toString())
                    url.endsWith("/api/v1/sessions/renew") -> {
                        renewCalls += 1
                        stateDuringRenew = coord.state.value
                        val key = headers["X-Idempotency-Key"]
                        seenKeys += key
                        // Key MUST already be durably persisted before HTTP call.
                        assertEquals(key, store.load().pendingRenewalKey)
                        if (renewCalls == 1) {
                            throw IOException("lost response")
                        }
                        AuthHttpResponse(
                            200,
                            JSONObject().apply {
                                put("node_id", nodeId)
                                put("status", "renewed")
                                put("access_token", "new-token-retry-987654")
                                put("session", JSONObject().apply {
                                    put("session_id", "sess-new")
                                    put("expires_at", renewedExpiry)
                                })
                            }.toString(),
                        )
                    }
                    else -> error("Unexpected $url")
                }
            },
            clock = { now },
        )
        coord = WorkerAuthCoordinator(
            store = store,
            client = client,
            displayName = "Infinix",
            agentVersion = "0.1.0",
            clock = { now },
            idempotencyKeyGenerator = { "idem-key-${java.util.UUID.randomUUID()}" },
        )
        coord.initialize()
        val firstOutcome = coord.renewSessionNowOutcome()
        assertEquals(WorkerAuthState.AUTHENTICATING, stateDuringRenew)
        assertEquals(WorkerAuthState.PAIRED, firstOutcome.state)
        assertTrue(firstOutcome.transientRenewalFailure)
        assertEquals("old-token-retry-123456", store.load().accessToken)
        assertNotNull(store.load().pendingRenewalKey)

        val secondOutcome = coord.renewSessionNowOutcome()
        assertEquals(WorkerAuthState.AUTHENTICATED, secondOutcome.state)
        assertTrue(secondOutcome.tokenRotated)
        assertEquals("new-token-retry-987654", secondOutcome.activeAccessToken)
        assertEquals(seenKeys[0], seenKeys[1])
        assertNotNull(store.load().pendingRenewalKey)

        // WS connection.ready confirmation clears pendingRenewalKey.
        coord.confirmSessionFromWebSocket()
        assertNull(store.load().pendingRenewalKey)
        assertNull(store.load().pendingRenewalTokenHash)
    }

    @Test
    fun transientRenewalFailureDuringSyncDoesNotEmitAuthenticatedAndDelayedGrantIsStillSaved() = runBlocking {
        val now = Instant.parse("2026-12-27T10:00:00Z")
        val expiringSoon = now.plus(Duration.ofMinutes(2)).toString()
        val renewedExpiry = now.plus(Duration.ofHours(2)).toString()
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-old",
                accessToken = "old-token-sync-123456",
                sessionExpiresAt = expiringSoon,
            ),
        )
        val failClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, _, _, _, _ ->
                when {
                    url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("session_id", "sess-old")
                            put("node_id", nodeId)
                            put("expires_at", expiringSoon)
                            put("status", "authenticated")
                            put("protocol_version", "1.0.0")
                        }.toString(),
                    )
                    url.endsWith("/api/v1/sessions/renew") -> AuthHttpResponse(503, errorEnvelope("service_unavailable", "busy"))
                    else -> error("Should not send heartbeat/profile after transient renew failure: $url")
                }
            },
            clock = { now },
        )
        val failCoord = WorkerAuthCoordinator(store, failClient, "Pixel", "0.1.0", clock = { now }, requireCoordinatorIdentityVerification = false)
        val failOutcome = failCoord.syncWithCoordinatorOutcome()
        assertEquals(WorkerAuthState.PAIRED, failOutcome.state)
        assertTrue(failOutcome.transientRenewalFailure)
        assertEquals("old-token-sync-123456", store.load().accessToken)

        // Delayed grant when shouldApply becomes false still persists the new token.
        var apply = true
        val lateGrantClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, _, _, _, _ ->
                assertTrue(url.endsWith("/api/v1/sessions/renew"))
                apply = false
                AuthHttpResponse(
                    200,
                    JSONObject().apply {
                        put("node_id", nodeId)
                        put("status", "renewed")
                        put("access_token", "late-saved-token-999999")
                        put("session", JSONObject().apply {
                            put("session_id", "sess-late")
                            put("expires_at", renewedExpiry)
                        })
                    }.toString(),
                )
            },
            clock = { now },
        )
        val lateCoord = WorkerAuthCoordinator(store, lateGrantClient, "Pixel", "0.1.0", clock = { now }, requireCoordinatorIdentityVerification = false)
        lateCoord.initialize()
        lateCoord.renewSessionNowOutcome(shouldApply = { apply })
        assertEquals("late-saved-token-999999", store.load().accessToken)
        assertEquals(WorkerAuthState.AUTHENTICATING, lateCoord.state.value)
    }

    @Test
    fun corruptAccessTokenClearsOrphanedSessionMetadataAndPreservesCoordinatorPin() {
        val nodeId = "android-0123456789abcdef0123456789abcdef"
        val backing = mutableMapOf(
            AndroidKeystoreCredentialStore.KEY_NODE_ID to nodeId,
            AndroidKeystoreCredentialStore.KEY_SESSION_ID to "sess-orphan",
            AndroidKeystoreCredentialStore.KEY_ACCESS_TOKEN to "corrupt-enc",
            AndroidKeystoreCredentialStore.KEY_SESSION_EXPIRES_AT to "2026-12-27T12:00:00Z",
            AndroidKeystoreCredentialStore.KEY_PENDING_RENEWAL_KEY to "pending-key",
            AndroidKeystoreCredentialStore.KEY_PENDING_RENEWAL_TOKEN_HASH to "hash",
            AndroidKeystoreCredentialStore.KEY_COORDINATOR_PUBLIC_KEY_SPKI_B64 to "spki-keep",
            AndroidKeystoreCredentialStore.KEY_COORDINATOR_FINGERPRINT_SHA256 to "sha256:keep",
        )
        val loaded = AndroidKeystoreCredentialStore.loadCredentialsFromStore(
            nodeId = nodeId,
            readString = { backing[it] },
            removeKeys = { keys -> keys.forEach { backing.remove(it) } },
            decryptValue = { null },
        )
        assertNull(loaded.accessToken)
        assertNull(loaded.sessionId)
        assertNull(loaded.sessionExpiresAt)
        assertNull(loaded.pendingRenewalKey)
        assertNull(loaded.pendingRenewalTokenHash)
        assertEquals("spki-keep", loaded.coordinatorPublicKeySpkiB64)
        assertEquals("sha256:keep", loaded.coordinatorFingerprintSha256)
        assertFalse(backing.containsKey(AndroidKeystoreCredentialStore.KEY_SESSION_ID))
    }

    @Test
    fun pairingClientRejectsCrlfTokensAndSkipsUnchangedProfileUploadOnRenewal() = runBlocking {
        val client = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, _, _, _, _, _ -> error("must not send") },
        )
        assertFailsWith<IllegalArgumentException> {
            client.verifySession("bad\r\nX-Injected: true")
        }
        assertFailsWith<IllegalArgumentException> {
            client.renewSession("good-token", idempotencyKey = "bad\nkey")
        }

        val now = Instant.parse("2026-12-27T10:00:00Z")
        val expiresSoon = now.plus(Duration.ofMinutes(2)).toString()
        val renewedExpiry = now.plus(Duration.ofHours(2)).toString()
        val store = InMemoryCredentialStore()
        val nodeId = store.getOrCreateNodeId()
        store.save(
            WorkerCredentials(
                nodeId = nodeId,
                sessionId = "sess-1",
                accessToken = "tok-1-1234567890",
                sessionExpiresAt = expiresSoon,
            ),
        )
        var uploads = 0
        val uploadClient = WorkerPairingClient(
            "http://127.0.0.1:8000",
            AuthorizedHttpTransport { _, url, _, _, _, _ ->
                when {
                    url.endsWith("/api/v1/sessions/me") -> AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("session_id", "sess-1")
                            put("node_id", nodeId)
                            put("expires_at", expiresSoon)
                            put("status", "authenticated")
                            put("protocol_version", "1.0.0")
                        }.toString(),
                    )
                    url.endsWith("/api/v1/sessions/renew") -> AuthHttpResponse(
                        200,
                        JSONObject().apply {
                            put("node_id", nodeId)
                            put("status", "renewed")
                            put("access_token", "tok-2-1234567890")
                            put("session", JSONObject().apply {
                                put("session_id", "sess-2")
                                put("expires_at", renewedExpiry)
                            })
                        }.toString(),
                    )
                    url.endsWith("/profile") -> {
                        uploads += 1
                        AuthHttpResponse(200, sampleProfileResponse(nodeId))
                    }
                    url.endsWith("/heartbeat") -> AuthHttpResponse(200, sampleNodeSummaryJson(nodeId).toString())
                    else -> error("Unexpected $url")
                }
            },
            clock = { now },
        )
        val coord = WorkerAuthCoordinator(
            store = store,
            client = uploadClient,
            displayName = "Pixel",
            agentVersion = "0.1.0",
            capabilityProfileProvider = { sampleProfile },
            clock = { now },
            requireCoordinatorIdentityVerification = false,
        )
        assertEquals(WorkerAuthState.AUTHENTICATED, coord.syncWithCoordinator())
        assertEquals(1, uploads)
        assertEquals(WorkerAuthState.AUTHENTICATED, coord.syncWithCoordinator())
        assertEquals(1, uploads)
    }
}
