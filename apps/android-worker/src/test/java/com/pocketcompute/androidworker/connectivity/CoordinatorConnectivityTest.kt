package com.pocketcompute.androidworker.connectivity

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.joinAll
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import java.io.ByteArrayInputStream
import java.io.IOException
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.util.Collections
import java.util.concurrent.CountDownLatch
import java.util.concurrent.CyclicBarrier
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNull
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
    fun all_http_failures_are_returned_to_the_single_monitor_retry_policy() = runBlocking {
        for (status in listOf(302, 400, 401, 408, 429, 500)) {
            var calls = 0
            val client = CoordinatorConnectivityClient(CoordinatorEndpoint(), WorkerIdentity("app", "version", "device"), HttpTransport { _, _, _, _, _ -> calls++; HttpResponse(status, "") })
            assertEquals(1, client.connect().attempts)
            assertEquals(1, calls)
            assertEquals(ConnectivityState.FAILED, client.state)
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
    fun lateResponseAfterDisconnectCannotRestoreConnectedState() = runBlocking {
        val requestStarted = CompletableDeferred<Unit>()
        val gate = CompletableDeferred<Unit>()
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/health")) {
                    requestStarted.complete(Unit)
                    gate.await()
                }
                HttpResponse(200, when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> announcement
                })
            },
        )
        val connection = launch(Dispatchers.Default) { runCatching { client.connect() } }
        withTimeout(1_000) { requestStarted.await() }
        client.disconnect()
        gate.complete(Unit)
        connection.join()
        assertEquals(ConnectivityState.DISCONNECTED, client.state)
    }

    @Test
    fun connectAndHealthCheckCannotOverlap() = runBlocking {
        val healthStarted = CompletableDeferred<Unit>()
        val healthRelease = CompletableDeferred<Unit>()
        val connectStarted = CompletableDeferred<Unit>()
        val connectRelease = CompletableDeferred<Unit>()
        val inFlight = AtomicInteger(0)
        val maxInFlight = AtomicInteger(0)
        val healthCalls = AtomicInteger(0)
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            HttpTransport { _, url, _, _, _ ->
                val current = inFlight.incrementAndGet()
                maxInFlight.accumulateAndGet(current, ::maxOf)
                try {
                    if (url.endsWith("/health")) {
                        val call = healthCalls.incrementAndGet()
                        if (call == 2) {
                            healthStarted.complete(Unit)
                            healthRelease.await()
                        } else if (call == 3) {
                            connectStarted.complete(Unit)
                            connectRelease.await()
                        }
                    }
                    HttpResponse(200, when {
                        url.endsWith("/health") -> health
                        url.endsWith("/handshake") -> realHandshake
                        else -> announcement
                    })
                } finally {
                    inFlight.decrementAndGet()
                }
            },
        )

        // Direction 1: connect() cannot overlap a held checkHealth().
        assertEquals(ConnectivityState.CONNECTED, client.connect().state)
        val healthJob = launch(Dispatchers.Default) { client.checkHealth() }
        withTimeout(1_000) { healthStarted.await() }
        val overlappingConnect = withContext(Dispatchers.Default) { client.connect() }
        assertTrue(overlappingConnect.error!!.contains("already in progress"))
        assertEquals(1, maxInFlight.get())
        healthRelease.complete(Unit)
        healthJob.join()
        assertEquals(ConnectivityState.CONNECTED, client.state)

        // Direction 2: checkHealth() cannot overlap a held connect().
        client.disconnect()
        val connectJob = launch(Dispatchers.Default) { runCatching { client.connect() } }
        withTimeout(1_000) { connectStarted.await() }
        val overlappingHealth = withContext(Dispatchers.Default) { client.checkHealth() }
        assertFalse(overlappingHealth)
        assertEquals(1, maxInFlight.get())
        client.disconnect()
        connectRelease.complete(Unit)
        connectJob.join()
        assertEquals(ConnectivityState.DISCONNECTED, client.state)
    }

    @Test
    fun staleHealthFailureCannotInvalidateNewerDisconnect() = runBlocking {
        val healthStarted = CompletableDeferred<Unit>()
        val healthRelease = CompletableDeferred<Unit>()
        val healthRequests = AtomicInteger(0)
        val cancelCalls = AtomicInteger(0)
        val transitions = Collections.synchronizedList(mutableListOf<ConnectivityState>())
        val transport = object : CancellableHttpTransport {
            override suspend fun request(method: String, url: String, body: String?, connectTimeoutMillis: Int, readTimeoutMillis: Int): HttpResponse {
                if (url.endsWith("/health")) {
                    val call = healthRequests.incrementAndGet()
                    if (call == 2) {
                        healthStarted.complete(Unit)
                        healthRelease.await()
                        return HttpResponse(500, "")
                    }
                }
                return HttpResponse(200, when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> announcement
                })
            }

            override fun cancel() {
                cancelCalls.incrementAndGet()
            }

            override fun close() = cancel()
        }
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            transport,
            onStateChanged = { transitions += it },
        )
        assertEquals(ConnectivityState.CONNECTED, client.connect().state)
        val checkResult = CompletableDeferred<Boolean>()
        val check = launch(Dispatchers.Default) { checkResult.complete(client.checkHealth()) }
        withTimeout(1_000) { healthStarted.await() }

        client.disconnect()
        val transitionsAfterDisconnect = transitions.size
        assertEquals(1, cancelCalls.get())

        healthRelease.complete(Unit)
        assertFalse(withTimeout(1_000) { checkResult.await() })
        check.join()

        assertEquals(ConnectivityState.DISCONNECTED, client.state)
        assertNull(client.lastError)
        assertEquals(1, cancelCalls.get())
        assertEquals(transitionsAfterDisconnect, transitions.size)
    }

    @Test
    fun monitorBoundaryTokenSurvivesRapidBackgroundForegroundRace() = runBlocking {
        val firstGate = CompletableDeferred<ConnectivityResult>()
        val secondGate = CompletableDeferred<ConnectivityResult>()
        val firstStarted = CompletableDeferred<Unit>()
        val secondStarted = CompletableDeferred<Unit>()
        val session = object : ConnectivitySession {
            @Volatile override var state = ConnectivityState.DISCONNECTED
            @Volatile override var lastError: String? = null
            val calls = AtomicInteger(0)

            override suspend fun connect(canStart: () -> Boolean): ConnectivityResult {
                if (!canStart()) return ConnectivityResult(ConnectivityState.DISCONNECTED, 0, "monitor inactive")
                val call = calls.incrementAndGet()
                return if (call == 1) {
                    firstStarted.complete(Unit)
                    firstGate.await()
                } else {
                    secondStarted.complete(Unit)
                    val result = secondGate.await()
                    if (canStart()) state = result.state
                    result
                }
            }

            override suspend fun checkHealth(canContinue: () -> Boolean): Boolean = canContinue()

            override fun disconnect() {
                state = ConnectivityState.DISCONNECTED
                firstGate.cancel()
            }
        }
        val monitor = CoordinatorConnectivityMonitor(session, ConnectivityMonitorConfig(healthPollIntervalMillis = 10_000, initialBackoffMillis = 60_000, maxBackoffMillis = 60_000))
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(1_000) { firstStarted.await() }
        monitor.setActive(false)
        monitor.setActive(true)
        withTimeout(1_000) { secondStarted.await() }
        secondGate.complete(ConnectivityResult(ConnectivityState.CONNECTED, 1))
        monitor.stop()
        assertEquals(2, session.calls.get())
        assertEquals(ConnectivityState.DISCONNECTED, session.state)
    }

    @Test
    fun concurrentMonitorStartsCreateOnePollingLoop() = runBlocking {
        val connectStarted = CompletableDeferred<Unit>()
        val connectRelease = CompletableDeferred<Unit>()
        val healthDone = CompletableDeferred<Unit>()
        val connectCalls = AtomicInteger(0)
        val inFlight = AtomicInteger(0)
        val maxInFlight = AtomicInteger(0)
        val session = object : ConnectivitySession {
            @Volatile override var state = ConnectivityState.DISCONNECTED
            @Volatile override var lastError: String? = null

            override suspend fun connect(canStart: () -> Boolean): ConnectivityResult {
                if (!canStart()) return ConnectivityResult(ConnectivityState.DISCONNECTED, 0, "inactive")
                val active = inFlight.incrementAndGet()
                maxInFlight.accumulateAndGet(active, ::maxOf)
                try {
                    connectCalls.incrementAndGet()
                    connectStarted.complete(Unit)
                    connectRelease.await()
                    state = ConnectivityState.CONNECTED
                    return ConnectivityResult(ConnectivityState.CONNECTED, 1)
                } finally {
                    inFlight.decrementAndGet()
                }
            }

            override suspend fun checkHealth(canContinue: () -> Boolean): Boolean {
                healthDone.complete(Unit)
                return canContinue()
            }

            override fun disconnect() {
                state = ConnectivityState.DISCONNECTED
            }
        }
        val monitor = CoordinatorConnectivityMonitor(
            session,
            ConnectivityMonitorConfig(healthPollIntervalMillis = 10, initialBackoffMillis = 5, maxBackoffMillis = 10),
        )
        val owner = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        val workerCount = 16
        val barrier = CyclicBarrier(workerCount)
        val failures = Collections.synchronizedList(mutableListOf<Throwable>())
        val starters = List(workerCount) {
            Thread {
                try {
                    barrier.await(2, TimeUnit.SECONDS)
                    monitor.start(owner)
                } catch (error: Throwable) {
                    failures += error
                }
            }.apply { start() }
        }
        starters.forEach { it.join(5_000) }
        assertTrue(failures.isEmpty(), "Unexpected starter failures: $failures")
        val activeChildrenAfterStart = owner.coroutineContext[Job]!!.children.count { it.isActive }
        assertEquals(1, activeChildrenAfterStart)

        monitor.setActive(true)
        withTimeout(1_000) { connectStarted.await() }
        assertEquals(1, connectCalls.get())
        assertEquals(1, maxInFlight.get())

        connectRelease.complete(Unit)
        withTimeout(1_000) { healthDone.await() }
        monitor.stop()
        owner.cancel()
        assertEquals(1, connectCalls.get())
        assertEquals(1, maxInFlight.get())
    }

    @Test
    fun monitorStopWhileWaitingDoesNotCloseOrTerminateUnexpectedly() = runBlocking {
        val session = FakeSession(connectResults = ArrayDeque(listOf(ConnectivityResult(ConnectivityState.CONNECTED, 1))))
        val monitor = CoordinatorConnectivityMonitor(session, ConnectivityMonitorConfig(healthPollIntervalMillis = 10_000, initialBackoffMillis = 1, maxBackoffMillis = 2))
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(1_000) { while (session.connectCalls == 0) delay(1) }
        monitor.stop()
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(1_000) { while (session.connectCalls < 2) delay(1) }
        monitor.stop()
        assertEquals(2, session.connectCalls)
    }

    @Test
    fun monitorPropagatesUsefulConnectionErrors() = runBlocking {
        val error = CompletableDeferred<String?>()
        val session = FakeSession(connectResults = ArrayDeque(listOf(ConnectivityResult(ConnectivityState.FAILED, 1, "coordinator refused connection"))))
        val monitor = CoordinatorConnectivityMonitor(
            session,
            ConnectivityMonitorConfig(healthPollIntervalMillis = 10_000, initialBackoffMillis = 10_000, maxBackoffMillis = 10_000),
            onError = { error.complete(it) },
        )
        monitor.start(this)
        monitor.setActive(true)
        assertEquals("coordinator refused connection", withTimeout(1_000) { error.await() })
        monitor.stop()
    }

    @Test
    fun repeatedTransportCancellationUsesOneBoundedWorkerAndIsCloseSafe() {
        val transports = List(4) { UrlConnectionTransport() }
        repeat(250) { index -> transports[index % transports.size].cancel() }
        val executor = HttpCancellationDispatcher.executor
        assertEquals(1, executor.maximumPoolSize)
        assertTrue(executor.queue.size <= 1)
        transports.forEach {
            it.close()
            it.cancel()
        }
    }

    @Test
    fun duplicateConnectionsAreRejectedAndViewModelStyleDisconnectIsSafe() = runBlocking {
        val requestStarted = CompletableDeferred<Unit>()
        val gate = CompletableDeferred<Unit>()
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            HttpTransport { _, _, _, _, _ ->
                requestStarted.complete(Unit)
                gate.await()
                HttpResponse(503, "")
            },
        )
        val first = launch(Dispatchers.Default) { runCatching { client.connect() } }
        withTimeout(1_000) { requestStarted.await() }
        assertTrue(client.connect().error!!.contains("already in progress"))
        client.disconnect()
        gate.complete(Unit)
        first.cancel()
        first.join()
        assertEquals(ConnectivityState.DISCONNECTED, client.state)
    }

    @Test
    fun monitorConnectsAutomaticallyAndPollsHealth() = runBlocking {
        val session = FakeSession(connectResults = ArrayDeque(listOf(ConnectivityResult(ConnectivityState.CONNECTED, 1))))
        val monitor = CoordinatorConnectivityMonitor(session, ConnectivityMonitorConfig(healthPollIntervalMillis = 20, initialBackoffMillis = 5, maxBackoffMillis = 20))
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(500) { while (session.healthCalls == 0) delay(5) }
        monitor.stop()
        assertEquals(1, session.connectCalls)
        assertTrue(session.healthCalls >= 1)
    }

    @Test
    fun monitorRetriesAfterUnavailableCoordinatorAndReconnectsWhenAvailable() = runBlocking {
        val session = FakeSession(connectResults = ArrayDeque(listOf(
            ConnectivityResult(ConnectivityState.FAILED, 1, "unavailable"),
            ConnectivityResult(ConnectivityState.CONNECTED, 1),
        )))
        val monitor = CoordinatorConnectivityMonitor(session, ConnectivityMonitorConfig(healthPollIntervalMillis = 1_000, initialBackoffMillis = 10, maxBackoffMillis = 20))
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(500) { while (session.connectCalls < 2) delay(5) }
        assertEquals(ConnectivityState.CONNECTED, session.state)
        monitor.stop()
    }

    @Test
    fun monitorReconnectsAfterHealthFailureCoordinatorRestart() = runBlocking {
        val session = FakeSession(
            connectResults = ArrayDeque(listOf(
                ConnectivityResult(ConnectivityState.CONNECTED, 1),
                ConnectivityResult(ConnectivityState.CONNECTED, 1),
            )),
            healthResults = ArrayDeque(listOf(false)),
        )
        val monitor = CoordinatorConnectivityMonitor(session, ConnectivityMonitorConfig(healthPollIntervalMillis = 10, initialBackoffMillis = 5, maxBackoffMillis = 10))
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(500) { while (session.connectCalls < 2) delay(5) }
        monitor.stop()
        assertTrue(session.healthCalls >= 1)
        assertEquals(2, session.connectCalls)
    }

    @Test
    fun foregroundResumeWakesHealthCheckImmediately() = runBlocking {
        val firstConnected = CompletableDeferred<Unit>()
        val healthCheckStarted = CompletableDeferred<Unit>()
        val secondConnectStarted = CompletableDeferred<Unit>()
        val connectCalls = AtomicInteger(0)
        val session = object : ConnectivitySession {
            @Volatile override var state = ConnectivityState.DISCONNECTED
            @Volatile override var lastError: String? = null
            override suspend fun connect(canStart: () -> Boolean): ConnectivityResult {
                if (!canStart()) return ConnectivityResult(ConnectivityState.DISCONNECTED, 0, "monitor inactive")
                val call = connectCalls.incrementAndGet()
                state = ConnectivityState.CONNECTED
                if (call == 1) firstConnected.complete(Unit) else secondConnectStarted.complete(Unit)
                return ConnectivityResult(ConnectivityState.CONNECTED, 1)
            }
            override suspend fun checkHealth(canContinue: () -> Boolean): Boolean {
                healthCheckStarted.complete(Unit)
                return canContinue()
            }
            override fun disconnect() {
                state = ConnectivityState.DISCONNECTED
            }
        }
        // Long poll and backoff intervals ensure timeouts would fail if waking did not work.
        val monitor = CoordinatorConnectivityMonitor(
            session,
            ConnectivityMonitorConfig(
                healthPollIntervalMillis = 60_000,
                initialBackoffMillis = 60_000,
                maxBackoffMillis = 60_000,
            ),
        )
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(1_000) { firstConnected.await() }

        // Idempotent foreground resume wakes the 60s health poll sleep immediately.
        monitor.setActive(true)
        withTimeout(1_000) { healthCheckStarted.await() }

        // Background + foreground resume wakes immediately and reconnects without waiting 60s.
        monitor.setActive(false)
        monitor.setActive(true)
        withTimeout(1_000) { secondConnectStarted.await() }
        monitor.stop()
        assertEquals(2, connectCalls.get())
    }

    @Test
    fun monitorStopCancelsPendingOperationAndDoesNotContinuePolling() = runBlocking {
        val gate = CompletableDeferred<ConnectivityResult>()
        val session = object : ConnectivitySession {
            override var state = ConnectivityState.DISCONNECTED
            override var lastError: String? = null
            var connectCalls = 0
            override suspend fun connect(canStart: () -> Boolean): ConnectivityResult {
                connectCalls++
                return gate.await()
            }
            override suspend fun checkHealth(canContinue: () -> Boolean): Boolean = true
            override fun disconnect() { state = ConnectivityState.DISCONNECTED; gate.cancel() }
        }
        val monitor = CoordinatorConnectivityMonitor(session, ConnectivityMonitorConfig(initialBackoffMillis = 5, maxBackoffMillis = 5))
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(500) { while (session.connectCalls == 0) delay(5) }
        monitor.stop()
        val callsAfterStop = session.connectCalls
        delay(30)
        assertEquals(callsAfterStop, session.connectCalls)
    }

    @Test
    fun monitorStartIsIdempotentAndPreventsDuplicatePollingLoops() = runBlocking {
        val session = FakeSession(connectResults = ArrayDeque(listOf(ConnectivityResult(ConnectivityState.CONNECTED, 1))))
        val monitor = CoordinatorConnectivityMonitor(session, ConnectivityMonitorConfig(healthPollIntervalMillis = 25, initialBackoffMillis = 5, maxBackoffMillis = 10))
        monitor.start(this)
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(500) { while (session.healthCalls < 2) delay(5) }
        monitor.stop()
        assertEquals(1, session.connectCalls)
    }

    @Test
    fun monitorBackoffIsBoundedAndIncreasesBetweenFailures() = runBlocking {
        val session = FakeSession(connectResults = ArrayDeque(List(4) { ConnectivityResult(ConnectivityState.FAILED, 1, "unavailable") }))
        val monitor = CoordinatorConnectivityMonitor(session, ConnectivityMonitorConfig(healthPollIntervalMillis = 1_000, initialBackoffMillis = 10, maxBackoffMillis = 20))
        monitor.start(this)
        delay(25)
        assertEquals(0, session.connectCalls)
        monitor.setActive(true)
        withTimeout(500) { while (session.connectCalls < 4) delay(5) }
        monitor.stop()
        assertTrue(session.connectTimes[1] - session.connectTimes[0] >= 5_000_000)
        assertTrue(session.connectTimes[2] - session.connectTimes[1] >= 10_000_000)
        assertTrue(session.connectTimes[3] - session.connectTimes[2] < 100_000_000)
    }

    @Test
    fun staleLifecycleGenerationNeverStartsOrPublishesConnectingOrConnected() = runBlocking {
        val transitions = Collections.synchronizedList(mutableListOf<ConnectivityState>())
        val transportCalls = AtomicInteger(0)
        val allowPublish = AtomicBoolean(true)
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            HttpTransport { _, url, _, _, _ ->
                transportCalls.incrementAndGet()
                val body = when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> {
                        // Simulate monitor becoming inactive right before CONNECTED is published.
                        allowPublish.set(false)
                        announcement
                    }
                }
                HttpResponse(200, body)
            },
            onStateChanged = { transitions += it },
        )

        // Inactive before entry: no transport calls, no state transitions.
        val inactive = client.connect(canStart = { false })
        assertEquals(ConnectivityState.DISCONNECTED, inactive.state)
        assertEquals(0, transportCalls.get())
        assertTrue(transitions.isEmpty())

        // Turns inactive between outer check and stateLock check: no CONNECTING published.
        val checksBeforeStart = AtomicInteger(0)
        val staleBeforeStart = client.connect(canStart = { checksBeforeStart.incrementAndGet() == 1 })
        assertEquals(ConnectivityState.DISCONNECTED, staleBeforeStart.state)
        assertEquals(0, transportCalls.get())
        assertTrue(transitions.isEmpty())

        // Turns inactive after final HTTP call before publishing CONNECTED.
        assertFailsWith<CancellationException> {
            client.connect(canStart = { allowPublish.get() })
        }
        assertFalse(transitions.contains(ConnectivityState.CONNECTED))
        assertEquals(ConnectivityState.CONNECTING, transitions.single())
    }

    @Test
    fun rapidForegroundBackgroundStopWithRealClientNeverDeadlocksOrPublishesStaleConnected() = runBlocking {
        val stopCompleted = AtomicBoolean(false)
        val postStopForbiddenTransitions = AtomicInteger(0)
        val transport = object : CancellableHttpTransport {
            override suspend fun request(method: String, url: String, body: String?, connectTimeoutMillis: Int, readTimeoutMillis: Int): HttpResponse {
                delay(2)
                return HttpResponse(200, when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> announcement
                })
            }
            override fun cancel() = Unit
            override fun close() = Unit
        }
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            transport,
            onStateChanged = { state ->
                if (stopCompleted.get() && (state == ConnectivityState.CONNECTING || state == ConnectivityState.RETRYING || state == ConnectivityState.CONNECTED)) {
                    postStopForbiddenTransitions.incrementAndGet()
                }
            },
        )
        val monitor = CoordinatorConnectivityMonitor(
            client,
            ConnectivityMonitorConfig(healthPollIntervalMillis = 5, initialBackoffMillis = 5, maxBackoffMillis = 10),
        )

        withTimeout(5_000) {
            val owner = CoroutineScope(SupervisorJob() + Dispatchers.Default)
            monitor.start(owner)
            val togglers = List(4) {
                owner.launch {
                    repeat(50) { iteration ->
                        monitor.setActive(iteration % 2 == 0)
                        delay(1)
                    }
                }
            }
            togglers.joinAll()
            monitor.stop()
            stopCompleted.set(true)
            delay(30)
            owner.cancel()
        }

        assertEquals(ConnectivityState.DISCONNECTED, client.state)
        assertEquals(0, postStopForbiddenTransitions.get())
    }

    @Test
    fun staleMonitorExceptionDoesNotDisconnectOrReportOnNewerGeneration() = runBlocking {
        val firstStarted = CompletableDeferred<Unit>()
        val firstRelease = CompletableDeferred<Unit>()
        val secondConnected = CompletableDeferred<Unit>()
        val calls = AtomicInteger(0)
        val disconnectCalls = AtomicInteger(0)
        val reportedErrors = Collections.synchronizedList(mutableListOf<String?>())
        val session = object : ConnectivitySession {
            @Volatile override var state = ConnectivityState.DISCONNECTED
            @Volatile override var lastError: String? = null

            override suspend fun connect(canStart: () -> Boolean): ConnectivityResult {
                val call = calls.incrementAndGet()
                return if (call == 1) {
                    firstStarted.complete(Unit)
                    firstRelease.await()
                    throw IllegalStateException("stale boom")
                } else {
                    state = ConnectivityState.CONNECTED
                    secondConnected.complete(Unit)
                    ConnectivityResult(ConnectivityState.CONNECTED, 1)
                }
            }

            override suspend fun checkHealth(canContinue: () -> Boolean): Boolean = canContinue()

            override fun disconnect() {
                disconnectCalls.incrementAndGet()
                state = ConnectivityState.DISCONNECTED
            }
        }
        val monitor = CoordinatorConnectivityMonitor(
            session,
            ConnectivityMonitorConfig(healthPollIntervalMillis = 60_000, initialBackoffMillis = 60_000, maxBackoffMillis = 60_000),
            onError = { reportedErrors += it },
        )
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(1_000) { firstStarted.await() }

        // Transition background -> foreground so generation 1 is stale.
        monitor.setActive(false)
        val disconnectsAfterBackground = disconnectCalls.get()
        monitor.setActive(true)
        firstRelease.complete(Unit)

        withTimeout(1_000) { secondConnected.await() }
        monitor.stop()
        assertFalse(reportedErrors.contains("stale boom"))
        assertEquals(disconnectsAfterBackground + 1, disconnectCalls.get())
    }

    @Test
    fun transportCancelDuringConnectionCreationPreventsRegistrationAndCleansUp() = runBlocking {
        val factoryEntered = CompletableDeferred<Unit>()
        val factoryRelease = CompletableDeferred<Unit>()
        val firstConnection = FakeHttpURLConnection(responseBody = health)
        val secondConnection = FakeHttpURLConnection(responseBody = health)
        val created = AtomicInteger(0)
        val transport = UrlConnectionTransport {
            if (created.incrementAndGet() == 1) {
                factoryEntered.complete(Unit)
                runBlocking { factoryRelease.await() }
                firstConnection
            } else {
                secondConnection
            }
        }

        val cancelledResult = CompletableDeferred<Result<HttpResponse>>()
        val requestJob = launch(Dispatchers.Default) {
            cancelledResult.complete(runCatching { transport.request("GET", "http://127.0.0.1:8000/health", null, 1_000, 1_000) })
        }
        withTimeout(1_000) { factoryEntered.await() }
        transport.cancel()
        factoryRelease.complete(Unit)

        val result = withTimeout(1_000) { cancelledResult.await() }
        requestJob.join()
        assertTrue(result.exceptionOrNull() is CancellationException)
        assertTrue(firstConnection.disconnected.get() >= 1)
        assertEquals(0, firstConnection.responseCodeReads.get())
        assertFalse(transport.hasActiveConnection())

        // A new request after cancellation completes succeeds normally.
        val recovered = transport.request("GET", "http://127.0.0.1:8000/health", null, 1_000, 1_000)
        assertEquals(200, recovered.statusCode)
        assertEquals(health, recovered.body)
        assertFalse(transport.hasActiveConnection())
    }

    @Test
    fun concurrentTransportCancellationStaysOffCallerThreadAndSwallowsCleanupErrors() = runBlocking {
        val responseEntered = CompletableDeferred<Unit>()
        val disconnectStarted = CompletableDeferred<Unit>()
        val disconnectRelease = CountDownLatch(1)
        val responseRelease = CountDownLatch(1)
        val connection = FakeHttpURLConnection(
            responseBody = health,
            onResponseCode = {
                responseEntered.complete(Unit)
                responseRelease.await(2, TimeUnit.SECONDS)
            },
            onDisconnect = {
                disconnectStarted.complete(Unit)
                disconnectRelease.await(2, TimeUnit.SECONDS)
                responseRelease.countDown()
                throw RuntimeException("simulated disconnect failure")
            },
        )
        val transport = UrlConnectionTransport { connection }
        val requestResult = CompletableDeferred<Result<HttpResponse>>()
        val requestJob = launch(Dispatchers.Default) {
            requestResult.complete(runCatching { transport.request("GET", "http://127.0.0.1:8000/health", null, 1_000, 1_000) })
        }
        withTimeout(1_000) { responseEntered.await() }

        // Multiple callers invoke cancel() while disconnect() is blocked; none may block.
        val callers = List(8) {
            launch(Dispatchers.Default) { transport.cancel() }
        }
        withTimeout(1_000) { callers.joinAll() }
        withTimeout(1_000) { disconnectStarted.await() }
        assertTrue(disconnectRelease.count == 1L)

        // Release disconnect() which throws RuntimeException; cancellation is reported cleanly
        // without masking with the cleanup RuntimeException or leaking activeConnection.
        disconnectRelease.countDown()
        val result = withTimeout(1_000) { requestResult.await() }
        requestJob.join()
        assertTrue(result.exceptionOrNull() is CancellationException)
        assertFalse(transport.hasActiveConnection())
        assertTrue(connection.disconnected.get() >= 1)

        // When disconnect() throws in finally on a normal request, the HTTP 200 response is preserved.
        val throwingCleanupConnection = FakeHttpURLConnection(
            responseBody = health,
            onDisconnect = { throw RuntimeException("simulated finally disconnect failure") },
        )
        val normalTransport = UrlConnectionTransport { throwingCleanupConnection }
        val normalResponse = normalTransport.request("GET", "http://127.0.0.1:8000/health", null, 1_000, 1_000)
        assertEquals(200, normalResponse.statusCode)
        assertEquals(health, normalResponse.body)
        assertFalse(normalTransport.hasActiveConnection())
        assertEquals(1, throwingCleanupConnection.disconnected.get())
    }

    @Test
    fun checkHealthRethrowsCoroutineCancellationAndConnectPreservesCause() = runBlocking {
        val checkingHealth = AtomicBoolean(false)
        val healthRequestEntered = CompletableDeferred<Unit>()
        val healthGate = CompletableDeferred<Unit>()
        val healthClient = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/health") && checkingHealth.get()) {
                    healthRequestEntered.complete(Unit)
                    healthGate.await()
                }
                HttpResponse(200, when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> announcement
                })
            },
        )
        assertEquals(ConnectivityState.CONNECTED, healthClient.connect().state)
        checkingHealth.set(true)
        val thrownByHealth = AtomicReference<Throwable?>()
        val healthJob = launch(Dispatchers.Default) {
            try {
                healthClient.checkHealth()
            } catch (error: CancellationException) {
                thrownByHealth.set(error)
                throw error
            }
        }
        withTimeout(1_000) { healthRequestEntered.await() }
        healthJob.cancelAndJoin()
        assertTrue(thrownByHealth.get() is CancellationException)

        val connectClient = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            HttpTransport { _, _, _, _, _ ->
                throw CancellationException("root-cause")
            },
        )
        val thrownByConnect = assertFailsWith<CancellationException> {
            connectClient.connect()
        }
        assertEquals("root-cause", thrownByConnect.message)
    }

    @Test
    fun monitorSuppressesBackgroundHealthErrorAndRecoversOnForegroundResume() = runBlocking {
        val healthStarted = CompletableDeferred<Unit>()
        val healthRelease = CompletableDeferred<Unit>()
        val reconnected = CompletableDeferred<Unit>()
        val errors = Collections.synchronizedList(mutableListOf<String?>())
        val connectCalls = AtomicInteger(0)
        val healthCalls = AtomicInteger(0)
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/health")) {
                    val call = healthCalls.incrementAndGet()
                    if (call == 2) {
                        healthStarted.complete(Unit)
                        healthRelease.await()
                        throw IOException("socket closed on background")
                    }
                }
                if (url.endsWith("/announce")) {
                    if (connectCalls.incrementAndGet() == 2) reconnected.complete(Unit)
                }
                HttpResponse(200, when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> announcement
                })
            },
        )
        val monitor = CoordinatorConnectivityMonitor(
            client,
            ConnectivityMonitorConfig(healthPollIntervalMillis = 10, initialBackoffMillis = 60_000, maxBackoffMillis = 60_000),
            onError = { errors += it },
        )
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(1_000) { healthStarted.await() }

        monitor.setActive(false)
        healthRelease.complete(Unit)
        monitor.setActive(true)
        withTimeout(1_000) { reconnected.await() }
        monitor.stop()

        assertFalse(errors.any { it != null })
        assertEquals(2, connectCalls.get())
    }

    @Test
    fun monitorPropagatesRealFailuresClearsOnRecoveryAndSurvivesListenerException() = runBlocking {
        val attempts = AtomicInteger(0)
        val listenerThrew = AtomicBoolean(false)
        val seenErrors = Collections.synchronizedList(mutableListOf<String?>())
        val recovered = CompletableDeferred<Unit>()
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/health")) {
                    when (attempts.incrementAndGet()) {
                        1 -> return@HttpTransport HttpResponse(503, "")
                        2 -> return@HttpTransport HttpResponse(200, "not-json")
                        3 -> throw IOException("connection refused")
                    }
                }
                HttpResponse(200, when {
                    url.endsWith("/health") -> health
                    url.endsWith("/handshake") -> realHandshake
                    else -> announcement
                })
            },
        )
        val monitor = CoordinatorConnectivityMonitor(
            client,
            ConnectivityMonitorConfig(healthPollIntervalMillis = 60_000, initialBackoffMillis = 5, maxBackoffMillis = 10),
            onError = { message ->
                if (message != null && listenerThrew.compareAndSet(false, true)) {
                    seenErrors += message
                    throw IllegalStateException("ui listener bug")
                }
                seenErrors += message
                if (message == null) recovered.complete(Unit)
            },
        )
        monitor.start(this)
        monitor.setActive(true)
        withTimeout(1_000) { recovered.await() }
        monitor.stop()

        assertTrue(listenerThrew.get())
        assertTrue(seenErrors.any { it?.contains("HTTP 503") == true })
        assertTrue(seenErrors.any { it?.contains("invalid JSON") == true })
        assertTrue(seenErrors.any { it?.contains("connection refused") == true })
        assertNull(seenErrors.last())
    }

    @Test
    fun cancellationDispatcherUsesAbortPolicyAndDeduplicatesAndBoundsQueue() {
        assertTrue(HttpCancellationDispatcher.executor.rejectedExecutionHandler is ThreadPoolExecutor.AbortPolicy)

        val firstEntered = CountDownLatch(1)
        val firstRelease = CountDownLatch(1)
        val disconnectedIds = Collections.synchronizedList(mutableListOf<String>())
        val conn0 = FakeHttpURLConnection(onDisconnect = {
            disconnectedIds += "conn0"
            firstEntered.countDown()
            firstRelease.await(2, TimeUnit.SECONDS)
        })
        val conn1 = FakeHttpURLConnection(onDisconnect = { disconnectedIds += "conn1" })
        val conn2 = FakeHttpURLConnection(onDisconnect = { disconnectedIds += "conn2" })
        val conn3 = FakeHttpURLConnection(onDisconnect = { disconnectedIds += "conn3" })
        val conn4 = FakeHttpURLConnection(onDisconnect = { disconnectedIds += "conn4" })

        val dispatcher = CancellationDispatcher(maxPendingCancellations = 3)
        try {
            // Worker picks up conn0 and blocks inside disconnect().
            dispatcher.submit(conn0)
            assertTrue(firstEntered.await(2, TimeUnit.SECONDS))

            // Deduplicate conn1 while queued.
            dispatcher.submit(conn1)
            dispatcher.submit(conn1)
            assertEquals(1, dispatcher.pendingCount())

            // Exceed maxPendingCancellations (3): conn1 (oldest) is evicted; conn2..conn4 remain.
            dispatcher.submit(conn2)
            dispatcher.submit(conn3)
            dispatcher.submit(conn4)
            assertEquals(3, dispatcher.pendingCount())

            firstRelease.countDown()
            val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(2)
            while (System.nanoTime() < deadline && (dispatcher.pendingCount() > 0 || dispatcher.isScheduled())) {
                Thread.sleep(5)
            }
            assertEquals(0, dispatcher.pendingCount())
            assertFalse(dispatcher.isScheduled())
            assertEquals(listOf("conn0", "conn2", "conn3", "conn4"), disconnectedIds)
            assertEquals(0, conn1.disconnected.get())
        } finally {
            firstRelease.countDown()
            dispatcher.executor.shutdown()
            dispatcher.executor.awaitTermination(2, TimeUnit.SECONDS)
        }
    }

    @Test
    fun cancellationDispatcherResetsScheduledFlagOnAbortPolicyRejection() {
        val rejectNext = AtomicBoolean(true)
        val firstDone = CountDownLatch(1)
        val secondDone = CountDownLatch(1)
        val executor = object : ThreadPoolExecutor(
            1,
            1,
            1L,
            TimeUnit.SECONDS,
            LinkedBlockingQueue(1),
            { runnable -> Thread(runnable, "test-cancel-reject").apply { isDaemon = true } },
            AbortPolicy(),
        ) {
            override fun execute(command: Runnable) {
                if (rejectNext.compareAndSet(true, false)) {
                    throw RejectedExecutionException("simulated rejection")
                }
                super.execute(command)
            }
        }
        val dispatcher = CancellationDispatcher(maxPendingCancellations = 4, executor = executor)
        try {
            val conn1 = FakeHttpURLConnection(onDisconnect = { firstDone.countDown() })
            val conn2 = FakeHttpURLConnection(onDisconnect = { secondDone.countDown() })

            // First submission is rejected; scheduled must reset to false (never stuck true).
            dispatcher.submit(conn1)
            assertFalse(dispatcher.isScheduled())
            assertEquals(1, dispatcher.pendingCount())
            assertEquals(0, conn1.disconnected.get())

            // Second submission succeeds and drains both conn1 and conn2.
            dispatcher.submit(conn2)
            assertTrue(firstDone.await(2, TimeUnit.SECONDS))
            assertTrue(secondDone.await(2, TimeUnit.SECONDS))
            assertEquals(1, conn1.disconnected.get())
            assertEquals(1, conn2.disconnected.get())
            assertEquals(0, dispatcher.pendingCount())
        } finally {
            executor.shutdown()
            executor.awaitTermination(2, TimeUnit.SECONDS)
        }
    }

    @Test
    fun manualDisconnectPreventsAutomaticReconnection() = runBlocking {
        val connected = CompletableDeferred<Unit>()
        val connectCalls = AtomicInteger(0)
        val healthCalls = AtomicInteger(0)
        val harness = createControllerHarness(
            scope = this,
            config = ConnectivityMonitorConfig(healthPollIntervalMillis = 15, initialBackoffMillis = 10, maxBackoffMillis = 15),
            transport = HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/health")) {
                    if (connectCalls.get() >= 1) healthCalls.incrementAndGet()
                }
                if (url.endsWith("/announce")) {
                    if (connectCalls.incrementAndGet() == 1) connected.complete(Unit)
                }
                HttpResponse(200, fixtureFor(url))
            },
        )
        try {
            harness.controller.onForeground()
            withTimeout(1_000) {
                connected.await()
                harness.state.first { it == ConnectivityState.CONNECTED }
            }
            assertEquals(ConnectivityState.CONNECTED, harness.state.value)
            assertTrue(harness.monitoringEnabled.value)

            harness.controller.disconnect()
            assertEquals(ConnectivityState.DISCONNECTED, harness.state.value)
            assertFalse(harness.monitoringEnabled.value)
            assertNull(harness.error.value)
            val connectsAtDisconnect = connectCalls.get()
            val healthsAtDisconnect = healthCalls.get()

            harness.monitor.requestImmediateCheck()
            delay(80)
            assertEquals(connectsAtDisconnect, connectCalls.get())
            assertEquals(healthsAtDisconnect, healthCalls.get())
            assertEquals(ConnectivityState.DISCONNECTED, harness.state.value)
            assertFalse(harness.monitoringEnabled.value)
        } finally {
            harness.controller.dispose()
        }
    }

    @Test
    fun manualConnectTriggersImmediateConnectionAndRestoresHealthPolling() = runBlocking {
        val firstConnected = CompletableDeferred<Unit>()
        val secondConnected = CompletableDeferred<Unit>()
        val postReconnectHealth = CompletableDeferred<Unit>()
        val connectCalls = AtomicInteger(0)
        val harness = createControllerHarness(
            scope = this,
            config = ConnectivityMonitorConfig(healthPollIntervalMillis = 20, initialBackoffMillis = 60_000, maxBackoffMillis = 60_000),
            transport = HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/announce")) {
                    val call = connectCalls.incrementAndGet()
                    if (call == 1) firstConnected.complete(Unit)
                    if (call == 2) secondConnected.complete(Unit)
                }
                if (url.endsWith("/health") && secondConnected.isCompleted) {
                    postReconnectHealth.complete(Unit)
                }
                HttpResponse(200, fixtureFor(url))
            },
        )
        try {
            harness.controller.onForeground()
            withTimeout(1_000) { firstConnected.await() }
            harness.controller.disconnect()
            assertFalse(harness.monitoringEnabled.value)
            assertEquals(ConnectivityState.DISCONNECTED, harness.state.value)

            // Manual Connect wakes immediately (without 60s backoff) and restores health polling.
            harness.controller.connect()
            withTimeout(1_000) { secondConnected.await() }
            withTimeout(1_000) { postReconnectHealth.await() }
            assertTrue(harness.monitoringEnabled.value)
            assertEquals(ConnectivityState.CONNECTED, harness.state.value)
            assertEquals(2, connectCalls.get())
        } finally {
            harness.controller.dispose()
        }
    }

    @Test
    fun repeatedManualConnectAndDisconnectDoNotCreateDuplicateOperations() = runBlocking {
        val requestStarted = CompletableDeferred<Unit>()
        val requestRelease = CompletableDeferred<Unit>()
        val connected = CompletableDeferred<Unit>()
        val inFlight = AtomicInteger(0)
        val maxInFlight = AtomicInteger(0)
        val announceCalls = AtomicInteger(0)
        val harness = createControllerHarness(
            scope = this,
            config = ConnectivityMonitorConfig(healthPollIntervalMillis = 60_000, initialBackoffMillis = 60_000, maxBackoffMillis = 60_000),
            transport = HttpTransport { _, url, _, _, _ ->
                val current = inFlight.incrementAndGet()
                maxInFlight.accumulateAndGet(current, ::maxOf)
                try {
                    if (url.endsWith("/health")) {
                        requestStarted.complete(Unit)
                        requestRelease.await()
                    }
                    if (url.endsWith("/announce")) {
                        announceCalls.incrementAndGet()
                        connected.complete(Unit)
                    }
                    HttpResponse(200, fixtureFor(url))
                } finally {
                    inFlight.decrementAndGet()
                }
            },
        )
        try {
            harness.controller.onForeground()
            withTimeout(1_000) { requestStarted.await() }
            assertEquals(ConnectivityState.CONNECTING, harness.state.value)

            val callers = List(10) { launch(Dispatchers.Default) { harness.controller.connect() } }
            callers.joinAll()
            assertEquals(1, maxInFlight.get())
            assertEquals(ConnectivityState.CONNECTING, harness.state.value)

            requestRelease.complete(Unit)
            withTimeout(1_000) { connected.await() }
            assertEquals(1, announceCalls.get())
            assertEquals(1, maxInFlight.get())

            val disconnectors = List(10) { launch(Dispatchers.Default) { harness.controller.disconnect() } }
            disconnectors.joinAll()
            assertEquals(ConnectivityState.DISCONNECTED, harness.state.value)
            assertFalse(harness.monitoringEnabled.value)
            assertNull(harness.error.value)
        } finally {
            harness.controller.dispose()
        }
    }

    @Test
    fun backgroundForegroundTransitionsPreserveManualDisconnect() = runBlocking {
        val firstConnected = CompletableDeferred<Unit>()
        val reconnected = CompletableDeferred<Unit>()
        val announceCalls = AtomicInteger(0)
        val harness = createControllerHarness(
            scope = this,
            config = ConnectivityMonitorConfig(healthPollIntervalMillis = 15, initialBackoffMillis = 10, maxBackoffMillis = 15),
            transport = HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/announce")) {
                    val call = announceCalls.incrementAndGet()
                    if (call == 1) firstConnected.complete(Unit)
                    if (call == 2) reconnected.complete(Unit)
                }
                HttpResponse(200, fixtureFor(url))
            },
        )
        try {
            harness.controller.onForeground()
            withTimeout(1_000) { firstConnected.await() }
            harness.controller.disconnect()
            assertEquals(ConnectivityState.DISCONNECTED, harness.state.value)
            assertFalse(harness.monitoringEnabled.value)

            repeat(3) {
                harness.controller.onBackground()
                harness.controller.onForeground()
                delay(25)
            }
            assertEquals(1, announceCalls.get())
            assertEquals(ConnectivityState.DISCONNECTED, harness.state.value)
            assertFalse(harness.monitoringEnabled.value)

            // Explicit manual Connect resumes monitoring and connects immediately.
            harness.controller.connect()
            withTimeout(1_000) { reconnected.await() }
            assertEquals(2, announceCalls.get())
            assertTrue(harness.monitoringEnabled.value)
            assertEquals(ConnectivityState.CONNECTED, harness.state.value)
        } finally {
            harness.controller.dispose()
        }
    }

    @Test
    fun manualDisconnectDuringInFlightRequestCannotPublishConnected() = runBlocking {
        val announceStarted = CompletableDeferred<Unit>()
        val announceRelease = CompletableDeferred<Unit>()
        val transitions = Collections.synchronizedList(mutableListOf<ConnectivityState>())
        val harness = createControllerHarness(
            scope = this,
            config = ConnectivityMonitorConfig(healthPollIntervalMillis = 15, initialBackoffMillis = 10, maxBackoffMillis = 15),
            onTransition = { transitions += it },
            transport = HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/announce")) {
                    announceStarted.complete(Unit)
                    announceRelease.await()
                }
                HttpResponse(200, fixtureFor(url))
            },
        )
        try {
            harness.controller.onForeground()
            withTimeout(1_000) { announceStarted.await() }
            harness.controller.disconnect()
            announceRelease.complete(Unit)
            delay(40)

            assertFalse(transitions.contains(ConnectivityState.CONNECTED))
            assertEquals(ConnectivityState.DISCONNECTED, harness.state.value)
            assertFalse(harness.monitoringEnabled.value)
        } finally {
            harness.controller.dispose()
        }
    }

    @Test
    fun manualControlsUpdateUiStateAndErrorMessagesAcrossFailureAndRetry() = runBlocking {
        val failAttempts = AtomicBoolean(true)
        val firstFailed = CompletableDeferred<Unit>()
        val recovered = CompletableDeferred<Unit>()
        val transitions = Collections.synchronizedList(mutableListOf<ConnectivityState>())
        val harness = createControllerHarness(
            scope = this,
            config = ConnectivityMonitorConfig(healthPollIntervalMillis = 60_000, initialBackoffMillis = 60_000, maxBackoffMillis = 60_000),
            onTransition = { transitions += it },
            onErrorSeen = { msg -> if (msg?.contains("HTTP 503") == true) firstFailed.complete(Unit) },
            transport = HttpTransport { _, url, _, _, _ ->
                if (url.endsWith("/health") && failAttempts.get()) {
                    return@HttpTransport HttpResponse(503, "")
                }
                if (url.endsWith("/announce")) {
                    recovered.complete(Unit)
                }
                HttpResponse(200, fixtureFor(url))
            },
        )
        try {
            harness.controller.onForeground()
            withTimeout(1_000) { firstFailed.await() }
            assertEquals(ConnectivityState.FAILED, harness.state.value)
            assertTrue(harness.error.value?.contains("HTTP 503") == true)
            assertTrue(harness.monitoringEnabled.value)

            // Disconnect while FAILED clears error and stops retries.
            harness.controller.disconnect()
            assertEquals(ConnectivityState.DISCONNECTED, harness.state.value)
            assertNull(harness.error.value)
            assertFalse(harness.monitoringEnabled.value)

            // Manual Connect recovers immediately and clears error.
            failAttempts.set(false)
            harness.controller.connect()
            withTimeout(1_000) { recovered.await() }
            assertEquals(ConnectivityState.CONNECTED, harness.state.value)
            assertNull(harness.error.value)
            assertTrue(harness.monitoringEnabled.value)
            assertTrue(transitions.contains(ConnectivityState.FAILED))
            assertTrue(transitions.contains(ConnectivityState.CONNECTED))
        } finally {
            harness.controller.dispose()
        }
    }

    private fun fixtureFor(url: String): String = when {
        url.endsWith("/health") -> health
        url.endsWith("/handshake") -> realHandshake
        else -> announcement
    }

    private data class ControllerHarness(
        val controller: CoordinatorConnectivityController,
        val monitor: CoordinatorConnectivityMonitor,
        val state: MutableStateFlow<ConnectivityState>,
        val error: MutableStateFlow<String?>,
        val monitoringEnabled: MutableStateFlow<Boolean>,
    )

    private fun createControllerHarness(
        scope: CoroutineScope,
        config: ConnectivityMonitorConfig,
        transport: HttpTransport,
        onTransition: (ConnectivityState) -> Unit = {},
        onErrorSeen: (String?) -> Unit = {},
    ): ControllerHarness {
        val state = MutableStateFlow(ConnectivityState.DISCONNECTED)
        val error = MutableStateFlow<String?>(null)
        val monitoringEnabled = MutableStateFlow(true)
        val client = CoordinatorConnectivityClient(
            CoordinatorEndpoint(),
            WorkerIdentity("app", "version", "device"),
            transport,
            onStateChanged = {
                state.value = it
                if (it == ConnectivityState.CONNECTED) error.value = null
                onTransition(it)
            },
        )
        val monitor = CoordinatorConnectivityMonitor(
            client,
            config,
            onError = {
                error.value = it
                onErrorSeen(it)
            },
        )
        val controller = CoordinatorConnectivityController(
            monitor = monitor,
            state = state,
            error = error,
            monitoringEnabled = monitoringEnabled,
            scope = scope,
            onDispose = { client.close() },
        )
        return ControllerHarness(controller, monitor, state, error, monitoringEnabled)
    }

    private class FakeHttpURLConnection(
        private val responseStatus: Int = 200,
        private val responseBody: String = "",
        private val onResponseCode: () -> Unit = {},
        private val onDisconnect: () -> Unit = {},
    ) : HttpURLConnection(URL("http://127.0.0.1:8000/health")) {
        val disconnected = AtomicInteger(0)
        val responseCodeReads = AtomicInteger(0)

        override fun connect() = Unit

        override fun disconnect() {
            disconnected.incrementAndGet()
            onDisconnect()
        }

        override fun usingProxy(): Boolean = false

        override fun getResponseCode(): Int {
            responseCodeReads.incrementAndGet()
            onResponseCode()
            return responseStatus
        }

        override fun getInputStream(): InputStream = ByteArrayInputStream(responseBody.toByteArray(Charsets.UTF_8))

        override fun getErrorStream(): InputStream? = null
    }

    private class FakeSession(
        private val connectResults: ArrayDeque<ConnectivityResult>,
        private val healthResults: ArrayDeque<Boolean> = ArrayDeque(),
    ) : ConnectivitySession {
        @Volatile override var state: ConnectivityState = ConnectivityState.DISCONNECTED
        @Volatile override var lastError: String? = null
        @Volatile var connectCalls = 0
        @Volatile var healthCalls = 0
        val connectTimes = Collections.synchronizedList(mutableListOf<Long>())

        override suspend fun connect(canStart: () -> Boolean): ConnectivityResult {
            if (!canStart()) return ConnectivityResult(ConnectivityState.DISCONNECTED, 0, "monitor inactive")
            val result = synchronized(this) {
                connectCalls++
                connectTimes += System.nanoTime()
                if (connectResults.isEmpty()) ConnectivityResult(ConnectivityState.CONNECTED, 1) else connectResults.removeFirst()
            }
            state = result.state
            lastError = result.error
            return result
        }

        override suspend fun checkHealth(canContinue: () -> Boolean): Boolean {
            if (!canContinue()) return false
            val result = synchronized(this) {
                healthCalls++
                if (healthResults.isEmpty()) true else healthResults.removeFirst()
            }
            if (!result) state = ConnectivityState.DISCONNECTED
            if (!result) lastError = "health failed"
            return result
        }

        override fun disconnect() {
            state = ConnectivityState.DISCONNECTED
        }
    }

    private class InMemoryEndpointStore(
        initial: Map<String, Any?> = emptyMap(),
    ) : EndpointKeyValueStore {
        val values = initial.toMutableMap()
        var putCalls = 0

        override fun getString(key: String, default: String): String {
            val raw = values[key] ?: return default
            return raw as String
        }

        override fun getInt(key: String, default: Int): Int {
            val raw = values[key] ?: return default
            return raw as Int
        }

        override fun putEndpoint(host: String, port: Int, coordinatorId: String) {
            putCalls += 1
            values[AndroidSharedPrefsEndpointStore.HOST] = host
            values[AndroidSharedPrefsEndpointStore.PORT] = port
            values[AndroidSharedPrefsEndpointStore.COORDINATOR_ID] = coordinatorId
        }
    }

    @Test
    fun endpointPreferencesDefaultsAndSaveAndValidLoad() {
        val store = InMemoryEndpointStore()
        val defaultEndpoint = CoordinatorEndpointPreferences.load(store)
        assertEquals("http://127.0.0.1:8000", defaultEndpoint.baseUrl)
        assertEquals(8000, defaultEndpoint.port)
        assertEquals("windows-coordinator", defaultEndpoint.expectedCoordinatorId)
        assertEquals(0, store.putCalls)

        val custom = CoordinatorEndpoint("localhost", 8765, "dev-coord")
        CoordinatorEndpointPreferences.save(store, custom)
        assertEquals(1, store.putCalls)
        val loaded = CoordinatorEndpointPreferences.load(store)
        assertEquals(custom, loaded)
        assertEquals("http://localhost:8765", loaded.baseUrl)
        assertEquals("ws://localhost:8765/api/v1/ws/worker/android-abc", loaded.webSocketUrl("android-abc"))
        assertFailsWith<IllegalArgumentException> { loaded.webSocketUrl("bad id/traversal") }
    }

    @Test
    fun endpointPreferencesMigratesStale18000WithoutTouchingCredentialsOrUnrelatedPrefs() {
        val credStore = com.pocketcompute.androidworker.auth.InMemoryCredentialStore("android-0123456789abcdef0123456789abcdef")
        credStore.save(
            com.pocketcompute.androidworker.auth.WorkerCredentials(
                nodeId = credStore.getOrCreateNodeId(),
                sessionId = "sess-keep",
                accessToken = "token-keep-123456789",
            ),
        )

        for (loopbackHost in listOf("127.0.0.1", "localhost")) {
            val store = InMemoryEndpointStore(
                mapOf(
                    AndroidSharedPrefsEndpointStore.HOST to loopbackHost,
                    AndroidSharedPrefsEndpointStore.PORT to STALE_E2E_COORDINATOR_PORT,
                    AndroidSharedPrefsEndpointStore.COORDINATOR_ID to "windows-coordinator",
                    "unrelated_key" to "keep-me",
                ),
            )
            val migrated = CoordinatorEndpointPreferences.load(store)
            assertEquals(loopbackHost, migrated.host)
            assertEquals(DEFAULT_COORDINATOR_PORT, migrated.port)
            assertEquals("http://$loopbackHost:8000", migrated.baseUrl)
            assertEquals(1, store.putCalls)
            assertEquals(8000, store.values[AndroidSharedPrefsEndpointStore.PORT])
            assertEquals("keep-me", store.values["unrelated_key"])

            // Reloading after migration returns 8000 without writing again.
            val reloaded = CoordinatorEndpointPreferences.load(store)
            assertEquals(migrated, reloaded)
            assertEquals(1, store.putCalls)
        }

        // Credentials store stays completely untouched.
        assertEquals("android-0123456789abcdef0123456789abcdef", credStore.load().nodeId)
        assertEquals("token-keep-123456789", credStore.load().accessToken)
    }

    @Test
    fun endpointPreferencesFallsBackSafelyOnInvalidPersistedValues() {
        val invalidStores = listOf(
            InMemoryEndpointStore(mapOf(AndroidSharedPrefsEndpointStore.HOST to "192.168.1.5")),
            InMemoryEndpointStore(mapOf(AndroidSharedPrefsEndpointStore.PORT to 0)),
            InMemoryEndpointStore(mapOf(AndroidSharedPrefsEndpointStore.PORT to 99999)),
            InMemoryEndpointStore(mapOf(AndroidSharedPrefsEndpointStore.COORDINATOR_ID to "bad id")),
            InMemoryEndpointStore(mapOf(AndroidSharedPrefsEndpointStore.PORT to "not-an-int")),
            InMemoryEndpointStore(mapOf(AndroidSharedPrefsEndpointStore.HOST to 12345)),
        )
        for (store in invalidStores) {
            val loaded = CoordinatorEndpointPreferences.load(store)
            assertEquals("http://127.0.0.1:8000", loaded.baseUrl)
            assertEquals(0, store.putCalls)
        }
    }

    @Test
    fun urlConnectionTransportRejectsCrlfHeaders() = runBlocking {
        val fake = FakeHttpURLConnection(responseBody = health)
        val transport = UrlConnectionTransport { fake }
        assertFailsWith<IllegalArgumentException> {
            transport.request(
                method = "GET",
                url = "http://127.0.0.1:8000/health",
                body = null,
                headers = mapOf("Authorization" to "Bearer bad\r\nEvil: true"),
                connectTimeoutMillis = 1_000,
                readTimeoutMillis = 1_000,
            )
        }
        assertFailsWith<IllegalArgumentException> {
            transport.request(
                method = "GET",
                url = "http://127.0.0.1:8000/health",
                body = null,
                headers = mapOf("X-Bad\nName" to "value"),
                connectTimeoutMillis = 1_000,
                readTimeoutMillis = 1_000,
            )
        }
    }

    @Test
    fun preExpiryRenewalDelayComputesLeadTimeAndMinimumFloor() {
        val now = java.time.Instant.parse("2026-12-27T10:00:00Z")
        val threshold = java.time.Duration.ofMinutes(5)

        assertEquals(
            15 * 60 * 1_000L,
            computePreExpiryRenewalDelayMillis("2026-12-27T10:20:00Z", threshold, now),
        )
        assertEquals(
            5_000L,
            computePreExpiryRenewalDelayMillis("2026-12-27T10:03:00Z", threshold, now),
        )
        assertNull(computePreExpiryRenewalDelayMillis("not-a-timestamp", threshold, now))
        assertNull(computePreExpiryRenewalDelayMillis(null, threshold, now))
    }
}
