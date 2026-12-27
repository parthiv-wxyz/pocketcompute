package com.pocketcompute.androidworker.ws

import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.time.Instant
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.json.JSONObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class WorkerWebSocketTest {
    private val testNodeId = "android-0123456789abcdef0123456789abcdef"
    private val testToken = "ws-bearer-secret-token-9876543210"

    @Test
    fun rfc6455AcceptVectorMatchesSpecification() {
        // RFC 6455 Section 1.3 official test vector.
        assertEquals(
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
            computeWebSocketAccept("dGhlIHNhbXBsZSBub25jZQ=="),
        )
    }

    @Test
    fun urlValidationEnforcesLoopbackWsAndForbidsQueryTokens() {
        val valid = validateLoopbackWebSocketUrl(
            "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId",
            testNodeId,
        )
        assertEquals("127.0.0.1", valid.host)
        assertEquals(8000, valid.port)
        assertEquals("/api/v1/ws/worker/$testNodeId", valid.path)

        assertEquals(
            "ws://localhost:8765/api/v1/ws/worker/$testNodeId",
            buildWorkerWebSocketUrl("http://localhost:8765", testNodeId),
        )

        val rejected = listOf(
            "wss://127.0.0.1:8000/api/v1/ws/worker/$testNodeId",
            "ws://192.168.1.50:8000/api/v1/ws/worker/$testNodeId",
            "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId?token=$testToken",
            "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId?access_token=$testToken",
            "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId?foo=bar",
            "ws://127.0.0.1:8000/api/v1/ws/worker/other-node",
            "ws://user:pass@127.0.0.1:8000/api/v1/ws/worker/$testNodeId",
            "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId#frag",
        )
        for (url in rejected) {
            assertFailsWith<IllegalArgumentException>("Expected rejection for $url") {
                validateLoopbackWebSocketUrl(url, testNodeId)
            }
        }
    }

    @Test
    fun loopbackServerHandshakeHeartbeatAckAndPingPong(): Unit = runBlocking {
        val observedRequestLine = CompletableDeferred<String>()
        val observedAuthHeader = CompletableDeferred<String?>()
        val observedPongPayload = CompletableDeferred<ByteArray>()
        val server = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val port = server.localPort

        val serverJob = launch(Dispatchers.IO) {
            server.accept().use { socket ->
                val input = socket.getInputStream()
                val out = socket.getOutputStream()
                val headers = readHttpHeaders(input)
                observedRequestLine.complete(headers.first)
                observedAuthHeader.complete(headers.second["authorization"])
                val key = headers.second["sec-websocket-key"]!!
                val accept = computeWebSocketAccept(key)
                out.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n" +
                            "Upgrade: websocket\r\n" +
                            "Connection: Upgrade\r\n" +
                            "Sec-WebSocket-Accept: $accept\r\n\r\n"
                        ).toByteArray(Charsets.US_ASCII),
                )
                out.flush()

                // Send connection.ready
                writeUnmaskedFrame(
                    out,
                    0x1,
                    JSONObject().apply {
                        put("message_id", "ready-1")
                        put("protocol_version", "1.0.0")
                        put("timestamp_utc", "2026-12-26T10:00:00Z")
                        put("type", "connection.ready")
                        put(
                            "payload",
                            JSONObject().apply {
                                put("node_id", testNodeId)
                                put("connection_id", "conn-1")
                                put("heartbeat_interval_seconds", "15")
                                put("idle_timeout_seconds", "90")
                            },
                        )
                    }.toString().toByteArray(Charsets.UTF_8),
                )

                // Read masked client heartbeat frame
                val hbFrame = readMaskedClientFrame(input)
                assertEquals(0x1, hbFrame.first)
                val hbJson = JSONObject(hbFrame.second.toString(Charsets.UTF_8))
                assertEquals("heartbeat", hbJson.getString("type"))
                val hbMessageId = hbJson.getString("message_id")

                // Send server Ping; verify client replies with masked Pong echoing payload
                val pingPayload = "ping-42".toByteArray(Charsets.UTF_8)
                writeUnmaskedFrame(out, 0x9, pingPayload)
                val pongFrame = readMaskedClientFrame(input)
                assertEquals(0xA, pongFrame.first)
                observedPongPayload.complete(pongFrame.second)

                // Send heartbeat.ack
                writeUnmaskedFrame(
                    out,
                    0x1,
                    JSONObject().apply {
                        put("message_id", "ack-1")
                        put("protocol_version", "1.0.0")
                        put("timestamp_utc", "2026-12-26T10:00:01Z")
                        put("type", "heartbeat.ack")
                        put(
                            "payload",
                            JSONObject().apply {
                                put("ack_message_id", hbMessageId)
                                put("status", "available")
                            },
                        )
                    }.toString().toByteArray(Charsets.UTF_8),
                )

                // Close cleanly
                writeCloseFrame(out, 1000, "done")
            }
        }

        try {
            val client = WorkerWebSocketClient(clock = { Instant.parse("2026-12-26T10:00:00Z") })
            val conn = client.connect(
                "ws://127.0.0.1:$port/api/v1/ws/worker/$testNodeId",
                testToken,
                testNodeId,
            )
            assertEquals("GET /api/v1/ws/worker/$testNodeId HTTP/1.1", withTimeout(2_000) { observedRequestLine.await() })
            assertFalse(observedRequestLine.await().contains(testToken))
            assertEquals("Bearer $testToken", withTimeout(2_000) { observedAuthHeader.await() })
            assertEquals(15, conn.ready.heartbeatIntervalSeconds)
            assertEquals(90, conn.ready.idleTimeoutSeconds)

            conn.sendHeartbeat("available", messageId = "hb-123")
            val ack = conn.readEvent()
            assertTrue(ack is WsServerEvent.HeartbeatAck)
            assertEquals("hb-123", ack.ack.ackMessageId)
            assertEquals("available", ack.ack.status)
            assertEquals("ping-42", withTimeout(2_000) { observedPongPayload.await() }.toString(Charsets.UTF_8))

            val closed = conn.readEvent()
            assertTrue(closed is WsServerEvent.Closed)
            assertEquals(1000, closed.disconnect.closeCode)
            conn.close()
        } finally {
            server.close()
            serverJob.join()
        }
    }

    @Test
    fun loopbackServerRejectsOversizedFrameAndParsesAuthCloseCodes(): Unit = runBlocking {
        // 1. Oversized frame (> 64 KiB)
        val oversizedServer = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val oversizedJob = launch(Dispatchers.IO) {
            oversizedServer.accept().use { socket ->
                val headers = readHttpHeaders(socket.getInputStream())
                val accept = computeWebSocketAccept(headers.second["sec-websocket-key"]!!)
                val out = socket.getOutputStream()
                out.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n" +
                            "Upgrade: websocket\r\n" +
                            "Connection: Upgrade\r\n" +
                            "Sec-WebSocket-Accept: $accept\r\n\r\n"
                        ).toByteArray(Charsets.US_ASCII),
                )
                out.flush()
                writeUnmaskedFrame(out, 0x1, ByteArray(MAX_WS_MESSAGE_BYTES + 1) { 'A'.code.toByte() })
            }
        }
        try {
            val client = WorkerWebSocketClient()
            val error = assertFailsWith<WsProtocolException> {
                client.connect(
                    "ws://127.0.0.1:${oversizedServer.localPort}/api/v1/ws/worker/$testNodeId",
                    testToken,
                    testNodeId,
                )
            }
            assertEquals(1009, error.closeCode)
        } finally {
            oversizedServer.close()
            oversizedJob.join()
        }

        // 2. Immediate Close 4401 session_expired / session_revoked
        for (reason in listOf("session_expired", "session_revoked")) {
            val closeServer = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
            val closeJob = launch(Dispatchers.IO) {
                closeServer.accept().use { socket ->
                    val headers = readHttpHeaders(socket.getInputStream())
                    val accept = computeWebSocketAccept(headers.second["sec-websocket-key"]!!)
                    val out = socket.getOutputStream()
                    out.write(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n" +
                                "Upgrade: websocket\r\n" +
                                "Connection: Upgrade\r\n" +
                                "Sec-WebSocket-Accept: $accept\r\n\r\n"
                            ).toByteArray(Charsets.US_ASCII),
                    )
                    out.flush()
                    writeCloseFrame(out, 4401, reason)
                }
            }
            try {
                val client = WorkerWebSocketClient()
                val ex = assertFailsWith<WsClosedBeforeReadyException> {
                    client.connect(
                        "ws://127.0.0.1:${closeServer.localPort}/api/v1/ws/worker/$testNodeId",
                        testToken,
                        testNodeId,
                    )
                }
                assertEquals(4401, ex.disconnect.closeCode)
                assertEquals(reason, ex.disconnect.reason)
            } finally {
                closeServer.close()
                closeJob.join()
            }
        }
    }

    @Test
    fun managerSingleFlightPreventsDuplicatesAndStopsCleanly(): Unit = runBlocking {
        val connectCount = AtomicInteger(0)
        val started = CompletableDeferred<Unit>()
        val closedFlag = AtomicBoolean(false)
        val readGate = CompletableDeferred<WsServerEvent>()

        val fakeConn = object : WebSocketConnection {
            override val ready = WsReadyInfo(testNodeId, "conn-1", heartbeatIntervalSeconds = 20)
            override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
            override suspend fun readEvent(): WsServerEvent = readGate.await()
            override fun close(code: Int, reason: String) {
                closedFlag.set(true)
                readGate.cancel()
            }
        }
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                connectCount.incrementAndGet()
                started.complete(Unit)
                fakeConn
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            delayFn = { delay(10_000) },
        )

        manager.start(this)
        manager.start(this)
        manager.start(this)
        withTimeout(1_000) { started.await() }
        assertEquals(1, connectCount.get())

        manager.stop()
        assertTrue(closedFlag.get())
        assertEquals(WorkerWebSocketState.DISCONNECTED, manager.state.value)
    }

    @Test
    fun managerStopsAutoReconnectOnExpiredAndRevokedAndRedactsToken(): Unit = runBlocking {
        val authSignals = CopyOnWriteArrayList<Pair<WorkerWebSocketState, String?>>()
        var attempts = 0
        val expiredManager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                attempts += 1
                throw WsClosedBeforeReadyException(WsDisconnect(4401, "session_expired"))
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            onAuthSignal = { state, reason -> authSignals += state to reason },
            delayFn = { delay(5) },
        )
        expiredManager.start(this)
        withTimeout(1_000) { while (expiredManager.state.value != WorkerWebSocketState.EXPIRED) delay(5) }
        delay(30)
        assertEquals(1, attempts)
        assertEquals(WorkerWebSocketState.EXPIRED to "session_expired", authSignals.single())
        assertFalse(expiredManager.message.value.orEmpty().contains(testToken))

        authSignals.clear()
        attempts = 0
        val revokedManager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                attempts += 1
                throw WsClosedBeforeReadyException(WsDisconnect(4401, "session_revoked"))
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            onAuthSignal = { state, reason -> authSignals += state to reason },
            delayFn = { delay(5) },
        )
        revokedManager.start(this)
        withTimeout(1_000) { while (revokedManager.state.value != WorkerWebSocketState.REVOKED) delay(5) }
        delay(30)
        assertEquals(1, attempts)
        assertEquals(WorkerWebSocketState.REVOKED to "session_revoked", authSignals.single())

        // Token never leaks in error messages from transient failures.
        val leakManager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                throw RuntimeException("failed with secret $testToken")
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            delayFn = { delay(10_000) },
        )
        leakManager.start(this)
        withTimeout(1_000) { while (leakManager.state.value != WorkerWebSocketState.RECONNECTING) delay(5) }
        assertFalse(leakManager.message.value.orEmpty().contains(testToken))
        assertNull(leakManager.lastHeartbeatAckAt.value)
        leakManager.stop()
    }

    @Test
    fun managerUsesBoundedExponentialBackoffAndPropagatesCancellation(): Unit = runBlocking {
        val recordedDelays = CopyOnWriteArrayList<Long>()
        val attempts = AtomicInteger(0)
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                if (attempts.incrementAndGet() >= 4) {
                    throw CancellationException("stop")
                }
                throw java.io.IOException("transient down")
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            initialBackoffMillis = 100L,
            maxBackoffMillis = 250L,
            delayFn = { ms -> recordedDelays += ms },
        )
        manager.start(this)
        withTimeout(1_000) { while (attempts.get() < 4) delay(5) }
        delay(20)
        assertEquals(listOf(100L, 200L, 250L), recordedDelays.toList())
        manager.stop()
    }

    @Test
    fun managerDeduplicatesStateEventsFiltersOtherNodesAndHandlesCoordinatorRestart(): Unit = runBlocking {
        val received = CopyOnWriteArrayList<WsStateEvent>()
        val events = ArrayDeque(
            listOf(
                WsServerEvent.StateEvent(WsStateEvent("worker.capabilities.updated", "inst-1", testNodeId, 2L, "e2")),
                WsServerEvent.StateEvent(WsStateEvent("worker.capabilities.updated", "inst-1", testNodeId, 2L, "e2-dup")),
                WsServerEvent.StateEvent(WsStateEvent("worker.capabilities.updated", "inst-1", testNodeId, 1L, "e1-stale")),
                WsServerEvent.StateEvent(WsStateEvent("worker.removed", "inst-1", "other-node-id", 3L, "e3-other")),
                WsServerEvent.StateEvent(WsStateEvent("worker.session.renewed", "inst-2", testNodeId, 1L, "e1-restart")),
                WsServerEvent.Closed(WsDisconnect(4401, "node unpaired")),
            ),
        )
        val authSignals = CopyOnWriteArrayList<Pair<WorkerWebSocketState, String?>>()
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                object : WebSocketConnection {
                    override val ready = WsReadyInfo(testNodeId, "conn-ev", heartbeatIntervalSeconds = 20)
                    override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                    override suspend fun readEvent(): WsServerEvent = events.removeFirst()
                    override fun close(code: Int, reason: String) = Unit
                }
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            onAuthSignal = { state, reason -> authSignals += state to reason },
            onStateEvent = { received += it },
            delayFn = { delay(5) },
        )

        manager.start(this)
        withTimeout(1_000) { while (manager.state.value != WorkerWebSocketState.REVOKED) delay(5) }
        assertEquals(listOf("e2", "e1-restart"), received.map { it.eventId })
        assertEquals("Worker removed by coordinator", manager.message.value)
        assertEquals(WorkerWebSocketState.REVOKED to "access_revoked", authSignals.single())
    }

    @Test
    fun loopbackServerParsesStateEventFrame(): Unit = runBlocking {
        val server = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val serverJob = launch(Dispatchers.IO) {
            server.accept().use { socket ->
                val headers = readHttpHeaders(socket.getInputStream())
                val accept = computeWebSocketAccept(headers.second["sec-websocket-key"]!!)
                val out = socket.getOutputStream()
                out.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n" +
                            "Upgrade: websocket\r\n" +
                            "Connection: Upgrade\r\n" +
                            "Sec-WebSocket-Accept: $accept\r\n\r\n"
                        ).toByteArray(Charsets.US_ASCII),
                )
                out.flush()
                writeUnmaskedFrame(
                    out,
                    0x1,
                    JSONObject().apply {
                        put("message_id", "ready-1")
                        put("protocol_version", "1.0.0")
                        put("timestamp_utc", "2026-12-26T10:00:00Z")
                        put("type", "connection.ready")
                        put("payload", JSONObject().apply {
                            put("node_id", testNodeId)
                            put("connection_id", "conn-1")
                        })
                    }.toString().toByteArray(Charsets.UTF_8),
                )
                writeUnmaskedFrame(
                    out,
                    0x1,
                    JSONObject().apply {
                        put("message_id", "ev-msg-1")
                        put("protocol_version", "1.0.0")
                        put("timestamp_utc", "2026-12-26T10:00:01Z")
                        put("type", "state.event")
                        put("payload", JSONObject().apply {
                            put("event_id", "evt-42")
                            put("event_type", "worker.capabilities.updated")
                            put("instance_id", "inst-abc")
                            put("node_id", testNodeId)
                            put("sequence", 7)
                        })
                    }.toString().toByteArray(Charsets.UTF_8),
                )
                writeCloseFrame(out, 1000, "done")
            }
        }
        try {
            val client = WorkerWebSocketClient()
            val conn = client.connect(
                "ws://127.0.0.1:${server.localPort}/api/v1/ws/worker/$testNodeId",
                testToken,
                testNodeId,
            )
            val event = conn.readEvent()
            assertTrue(event is WsServerEvent.StateEvent)
            assertEquals("worker.capabilities.updated", event.event.eventType)
            assertEquals("inst-abc", event.event.instanceId)
            assertEquals(testNodeId, event.event.nodeId)
            assertEquals(7L, event.event.sequence)
            assertEquals("evt-42", event.event.eventId)
            conn.close()
        } finally {
            server.close()
            serverJob.join()
        }
    }

    @Test
    fun coordinatorUnavailableInitiallyThenBecomesAvailable(): Unit = runBlocking {
        val attempts = AtomicInteger(0)
        val logs = CopyOnWriteArrayList<String>()
        val connectedGate = CompletableDeferred<Unit>()
        val readGate = CompletableDeferred<WsServerEvent>()
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                if (attempts.incrementAndGet() <= 2) {
                    throw java.io.IOException("Connection refused")
                }
                object : WebSocketConnection {
                    override val ready = WsReadyInfo(testNodeId, "conn-up", 20, 120, "inst-1")
                    override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                    override suspend fun readEvent(): WsServerEvent {
                        connectedGate.complete(Unit)
                        return readGate.await()
                    }
                    override fun close(code: Int, reason: String) {
                        readGate.cancel()
                    }
                }
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            initialBackoffMillis = 5L,
            maxBackoffMillis = 20L,
            delayFn = { delay(it) },
            logger = { logs += it },
        )

        manager.start(this)
        withTimeout(2_000) { connectedGate.await() }
        assertEquals(3, attempts.get())
        assertEquals(WorkerWebSocketState.CONNECTED, manager.state.value)
        assertTrue(logs.any { it.contains("stage=connected") && it.contains("instance_id=inst-1") })
        assertTrue(logs.none { it.contains(testToken) })
        manager.stop()
    }

    @Test
    fun coordinatorRestartChangesInstanceIdAndBackoffResets(): Unit = runBlocking {
        val attempts = AtomicInteger(0)
        val delays = CopyOnWriteArrayList<Long>()
        val logs = CopyOnWriteArrayList<String>()
        val reconnected = CompletableDeferred<Unit>()
        val readGate = CompletableDeferred<WsServerEvent>()
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                when (attempts.incrementAndGet()) {
                    1 -> object : WebSocketConnection {
                        override val ready = WsReadyInfo(testNodeId, "conn-1", 20, 120, "inst-old")
                        override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                        override suspend fun readEvent(): WsServerEvent =
                            WsServerEvent.Closed(WsDisconnect(1012, "service_restart"))
                        override fun close(code: Int, reason: String) = Unit
                    }
                    2 -> throw java.io.IOException("still restarting")
                    3 -> object : WebSocketConnection {
                        override val ready = WsReadyInfo(testNodeId, "conn-2", 20, 120, "inst-new")
                        override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                        override suspend fun readEvent(): WsServerEvent {
                            reconnected.complete(Unit)
                            return WsServerEvent.Closed(WsDisconnect(1000, "second_drop"))
                        }
                        override fun close(code: Int, reason: String) = Unit
                    }
                    else -> object : WebSocketConnection {
                        override val ready = WsReadyInfo(testNodeId, "conn-3", 20, 120, "inst-new")
                        override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                        override suspend fun readEvent(): WsServerEvent = readGate.await()
                        override fun close(code: Int, reason: String) {
                            readGate.cancel()
                        }
                    }
                }
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            initialBackoffMillis = 10L,
            maxBackoffMillis = 100L,
            delayFn = { ms ->
                if (ms < 1_000L) delays += ms
                delay(1L)
            },
            logger = { logs += it },
        )

        manager.start(this)
        withTimeout(2_000) {
            reconnected.await()
            while (attempts.get() < 4) delay(5)
        }
        assertEquals(WorkerWebSocketState.CONNECTED, manager.state.value)
        // After conn-1 failed (10ms), attempt 2 failed (20ms), conn-2 succeeded -> backoff reset to 10ms.
        assertEquals(listOf(10L, 20L, 10L), delays.toList())
        assertTrue(logs.any { it.contains("stage=coordinator_instance_changed") && it.contains("previous=inst-old") && it.contains("current=inst-new") })
        assertTrue(logs.none { it.contains(testToken) })
        manager.stop()
    }

    @Test
    fun tcpConnectSucceedsButHandshakeFails503RetriesAndRecovers(): Unit = runBlocking {
        val attempts = AtomicInteger(0)
        val connected = CompletableDeferred<Unit>()
        val readGate = CompletableDeferred<WsServerEvent>()
        val logs = CopyOnWriteArrayList<String>()
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                if (attempts.incrementAndGet() == 1) {
                    throw WsHandshakeException(503, "WebSocket upgrade rejected with HTTP 503")
                }
                object : WebSocketConnection {
                    override val ready = WsReadyInfo(testNodeId, "conn-503-recover", 20, 120, "inst-1")
                    override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                    override suspend fun readEvent(): WsServerEvent {
                        connected.complete(Unit)
                        return readGate.await()
                    }
                    override fun close(code: Int, reason: String) {
                        readGate.cancel()
                    }
                }
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            initialBackoffMillis = 5L,
            maxBackoffMillis = 20L,
            delayFn = { delay(it) },
            logger = { logs += it },
        )

        manager.start(this)
        withTimeout(2_000) { connected.await() }
        assertEquals(2, attempts.get())
        assertEquals(WorkerWebSocketState.CONNECTED, manager.state.value)
        assertTrue(logs.any { it.contains("stage=handshake_error") && it.contains("http_status=503") })
        manager.stop()
    }

    @Test
    fun missingTokenReportsAuthenticationRequiredAndHandshake403TriggersAuthSignal(): Unit = runBlocking {
        val missingManager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ -> error("must not connect without token") },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { null },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            delayFn = { delay(5) },
        )
        missingManager.start(this)
        withTimeout(1_000) {
            while (missingManager.state.value != WorkerWebSocketState.AUTHENTICATION_REQUIRED) delay(5)
        }
        assertEquals(WorkerWebSocketState.AUTHENTICATION_REQUIRED, missingManager.state.value)

        val authSignals = CopyOnWriteArrayList<Pair<WorkerWebSocketState, String?>>()
        val logs = CopyOnWriteArrayList<String>()
        val rejectedManager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                throw WsHandshakeException(403, "WebSocket upgrade rejected with HTTP 403")
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            onAuthSignal = { state, reason -> authSignals += state to reason },
            delayFn = { delay(5) },
            logger = { logs += it },
        )
        rejectedManager.start(this)
        withTimeout(1_000) {
            while (rejectedManager.state.value != WorkerWebSocketState.REVOKED) delay(5)
        }
        assertEquals(WorkerWebSocketState.REVOKED to "http_403", authSignals.single())
        assertTrue(logs.any { it.contains("stage=handshake_rejected") && it.contains("http_status=403") })
        assertTrue(logs.none { it.contains(testToken) })
    }

    @Test
    fun oldDisconnectCannotOverwriteNewerConnectionAndManualStopPreventsReconnect(): Unit = runBlocking {
        val oldReadGate = CompletableDeferred<WsServerEvent>()
        val newReadGate = CompletableDeferred<WsServerEvent>()
        val attempts = AtomicInteger(0)
        val firstConnected = CompletableDeferred<Unit>()
        val secondConnected = CompletableDeferred<Unit>()
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                if (attempts.incrementAndGet() == 1) {
                    object : WebSocketConnection {
                        override val ready = WsReadyInfo(testNodeId, "conn-old", 20, 120, "inst-1")
                        override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                        override suspend fun readEvent(): WsServerEvent {
                            firstConnected.complete(Unit)
                            return oldReadGate.await()
                        }
                        override fun close(code: Int, reason: String) = Unit
                    }
                } else {
                    object : WebSocketConnection {
                        override val ready = WsReadyInfo(testNodeId, "conn-new", 20, 120, "inst-1")
                        override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                        override suspend fun readEvent(): WsServerEvent {
                            secondConnected.complete(Unit)
                            return newReadGate.await()
                        }
                        override fun close(code: Int, reason: String) {
                            newReadGate.cancel()
                        }
                    }
                }
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            initialBackoffMillis = 5L,
            maxBackoffMillis = 20L,
            delayFn = { delay(it) },
        )

        manager.start(this)
        withTimeout(1_000) { firstConnected.await() }
        manager.stop(resetState = true)
        assertEquals(WorkerWebSocketState.DISCONNECTED, manager.state.value)
        // Manual stop must not reconnect on its own.
        delay(50)
        assertEquals(1, attempts.get())

        manager.start(this)
        withTimeout(1_000) { secondConnected.await() }
        // Late disconnect from the superseded generation must not alter CONNECTED.
        oldReadGate.complete(WsServerEvent.Closed(WsDisconnect(4401, "session_revoked")))
        delay(30)
        assertEquals(WorkerWebSocketState.CONNECTED, manager.state.value)
        manager.stop(resetState = true)
        assertEquals(WorkerWebSocketState.DISCONNECTED, manager.state.value)
    }

    @Test
    fun stateEventSequenceResetsWhenInstanceChangesFromNull(): Unit = runBlocking {
        val received = CopyOnWriteArrayList<WsStateEvent>()
        val events = ArrayDeque(
            listOf(
                WsServerEvent.StateEvent(WsStateEvent("worker.capabilities.updated", null, testNodeId, 5L, "e5-null")),
                WsServerEvent.StateEvent(WsStateEvent("worker.session.renewed", "inst-2", testNodeId, 1L, "e1-inst2")),
                WsServerEvent.Closed(WsDisconnect(4401, "session_expired")),
            ),
        )
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                object : WebSocketConnection {
                    override val ready = WsReadyInfo(testNodeId, "conn-seq", 20)
                    override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                    override suspend fun readEvent(): WsServerEvent = events.removeFirst()
                    override fun close(code: Int, reason: String) = Unit
                }
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            onStateEvent = { received += it },
            delayFn = { delay(5) },
        )
        manager.start(this)
        withTimeout(1_000) { while (manager.state.value != WorkerWebSocketState.EXPIRED) delay(5) }
        assertEquals(listOf("e5-null", "e1-inst2"), received.map { it.eventId })
    }

    @Test
    fun clientRejectsCrlfTokenAndSendsCloseFrameAndManagerHandles4001Renewed(): Unit = runBlocking {
        val client = WorkerWebSocketClient()
        assertFailsWith<IllegalArgumentException> {
            client.connect(
                "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId",
                "bad\r\nX-Injected: 1",
                testNodeId,
            )
        }

        // Loopback server observes RFC 6455 Close opcode when client calls close().
        val observedCloseOpcode = CompletableDeferred<Int>()
        val server = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val serverJob = launch(Dispatchers.IO) {
            server.accept().use { socket ->
                val headers = readHttpHeaders(socket.getInputStream())
                val accept = computeWebSocketAccept(headers.second["sec-websocket-key"]!!)
                val out = socket.getOutputStream()
                out.write(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n" +
                            "Upgrade: websocket\r\n" +
                            "Connection: Upgrade\r\n" +
                            "Sec-WebSocket-Accept: $accept\r\n\r\n"
                        ).toByteArray(Charsets.US_ASCII),
                )
                out.flush()
                writeUnmaskedFrame(
                    out,
                    0x1,
                    JSONObject().apply {
                        put("message_id", "ready-close")
                        put("protocol_version", "1.0.0")
                        put("timestamp_utc", "2026-12-27T10:00:00Z")
                        put("type", "connection.ready")
                        put("payload", JSONObject().apply {
                            put("node_id", testNodeId)
                            put("connection_id", "conn-close")
                        })
                    }.toString().toByteArray(Charsets.UTF_8),
                )
                val closeFrame = readMaskedClientFrame(socket.getInputStream())
                observedCloseOpcode.complete(closeFrame.first)
            }
        }
        try {
            val conn = client.connect(
                "ws://127.0.0.1:${server.localPort}/api/v1/ws/worker/$testNodeId",
                testToken,
                testNodeId,
            )
            conn.close(1000, "bye")
            assertEquals(0x8, withTimeout(2_000) { observedCloseOpcode.await() })
        } finally {
            server.close()
            serverJob.join()
        }

        // Manager handles 4001 "session renewed" and fires onConnected on ready.
        var connectedCount = 0
        var allowConnect = true
        val signals = CopyOnWriteArrayList<Pair<WorkerWebSocketState, String?>>()
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                object : WebSocketConnection {
                    override val ready = WsReadyInfo(testNodeId, "conn-ren", 20)
                    override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                    override suspend fun readEvent(): WsServerEvent {
                        allowConnect = false
                        return WsServerEvent.Closed(WsDisconnect(4001, "session renewed"))
                    }
                    override fun close(code: Int, reason: String) = Unit
                }
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { allowConnect },
            onAuthSignal = { s, r -> signals += s to r },
            onConnected = { connectedCount += 1 },
            delayFn = { delay(5) },
        )
        manager.start(this)
        withTimeout(1_000) {
            while (manager.state.value != WorkerWebSocketState.DISCONNECTED || connectedCount == 0) delay(5)
        }
        assertEquals(1, connectedCount)
        assertEquals(WorkerWebSocketState.RECONNECTING to "session_renewed", signals.single())
    }

    @Test
    fun managerVerifiesCoordinatorBeforeEveryConnectAndStopsOnMismatchWithoutSendingToken(): Unit = runBlocking {
        val verifyAttempts = AtomicInteger(0)
        val connectAttempts = AtomicInteger(0)
        val signals = CopyOnWriteArrayList<Pair<WorkerWebSocketState, String?>>()
        val manager = WorkerWebSocketManager(
            connector = WebSocketConnector { _, _, _ ->
                if (connectAttempts.incrementAndGet() == 1) {
                    object : WebSocketConnection {
                        override val ready = WsReadyInfo(testNodeId, "conn-v1", 20)
                        override suspend fun sendHeartbeat(status: String, messageId: String) = Unit
                        override suspend fun readEvent(): WsServerEvent =
                            WsServerEvent.Closed(WsDisconnect(1012, "restart"))
                        override fun close(code: Int, reason: String) = Unit
                    }
                } else {
                    error("Must not open WS after coordinator identity mismatch")
                }
            },
            wsUrlProvider = { "ws://127.0.0.1:8000/api/v1/ws/worker/$testNodeId" },
            accessTokenProvider = { testToken },
            expectedNodeIdProvider = { testNodeId },
            canConnect = { true },
            verifyCoordinatorBeforeConnect = {
                when (verifyAttempts.incrementAndGet()) {
                    1 -> WsCoordinatorVerification.TransientError("restarting")
                    2 -> WsCoordinatorVerification.Ok
                    else -> WsCoordinatorVerification.IdentityMismatch("fingerprint changed")
                }
            },
            onAuthSignal = { s, r -> signals += s to r },
            initialBackoffMillis = 5L,
            maxBackoffMillis = 10L,
            delayFn = { delay(it) },
        )

        manager.start(this)
        withTimeout(2_000) {
            while (manager.state.value != WorkerWebSocketState.AUTH_FAILED) delay(5)
        }
        delay(30)
        assertEquals(3, verifyAttempts.get())
        assertEquals(1, connectAttempts.get(), "WS must only connect when challenge succeeded")
        assertEquals(WorkerWebSocketState.AUTH_FAILED to "coordinator_identity_mismatch", signals.single())
    }

    private fun readHttpHeaders(input: InputStream): Pair<String, Map<String, String>> {
        val out = ByteArrayOutputStream()
        var matched = 0
        while (true) {
            val b = input.read()
            if (b < 0) error("EOF reading headers")
            out.write(b)
            matched = when {
                (matched == 0 || matched == 2) && b == '\r'.code -> matched + 1
                (matched == 1 || matched == 3) && b == '\n'.code -> matched + 1
                b == '\r'.code -> 1
                else -> 0
            }
            if (matched == 4) break
        }
        val lines = out.toString(Charsets.ISO_8859_1.name()).split("\r\n").filter { it.isNotEmpty() }
        val headers = lines.drop(1).associate { line ->
            val idx = line.indexOf(':')
            line.substring(0, idx).trim().lowercase() to line.substring(idx + 1).trim()
        }
        return lines.first() to headers
    }

    private fun writeUnmaskedFrame(out: OutputStream, opcode: Int, payload: ByteArray) {
        out.write(0x80 or (opcode and 0x0F))
        when {
            payload.size <= 125 -> out.write(payload.size)
            payload.size <= 65_535 -> {
                out.write(126)
                out.write((payload.size ushr 8) and 0xFF)
                out.write(payload.size and 0xFF)
            }
            else -> {
                out.write(127)
                val len = payload.size.toLong()
                for (shift in 56 downTo 0 step 8) {
                    out.write(((len ushr shift) and 0xFFL).toInt())
                }
            }
        }
        out.write(payload)
        out.flush()
    }

    private fun writeCloseFrame(out: OutputStream, code: Int, reason: String) {
        val reasonBytes = reason.toByteArray(Charsets.UTF_8)
        val payload = ByteArray(2 + reasonBytes.size)
        payload[0] = ((code ushr 8) and 0xFF).toByte()
        payload[1] = (code and 0xFF).toByte()
        System.arraycopy(reasonBytes, 0, payload, 2, reasonBytes.size)
        writeUnmaskedFrame(out, 0x8, payload)
    }

    private fun readMaskedClientFrame(input: InputStream): Pair<Int, ByteArray> {
        val b0 = input.read()
        val b1 = input.read()
        assertTrue((b1 and 0x80) != 0, "Client frames MUST be masked per RFC 6455")
        val opcode = b0 and 0x0F
        val len7 = b1 and 0x7F
        val length = when (len7) {
            126 -> (input.read() shl 8) or input.read()
            127 -> {
                var v = 0L
                repeat(8) { v = (v shl 8) or input.read().toLong() }
                v.toInt()
            }
            else -> len7
        }
        val mask = ByteArray(4)
        var read = 0
        while (read < 4) read += input.read(mask, read, 4 - read)
        val payload = ByteArray(length)
        read = 0
        while (read < length) read += input.read(payload, read, length - read)
        for (i in 0 until length) {
            payload[i] = (payload[i].toInt() xor mask[i and 3].toInt()).toByte()
        }
        return opcode to payload
    }
}
