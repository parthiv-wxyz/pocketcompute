package com.pocketcompute.androidworker.connectivity

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class CoordinatorConnectivityTest {
    private val health = "{\"status\":\"ok\",\"protocol_version\":\"1.0.0\"}"
    private val realHandshake = """
        {"protocol_version":"1.0.0","coordinator_id":"windows-coordinator","role":"coordinator",
        "authentication_required":true,"supported_endpoints":["GET /health","GET /api/v1/handshake",
        "POST /api/v1/connectivity/announce"]}
    """.trimIndent()
    private val announcement = "{\"status\":\"connected\",\"coordinator_id\":\"windows-coordinator\",\"protocol_version\":\"1.0.0\"}"

    @Test
    fun endpointRejectsNonLoopbackInvalidPortsAndIdentities() {
        kotlin.test.assertFailsWith<IllegalArgumentException> { CoordinatorEndpoint("192.168.1.10", 8000) }
        kotlin.test.assertFailsWith<IllegalArgumentException> { CoordinatorEndpoint("127.0.0.1", 0) }
        kotlin.test.assertFailsWith<IllegalArgumentException> { CoordinatorEndpoint("127.0.0.1", 8000, "bad id") }
    }

    @Test
    fun exactRealHandshakeFixtureIsAccepted() = runBlocking {
        val requests = mutableListOf<String>()
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(port = 8765), WorkerIdentity("com.example.worker", "0.1.0", "android-id"),
            HttpTransport { method, url, body, _, _ ->
                requests += "$method $url"
                HttpResponse(200, when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> announcement
                })
            },
        )
        val result = client.connect()
        assertEquals(ConnectivityState.CONNECTED, result.state)
        assertEquals(3, requests.size)
    }

    @Test
    fun invalidHandshakeFieldsAndProtocolAreRejected() = runBlocking {
        val fixtures = listOf(
            "{}",
            realHandshake.replace("windows-coordinator", "other"),
            realHandshake.replace("coordinator\",", "worker\","),
            realHandshake.replace("1.0.0", "2.0.0"),
            realHandshake.replace("true", "\"true\""),
            realHandshake.replace("[\"GET /health\",\"GET /api/v1/handshake\",\n\"POST /api/v1/connectivity/announce\"]", "\"not-an-array\""),
        )
        for (fixture in fixtures) {
            val client = CoordinatorConnectivityClient(CoordinatorEndpoint(), WorkerIdentity("app", "version", "device"), HttpTransport { _, url, _, _, _ ->
                HttpResponse(200, if (url.endsWith("/health")) health else fixture)
            })
            assertEquals(ConnectivityState.FAILED, client.connect().state)
        }
    }

    @Test
    fun malformedJsonAndOversizedResponsesAreRejected() = runBlocking {
        val malformed = CoordinatorConnectivityClient(CoordinatorEndpoint(), WorkerIdentity("app", "version", "device"), HttpTransport { _, _, _, _, _ -> HttpResponse(200, "not-json") })
        assertEquals(ConnectivityState.FAILED, malformed.connect().state)
        val oversized = CoordinatorConnectivityClient(CoordinatorEndpoint(), WorkerIdentity("app", "version", "device"), HttpTransport { _, _, _, _, _ -> HttpResponse(200, "x".repeat(MAX_RESPONSE_BODY_BYTES + 1)) })
        assertEquals(1, oversized.connect().attempts)
    }

    @Test
    fun redirectsAndPermanent4xxDoNotRetryBut408429And5xxDo() = runBlocking {
        for (status in listOf(302, 400, 401)) {
            var calls = 0
            val client = CoordinatorConnectivityClient(CoordinatorEndpoint(), WorkerIdentity("app", "version", "device"), HttpTransport { _, _, _, _, _ -> calls++; HttpResponse(status, "") }, maxRetries = 2)
            assertEquals(1, client.connect().attempts)
            assertEquals(1, calls)
        }
        for (status in listOf(408, 429, 500)) {
            var calls = 0
            val client = CoordinatorConnectivityClient(CoordinatorEndpoint(), WorkerIdentity("app", "version", "device"), HttpTransport { _, _, _, _, _ -> calls++; HttpResponse(status, "") }, maxRetries = 2)
            assertEquals(3, client.connect().attempts)
            assertEquals(3, calls)
        }
    }

    @Test
    fun controlCharactersAreEscapedThroughAndroidJsonLibrary() {
        val encoded = JsonCodec.announcement(WorkerIdentity("app\u0000\u001f", "v\n", "device\r\t"))
        assertFalse(encoded.contains('\u0000'))
        assertTrue(encoded.contains("\\u0000"))
        assertTrue(encoded.contains("\\u001f"))
    }

    @Test
    fun cancellationBetween_each_request_never_reachesConnected() = runBlocking {
        for (cancelAfter in 1..3) {
            lateinit var client: CoordinatorConnectivityClient
            var calls = 0
            client = CoordinatorConnectivityClient(CoordinatorEndpoint(), WorkerIdentity("app", "version", "device"), HttpTransport { _, url, _, _, _ ->
                calls++
                val response = when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> announcement
                }
                if (calls == cancelAfter) client.disconnect()
                HttpResponse(200, response)
            })
            val job = launch { runCatching { client.connect() } }
            job.join()
            assertEquals(ConnectivityState.DISCONNECTED, client.state)
            assertFalse(calls > 0 && client.state == ConnectivityState.CONNECTED)
        }
    }

    @Test
    fun duplicateConnectionsAreRejectedAndViewModelStyleDisconnectIsSafe() = runBlocking {
        val gate = CompletableDeferred<Unit>()
        val client = CoordinatorConnectivityClient(CoordinatorEndpoint(), WorkerIdentity("app", "version", "device"), HttpTransport { _, _, _, _, _ -> gate.await(); HttpResponse(503, "") })
        val first = launch { runCatching { client.connect() } }
        delay(20)
        assertTrue(client.connect().error!!.contains("already in progress"))
        client.disconnect()
        gate.complete(Unit)
        first.cancel()
        first.join()
        assertEquals(ConnectivityState.DISCONNECTED, client.state)
    }
}
