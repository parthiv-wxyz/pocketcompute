package com.pocketcompute.androidworker.ws

import com.pocketcompute.androidworker.auth.sanitizeAuthMessage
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

sealed class WsCoordinatorVerification {
    data object Ok : WsCoordinatorVerification()
    data class IdentityMismatch(val message: String) : WsCoordinatorVerification()
    data class TrustRequired(val message: String) : WsCoordinatorVerification()
    data class TransientError(val message: String) : WsCoordinatorVerification()
}

class WorkerWebSocketManager(
    private val connector: WebSocketConnector,
    private val wsUrlProvider: () -> String,
    private val accessTokenProvider: () -> String?,
    private val expectedNodeIdProvider: () -> String,
    private val canConnect: () -> Boolean,
    private val verifyCoordinatorBeforeConnect: (suspend () -> WsCoordinatorVerification)? = null,
    private val onAuthSignal: (WorkerWebSocketState, String?) -> Unit = { _, _ -> },
    private val onStateEvent: (WsStateEvent) -> Unit = { _ -> },
    private val onConnected: () -> Unit = {},
    private val initialBackoffMillis: Long = 1_000L,
    private val maxBackoffMillis: Long = 30_000L,
    private val defaultHeartbeatIntervalMillis: Long = 20_000L,
    private val minHeartbeatIntervalMillis: Long = 5_000L,
    private val maxHeartbeatIntervalMillis: Long = 60_000L,
    private val clock: () -> Instant = { Instant.now() },
    private val delayFn: suspend (Long) -> Unit = { delay(it) },
    private val logger: (String) -> Unit = ::defaultAndroidWsLog,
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
    private var lastCoordinatorInstanceId: String? = null
    private var connectionAttemptCount = 0L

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
                publishIfCurrent(gen, WorkerWebSocketState.AUTHENTICATION_REQUIRED, "No active session token")
                logSafe("stage=auth_required reason=missing_session_token", null)
                return
            }
            val nodeId: String
            val url: String
            try {
                nodeId = expectedNodeIdProvider()
                url = wsUrlProvider()
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                if (!isGenerationCurrent(gen)) return
                val safeMsg = sanitizeWsMessage(error.message ?: "Invalid WebSocket endpoint", accessToken)
                logSafe("stage=endpoint_error attempt=${connectionAttemptCount + 1} reason=$safeMsg", accessToken)
                publishIfCurrent(gen, WorkerWebSocketState.RECONNECTING, safeMsg)
                delayFn(backoff)
                backoff = nextBackoff(backoff)
                continue
            }
            val safeEndpoint = sanitizeEndpointForLog(url)
            val attempt = synchronized(lock) {
                connectionAttemptCount += 1
                connectionAttemptCount
            }

            publishIfCurrent(
                gen,
                if (attemptedOnce) WorkerWebSocketState.RECONNECTING else WorkerWebSocketState.CONNECTING,
                if (attemptedOnce) "Reconnecting control channel" else "Connecting control channel",
            )
            logSafe(
                "stage=${if (attemptedOnce) "reconnecting" else "connecting"} attempt=$attempt endpoint=$safeEndpoint",
                accessToken,
            )
            attemptedOnce = true

            var connection: WebSocketConnection? = null
            var shouldRetry = true
            try {
                if (verifyCoordinatorBeforeConnect != null) {
                    when (val verification = verifyCoordinatorBeforeConnect.invoke()) {
                        is WsCoordinatorVerification.Ok -> Unit
                        is WsCoordinatorVerification.IdentityMismatch -> {
                            val safeMsg = sanitizeWsMessage(verification.message, accessToken)
                            logSafe("stage=coordinator_identity_mismatch attempt=$attempt reason=$safeMsg", accessToken)
                            publishIfCurrent(gen, WorkerWebSocketState.AUTH_FAILED, safeMsg)
                            if (isGenerationCurrent(gen)) {
                                onAuthSignal(WorkerWebSocketState.AUTH_FAILED, "coordinator_identity_mismatch")
                            }
                            return
                        }
                        is WsCoordinatorVerification.TrustRequired -> {
                            val safeMsg = sanitizeWsMessage(verification.message, accessToken)
                            logSafe("stage=coordinator_trust_required attempt=$attempt", accessToken)
                            publishIfCurrent(gen, WorkerWebSocketState.AUTH_FAILED, safeMsg)
                            if (isGenerationCurrent(gen)) {
                                onAuthSignal(WorkerWebSocketState.AUTH_FAILED, "coordinator_trust_required")
                            }
                            return
                        }
                        is WsCoordinatorVerification.TransientError -> {
                            val safeMsg = sanitizeWsMessage(verification.message, accessToken)
                            logSafe(
                                "stage=coordinator_challenge_transient attempt=$attempt retry_delay_ms=$backoff reason=$safeMsg",
                                accessToken,
                            )
                            publishIfCurrent(gen, WorkerWebSocketState.RECONNECTING, safeMsg)
                            if (!isGenerationCurrent(gen) || !canConnect()) return
                            delayFn(backoff)
                            backoff = nextBackoff(backoff)
                            continue
                        }
                    }
                    if (!isGenerationCurrent(gen) || !canConnect()) {
                        publishIfCurrent(gen, WorkerWebSocketState.DISCONNECTED, null)
                        return
                    }
                }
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
                    logSafe("stage=stale_connection_dropped attempt=$attempt endpoint=$safeEndpoint", accessToken)
                    return
                }
                connection = connected
                backoff = initialBackoffMillis
                recordCoordinatorInstance(connected.ready.coordinatorInstanceId, accessToken)
                publishIfCurrent(gen, WorkerWebSocketState.CONNECTED, "Control channel connected")
                try {
                    onConnected()
                } catch (error: CancellationException) {
                    throw error
                } catch (_: Exception) {
                    // Post-connect confirmation hooks must not drop an established socket.
                }
                logSafe(
                    "stage=connected attempt=$attempt endpoint=$safeEndpoint " +
                        "connection_id=${sanitizeWsMessage(connected.ready.connectionId, accessToken)} " +
                        "hb_interval_s=${connected.ready.heartbeatIntervalSeconds ?: "default"} " +
                        "instance_id=${connected.ready.coordinatorInstanceId ?: "unknown"}",
                    accessToken,
                )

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
                    if (isGenerationCurrent(gen) && !canConnect()) {
                        val nextState = if (accessTokenProvider().isNullOrBlank()) {
                            WorkerWebSocketState.AUTHENTICATION_REQUIRED
                        } else {
                            WorkerWebSocketState.DISCONNECTED
                        }
                        publishIfCurrent(gen, nextState, "Control channel paused")
                        logSafe("stage=paused attempt=$attempt state=${nextState.name}", accessToken)
                    }
                    shouldRetry = false
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: WsClosedBeforeReadyException) {
                logSafe(
                    "stage=closed_before_ready attempt=$attempt endpoint=$safeEndpoint " +
                        "code=${error.disconnect.closeCode ?: "none"} " +
                        "reason=${sanitizeWsMessage(error.disconnect.reason, accessToken)}",
                    accessToken,
                )
                shouldRetry = handleDisconnect(gen, error.disconnect, accessToken)
            } catch (error: WsHandshakeException) {
                if (error.httpStatusCode == 401 || error.httpStatusCode == 403) {
                    val authClass = "http_${error.httpStatusCode}"
                    logSafe(
                        "stage=handshake_rejected attempt=$attempt endpoint=$safeEndpoint " +
                            "http_status=${error.httpStatusCode} auth_class=$authClass",
                        accessToken,
                    )
                    publishIfCurrent(
                        gen,
                        WorkerWebSocketState.REVOKED,
                        "Session rejected by coordinator (HTTP ${error.httpStatusCode})",
                    )
                    if (isGenerationCurrent(gen)) {
                        onAuthSignal(WorkerWebSocketState.REVOKED, authClass)
                    }
                    shouldRetry = false
                } else {
                    val safeMsg = sanitizeWsMessage(error.message ?: "WebSocket handshake failed", accessToken)
                    logSafe(
                        "stage=handshake_error attempt=$attempt endpoint=$safeEndpoint " +
                            "http_status=${error.httpStatusCode ?: "none"} retry_delay_ms=$backoff reason=$safeMsg",
                        accessToken,
                    )
                    publishIfCurrent(gen, WorkerWebSocketState.RECONNECTING, safeMsg)
                }
            } catch (error: WsProtocolException) {
                logSafe(
                    "stage=protocol_error attempt=$attempt endpoint=$safeEndpoint " +
                        "code=${error.closeCode ?: "none"} reason=${sanitizeWsMessage(error.message ?: "", accessToken)}",
                    accessToken,
                )
                shouldRetry = handleDisconnect(
                    gen,
                    WsDisconnect(error.closeCode, error.message ?: "WebSocket protocol error"),
                    accessToken,
                )
            } catch (error: Exception) {
                if (!isGenerationCurrent(gen)) return
                val safeMsg = sanitizeWsMessage(error.message ?: "WebSocket disconnected", accessToken)
                logSafe(
                    "stage=transport_error attempt=$attempt endpoint=$safeEndpoint " +
                        "retry_delay_ms=$backoff reason=$safeMsg",
                    accessToken,
                )
                publishIfCurrent(gen, WorkerWebSocketState.RECONNECTING, safeMsg)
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
            logSafe("stage=retry_scheduled attempt=$attempt retry_delay_ms=$backoff endpoint=$safeEndpoint", accessToken)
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
                logSafe("stage=heartbeat_sent connection_id=${sanitizeWsMessage(connection.ready.connectionId, accessToken)}", accessToken)
                delayFn(heartbeatIntervalMillis)
            }
        }
        try {
            while (currentCoroutineContext().isActive && isGenerationCurrent(gen) && canConnect()) {
                when (val event = connection.readEvent()) {
                    is WsServerEvent.HeartbeatAck -> {
                        if (isGenerationCurrent(gen)) {
                            _lastHeartbeatAckAt.value = clock().toString()
                            logSafe(
                                "stage=heartbeat_ack connection_id=${sanitizeWsMessage(connection.ready.connectionId, accessToken)} " +
                                    "status=${sanitizeWsMessage(event.ack.status.orEmpty(), accessToken)}",
                                accessToken,
                            )
                        }
                    }
                    is WsServerEvent.StateEvent -> {
                        if (isGenerationCurrent(gen)) {
                            val stateEvent = event.event
                            recordCoordinatorInstance(stateEvent.instanceId, accessToken)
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
        if (event.instanceId != null && event.instanceId != lastEventInstanceId) {
            lastEventInstanceId = event.instanceId
            lastEventSequence = 0L
        }
        if (event.sequence <= lastEventSequence) {
            return false
        }
        lastEventSequence = event.sequence
        true
    }

    private fun recordCoordinatorInstance(instanceId: String?, accessToken: String?) {
        if (instanceId.isNullOrBlank()) return
        val previous = synchronized(lock) {
            val prev = lastCoordinatorInstanceId
            lastCoordinatorInstanceId = instanceId
            prev
        }
        if (previous != null && previous != instanceId) {
            logSafe("stage=coordinator_instance_changed previous=$previous current=$instanceId", accessToken)
        }
    }

    private fun logSafe(message: String, secret: String?) {
        try {
            logger(sanitizeAuthMessage(message, listOf(secret)))
        } catch (_: Exception) {
            // Diagnostics must never interrupt WebSocket lifecycle.
        }
    }

    private fun handleDisconnect(
        gen: Long,
        disconnect: WsDisconnect,
        accessToken: String,
    ): Boolean {
        if (!isGenerationCurrent(gen)) return false
        val code = disconnect.closeCode
        val reason = disconnect.reason.lowercase()
        logSafe("stage=disconnected code=${code ?: "none"} reason=${sanitizeWsMessage(reason, accessToken)}", accessToken)
        return when {
            code == 4401 && (reason == "session_expired" || reason == "session expired") -> {
                logSafe("stage=auth_classification class=session_expired", accessToken)
                publishIfCurrent(gen, WorkerWebSocketState.EXPIRED, "Session expired")
                onAuthSignal(WorkerWebSocketState.EXPIRED, "session_expired")
                false
            }
            code == 4401 && (
                reason == "node unpaired" ||
                    reason == "node_unpaired" ||
                    reason == "access_revoked"
                ) -> {
                logSafe("stage=auth_classification class=access_revoked", accessToken)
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
                logSafe("stage=auth_classification class=${sanitizeWsMessage(reason, accessToken)}", accessToken)
                publishIfCurrent(gen, WorkerWebSocketState.REVOKED, "Session access revoked")
                onAuthSignal(WorkerWebSocketState.REVOKED, reason)
                false
            }
            code == 4401 -> {
                val authClass = reason.ifBlank { "invalid_authentication" }
                logSafe("stage=auth_classification class=${sanitizeWsMessage(authClass, accessToken)}", accessToken)
                publishIfCurrent(gen, WorkerWebSocketState.REVOKED, "WebSocket unauthorized")
                onAuthSignal(WorkerWebSocketState.REVOKED, authClass)
                false
            }
            code == 4406 -> {
                logSafe("stage=auth_classification class=protocol_version_mismatch", accessToken)
                publishIfCurrent(gen, WorkerWebSocketState.AUTH_FAILED, "Protocol version mismatch")
                onAuthSignal(WorkerWebSocketState.AUTH_FAILED, "protocol_version_mismatch")
                false
            }
            code == 4001 && (reason == "session renewed" || reason == "session_renewed") -> {
                logSafe("stage=session_renewed_close", accessToken)
                onAuthSignal(WorkerWebSocketState.RECONNECTING, "session_renewed")
                if (!canConnect()) {
                    publishIfCurrent(gen, WorkerWebSocketState.DISCONNECTED, "Refreshing session")
                    false
                } else {
                    publishIfCurrent(gen, WorkerWebSocketState.RECONNECTING, "Session renewed; reconnecting")
                    true
                }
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
