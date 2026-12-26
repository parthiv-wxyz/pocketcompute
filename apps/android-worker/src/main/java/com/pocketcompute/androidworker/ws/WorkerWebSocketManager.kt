package com.pocketcompute.androidworker.ws

import java.time.Instant
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

class WorkerWebSocketManager(
    private val connector: WebSocketConnector,
    private val wsUrlProvider: () -> String,
    private val accessTokenProvider: () -> String?,
    private val expectedNodeIdProvider: () -> String,
    private val canConnect: () -> Boolean,
    private val onAuthSignal: (WorkerWebSocketState, String?) -> Unit = { _, _ -> },
    private val onStateEvent: (WsStateEvent) -> Unit = { _ -> },
    private val initialBackoffMillis: Long = 1_000L,
    private val maxBackoffMillis: Long = 30_000L,
    private val defaultHeartbeatIntervalMillis: Long = 20_000L,
    private val minHeartbeatIntervalMillis: Long = 5_000L,
    private val maxHeartbeatIntervalMillis: Long = 60_000L,
    private val clock: () -> Instant = { Instant.now() },
    private val delayFn: suspend (Long) -> Unit = { delay(it) },
) {
    init {
        require(initialBackoffMillis > 0L && maxBackoffMillis >= initialBackoffMillis) {
            "Invalid backoff configuration"
        }
        require(minHeartbeatIntervalMillis > 0L && maxHeartbeatIntervalMillis >= minHeartbeatIntervalMillis) {
            "Invalid heartbeat interval configuration"
        }
    }

    private val lock = Any()
    private var runningJob: Job? = null
    private var activeConnection: WebSocketConnection? = null
    private var generation = 0L
    private var stopped = true
    private var lastEventInstanceId: String? = null
    private var lastEventSequence = 0L

    private val _state = MutableStateFlow(WorkerWebSocketState.DISCONNECTED)
    private val _message = MutableStateFlow<String?>(null)
    private val _lastHeartbeatAckAt = MutableStateFlow<String?>(null)

    val state: StateFlow<WorkerWebSocketState> = _state.asStateFlow()
    val message: StateFlow<String?> = _message.asStateFlow()
    val lastHeartbeatAckAt: StateFlow<String?> = _lastHeartbeatAckAt.asStateFlow()

    fun start(scope: CoroutineScope) {
        synchronized(lock) {
            if (runningJob?.isActive == true && !stopped) return
            stopped = false
            generation += 1
            val currentGen = generation
            val job = scope.launch(Dispatchers.IO) {
                runLoop(currentGen)
            }
            runningJob = job
            job.invokeOnCompletion {
                synchronized(lock) {
                    if (generation == currentGen && runningJob === job) {
                        runningJob = null
                    }
                }
            }
        }
    }

    fun stop(resetState: Boolean = true) {
        val jobToCancel: Job?
        val connToClose: WebSocketConnection?
        synchronized(lock) {
            stopped = true
            generation += 1
            jobToCancel = runningJob
            runningJob = null
            connToClose = activeConnection
            activeConnection = null
        }
        connToClose?.close(1000, "client_disconnect")
        jobToCancel?.cancel()
        if (resetState) {
            _state.value = WorkerWebSocketState.DISCONNECTED
            _message.value = null
        }
    }

    private suspend fun runLoop(gen: Long) {
        var backoff = initialBackoffMillis
        var attemptedOnce = false

        while (currentCoroutineContext().isActive && isGenerationCurrent(gen)) {
            if (!canConnect()) {
                publishIfCurrent(gen, WorkerWebSocketState.DISCONNECTED, null)
                return
            }
            val accessToken = accessTokenProvider()
            if (accessToken.isNullOrBlank()) {
                publishIfCurrent(gen, WorkerWebSocketState.DISCONNECTED, "No active session token")
                return
            }
            val nodeId = expectedNodeIdProvider()
            val url = wsUrlProvider()

            publishIfCurrent(
                gen,
                if (attemptedOnce) WorkerWebSocketState.RECONNECTING else WorkerWebSocketState.CONNECTING,
                if (attemptedOnce) "Reconnecting control channel" else "Connecting control channel",
            )
            attemptedOnce = true

            var connection: WebSocketConnection? = null
            var shouldRetry = true
            try {
                val connected = connector.connect(url, accessToken, nodeId)
                val accepted = synchronized(lock) {
                    if (stopped || generation != gen || !canConnect()) {
                        false
                    } else {
                        activeConnection = connected
                        true
                    }
                }
                if (!accepted) {
                    connected.close(1000, "stale_connection")
                    return
                }
                connection = connected
                backoff = initialBackoffMillis
                publishIfCurrent(gen, WorkerWebSocketState.CONNECTED, "Control channel connected")

                val heartbeatIntervalMillis = resolveHeartbeatIntervalMillis(connected.ready.heartbeatIntervalSeconds)
                val terminalDisconnect = runConnectedSession(
                    gen = gen,
                    connection = connected,
                    accessToken = accessToken,
                    heartbeatIntervalMillis = heartbeatIntervalMillis,
                )
                if (terminalDisconnect != null) {
                    shouldRetry = handleDisconnect(gen, terminalDisconnect, accessToken)
                } else {
                    shouldRetry = false
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: WsClosedBeforeReadyException) {
                shouldRetry = handleDisconnect(gen, error.disconnect, accessToken)
            } catch (error: WsHandshakeException) {
                if (error.httpStatusCode == 401 || error.httpStatusCode == 403) {
                    publishIfCurrent(gen, WorkerWebSocketState.REVOKED, "Session rejected by coordinator")
                    if (isGenerationCurrent(gen)) {
                        onAuthSignal(WorkerWebSocketState.REVOKED, "invalid_authentication")
                    }
                    shouldRetry = false
                } else {
                    publishIfCurrent(
                        gen,
                        WorkerWebSocketState.RECONNECTING,
                        sanitizeWsMessage(error.message ?: "WebSocket handshake failed", accessToken),
                    )
                }
            } catch (error: WsProtocolException) {
                shouldRetry = handleDisconnect(
                    gen,
                    WsDisconnect(error.closeCode, error.message ?: "WebSocket protocol error"),
                    accessToken,
                )
            } catch (error: Exception) {
                if (!isGenerationCurrent(gen)) return
                publishIfCurrent(
                    gen,
                    WorkerWebSocketState.RECONNECTING,
                    sanitizeWsMessage(error.message ?: "WebSocket disconnected", accessToken),
                )
            } finally {
                val conn = connection
                if (conn != null) {
                    synchronized(lock) {
                        if (activeConnection === conn) activeConnection = null
                    }
                    conn.close(1000, "client_cleanup")
                }
            }

            if (!shouldRetry || !isGenerationCurrent(gen) || !canConnect()) {
                return
            }
            delayFn(backoff)
            backoff = nextBackoff(backoff)
        }
    }

    private suspend fun runConnectedSession(
        gen: Long,
        connection: WebSocketConnection,
        accessToken: String,
        heartbeatIntervalMillis: Long,
    ): WsDisconnect? = coroutineScope {
        val heartbeatJob = launch {
            while (isActive && isGenerationCurrent(gen) && canConnect()) {
                connection.sendHeartbeat("available")
                delayFn(heartbeatIntervalMillis)
            }
        }
        try {
            while (currentCoroutineContext().isActive && isGenerationCurrent(gen) && canConnect()) {
                when (val event = connection.readEvent()) {
                    is WsServerEvent.HeartbeatAck -> {
                        if (isGenerationCurrent(gen)) {
                            _lastHeartbeatAckAt.value = clock().toString()
                        }
                    }
                    is WsServerEvent.StateEvent -> {
                        if (isGenerationCurrent(gen)) {
                            val stateEvent = event.event
                            val expectedNodeId = expectedNodeIdProvider()
                            val matchesNode = stateEvent.nodeId == null || stateEvent.nodeId == expectedNodeId
                            if (matchesNode && recordStateEventIfNew(stateEvent)) {
                                onStateEvent(stateEvent)
                            }
                        }
                    }
                    is WsServerEvent.Error -> {
                        if (isGenerationCurrent(gen)) {
                            _message.value = sanitizeWsMessage(event.error.message, accessToken)
                        }
                    }
                    is WsServerEvent.Closed -> {
                        return@coroutineScope event.disconnect
                    }
                    is WsServerEvent.Ready -> Unit
                }
            }
            null
        } finally {
            heartbeatJob.cancel()
        }
    }

    private fun recordStateEventIfNew(event: WsStateEvent): Boolean = synchronized(lock) {
        if (event.instanceId != null && lastEventInstanceId != null && event.instanceId != lastEventInstanceId) {
            lastEventInstanceId = event.instanceId
            lastEventSequence = 0L
        }
        if (event.sequence <= lastEventSequence) {
            return false
        }
        if (event.instanceId != null) {
            lastEventInstanceId = event.instanceId
        }
        lastEventSequence = event.sequence
        true
    }

    private fun handleDisconnect(
        gen: Long,
        disconnect: WsDisconnect,
        accessToken: String,
    ): Boolean {
        if (!isGenerationCurrent(gen)) return false
        val code = disconnect.closeCode
        val reason = disconnect.reason.lowercase()
        return when {
            code == 4401 && (reason == "session_expired" || reason == "session expired") -> {
                publishIfCurrent(gen, WorkerWebSocketState.EXPIRED, "Session expired")
                onAuthSignal(WorkerWebSocketState.EXPIRED, "session_expired")
                false
            }
            code == 4401 && (
                reason == "node unpaired" ||
                    reason == "node_unpaired" ||
                    reason == "access_revoked"
                ) -> {
                publishIfCurrent(gen, WorkerWebSocketState.REVOKED, "Worker removed by coordinator")
                onAuthSignal(WorkerWebSocketState.REVOKED, "access_revoked")
                false
            }
            code == 4401 && (
                reason == "session_revoked" ||
                    reason == "session revoked" ||
                    reason == "invalid_authentication" ||
                    reason == "node_access_denied" ||
                    reason == "token_in_query_forbidden"
                ) -> {
                publishIfCurrent(gen, WorkerWebSocketState.REVOKED, "Session access revoked")
                onAuthSignal(WorkerWebSocketState.REVOKED, reason)
                false
            }
            code == 4401 -> {
                publishIfCurrent(gen, WorkerWebSocketState.REVOKED, "WebSocket unauthorized")
                onAuthSignal(WorkerWebSocketState.REVOKED, reason.ifBlank { "invalid_authentication" })
                false
            }
            code == 4406 -> {
                publishIfCurrent(gen, WorkerWebSocketState.AUTH_FAILED, "Protocol version mismatch")
                onAuthSignal(WorkerWebSocketState.AUTH_FAILED, "protocol_version_mismatch")
                false
            }
            code == 1008 || code == 1009 -> {
                val safeMsg = sanitizeWsMessage(
                    disconnect.reason.ifBlank { "WebSocket policy violation" },
                    accessToken,
                )
                publishIfCurrent(gen, WorkerWebSocketState.AUTH_FAILED, safeMsg)
                false
            }
            else -> {
                val safeMsg = sanitizeWsMessage(
                    disconnect.reason.ifBlank { "Disconnected; reconnecting" },
                    accessToken,
                )
                publishIfCurrent(gen, WorkerWebSocketState.RECONNECTING, safeMsg)
                true
            }
        }
    }

    private fun resolveHeartbeatIntervalMillis(serverIntervalSeconds: Int?): Long {
        val raw = if (serverIntervalSeconds != null && serverIntervalSeconds > 0) {
            serverIntervalSeconds.toLong() * 1000L
        } else {
            defaultHeartbeatIntervalMillis
        }
        return raw.coerceIn(minHeartbeatIntervalMillis, maxHeartbeatIntervalMillis)
    }

    private fun nextBackoff(current: Long): Long =
        if (current >= maxBackoffMillis || current > maxBackoffMillis / 2) {
            maxBackoffMillis
        } else {
            current * 2
        }

    private fun isGenerationCurrent(gen: Long): Boolean = synchronized(lock) {
        !stopped && generation == gen
    }

    private fun publishIfCurrent(gen: Long, state: WorkerWebSocketState, message: String?) {
        if (isGenerationCurrent(gen)) {
            _state.value = state
            _message.value = message
        }
    }
}
