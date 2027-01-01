package com.pocketcompute.androidworker.connectivity

import android.app.Application
import android.content.Context
import android.provider.Settings
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.pocketcompute.androidworker.auth.AndroidKeystoreCredentialStore
import com.pocketcompute.androidworker.auth.AuthBackoffOps
import com.pocketcompute.androidworker.auth.AuthHttpResponse
import com.pocketcompute.androidworker.auth.AuthorizedHttpTransport
import com.pocketcompute.androidworker.auth.CoordinatorVerifyResult
import com.pocketcompute.androidworker.auth.DelayedAuthSyncScheduler
import com.pocketcompute.androidworker.auth.OperationBackoffController
import com.pocketcompute.androidworker.auth.WorkerAuthCoordinator
import com.pocketcompute.androidworker.auth.parseRetryAfterSeconds
import com.pocketcompute.androidworker.auth.WorkerAuthState
import com.pocketcompute.androidworker.auth.WorkerPairingClient
import com.pocketcompute.androidworker.auth.containsHeaderControlChars
import com.pocketcompute.androidworker.ws.WorkerWebSocketClient
import com.pocketcompute.androidworker.ws.WorkerWebSocketManager
import com.pocketcompute.androidworker.ws.WorkerWebSocketState
import com.pocketcompute.androidworker.ws.WsCoordinatorVerification
import com.pocketcompute.androidworker.profile.AndroidCapabilityProfile
import com.pocketcompute.androidworker.profile.AndroidHardwareProfiler
import com.pocketcompute.androidworker.profile.ProtocolCapabilityMapper
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.time.Duration
import java.time.Instant
import java.time.format.DateTimeParseException
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.withTimeoutOrNull

const val MAX_RESPONSE_BODY_BYTES = 64 * 1024
const val DEFAULT_COORDINATOR_HOST = "127.0.0.1"
const val DEFAULT_COORDINATOR_PORT = 8000
const val DEFAULT_COORDINATOR_ID = "windows-coordinator"
const val STALE_E2E_COORDINATOR_PORT = 18000

private val ENDPOINT_NODE_ID_PATTERN = Regex("^[A-Za-z0-9_.:-]{1,128}$")

data class CoordinatorEndpoint(
    val host: String = DEFAULT_COORDINATOR_HOST,
    val port: Int = DEFAULT_COORDINATOR_PORT,
    val expectedCoordinatorId: String = DEFAULT_COORDINATOR_ID,
) {
    init {
        require(host == "127.0.0.1" || host == "localhost") { "USB connectivity only permits loopback" }
        require(port in 1..65535) { "Coordinator port must be between 1 and 65535" }
        require(expectedCoordinatorId.matches(Regex("[A-Za-z0-9_.:-]+"))) { "Invalid coordinator identity" }
    }

    val baseUrl: String
        get() = "http://$host:$port"

    fun url(path: String): String = "$baseUrl$path"

    fun webSocketUrl(nodeId: String): String {
        require(ENDPOINT_NODE_ID_PATTERN.matches(nodeId)) { "Invalid worker nodeId" }
        return "ws://$host:$port/api/v1/ws/worker/$nodeId"
    }
}

data class WorkerIdentity(val appId: String, val appVersion: String, val deviceId: String)

enum class ConnectivityState { DISCONNECTED, CONNECTING, RETRYING, CONNECTED, FAILED }

data class ConnectivityResult(val state: ConnectivityState, val attempts: Int, val error: String? = null)

data class ConnectivityMonitorConfig(
    val healthPollIntervalMillis: Long = 15_000L,
    val initialBackoffMillis: Long = 1_000L,
    val maxBackoffMillis: Long = 30_000L,
) {
    init {
        require(healthPollIntervalMillis > 0) { "healthPollIntervalMillis must be positive" }
        require(initialBackoffMillis > 0) { "initialBackoffMillis must be positive" }
        require(maxBackoffMillis >= initialBackoffMillis) { "maxBackoffMillis must not be less than initialBackoffMillis" }
    }
}

data class HttpResponse(
    val statusCode: Int,
    val body: String,
    val retryAfterSeconds: Long? = null,
    val dateHeader: String? = null,
)

class HttpStatusException(val statusCode: Int) : IOException("coordinator returned HTTP $statusCode")

class InvalidResponseException(message: String) : IOException(message)

interface ConnectivitySession {
    val state: ConnectivityState
    val lastError: String?
    suspend fun connect(canStart: () -> Boolean = { true }): ConnectivityResult
    suspend fun checkHealth(canContinue: () -> Boolean = { true }): Boolean
    fun disconnect()
}

fun interface HttpTransport {
    suspend fun request(method: String, url: String, body: String?, connectTimeoutMillis: Int, readTimeoutMillis: Int): HttpResponse
}

interface CancellableHttpTransport : HttpTransport {
    fun cancel()
    fun close()
}

internal class CancellationDispatcher(
    private val maxPendingCancellations: Int = DEFAULT_MAX_PENDING_CANCELLATIONS,
    internal val executor: ThreadPoolExecutor = defaultExecutor(),
) {
    init {
        require(maxPendingCancellations > 0) { "maxPendingCancellations must be positive" }
    }

    private val lock = Any()
    private val pending = ArrayDeque<HttpURLConnection>()
    private val scheduled = AtomicBoolean(false)

    fun submit(connection: HttpURLConnection) {
        synchronized(lock) {
            if (pending.none { it === connection }) {
                if (pending.size >= maxPendingCancellations) {
                    pending.removeFirst()
                }
                pending.addLast(connection)
            }
        }
        schedule()
    }

    internal fun pendingCount(): Int = synchronized(lock) { pending.size }

    internal fun isScheduled(): Boolean = scheduled.get()

    private fun schedule() {
        if (!scheduled.compareAndSet(false, true)) return
        var submitted = false
        try {
            executor.execute {
                try {
                    while (true) {
                        val connection = synchronized(lock) {
                            pending.removeFirstOrNull()
                        } ?: break
                        safelyDisconnect(connection)
                    }
                } finally {
                    scheduled.set(false)
                    val hasMore = synchronized(lock) { pending.isNotEmpty() }
                    if (hasMore) schedule()
                }
            }
            submitted = true
        } catch (_: Exception) {
            // Cancellation is best effort; request timeouts remain the final boundary.
        } finally {
            if (!submitted) scheduled.set(false)
        }
    }

    fun safelyDisconnect(connection: HttpURLConnection) {
        try {
            connection.disconnect()
        } catch (_: Exception) {
            // Cancellation is best effort; the request's timeout remains the
            // final cleanup boundary if the platform rejects disconnect().
        }
    }

    companion object {
        internal const val DEFAULT_MAX_PENDING_CANCELLATIONS = 64

        internal fun defaultExecutor(): ThreadPoolExecutor = ThreadPoolExecutor(
            1,
            1,
            1L,
            TimeUnit.SECONDS,
            LinkedBlockingQueue(1),
            { runnable -> Thread(runnable, "pocketcompute-http-cancel").apply { isDaemon = true } },
            ThreadPoolExecutor.AbortPolicy(),
        ).apply { allowCoreThreadTimeOut(true) }
    }
}

internal val HttpCancellationDispatcher = CancellationDispatcher()

class UrlConnectionTransport internal constructor(
    private val connectionFactory: (String) -> HttpURLConnection = { url -> URL(url).openConnection() as HttpURLConnection },
) : CancellableHttpTransport {
    constructor() : this({ url -> URL(url).openConnection() as HttpURLConnection })

    private val activeLock = Any()
    @Volatile private var activeConnection: HttpURLConnection? = null
    private var cancellationEpoch = 0L

    override suspend fun request(method: String, url: String, body: String?, connectTimeoutMillis: Int, readTimeoutMillis: Int): HttpResponse =
        request(
            method = method,
            url = url,
            body = body,
            headers = emptyMap(),
            connectTimeoutMillis = connectTimeoutMillis,
            readTimeoutMillis = readTimeoutMillis,
        )

    suspend fun request(
        method: String,
        url: String,
        body: String?,
        headers: Map<String, String>,
        connectTimeoutMillis: Int,
        readTimeoutMillis: Int,
    ): HttpResponse {
        currentCoroutineContext().ensureActive()
        val requestEpoch = synchronized(activeLock) { cancellationEpoch }
        val connection = connectionFactory(url)
        val cancelBeforeRegistration = synchronized(activeLock) {
            if (requestEpoch != cancellationEpoch) {
                true
            } else {
                activeConnection = connection
                false
            }
        }
        if (cancelBeforeRegistration) {
            HttpCancellationDispatcher.safelyDisconnect(connection)
            throw CancellationException("HTTP request cancelled before registration")
        }
        return try {
            connection.requestMethod = method
            connection.instanceFollowRedirects = false
            connection.connectTimeout = connectTimeoutMillis
            connection.readTimeout = readTimeoutMillis
            connection.setRequestProperty("Accept", "application/json")
            var hasContentType = false
            for ((name, value) in headers) {
                require(!containsHeaderControlChars(name) && !containsHeaderControlChars(value)) {
                    "HTTP header contains invalid control characters"
                }
                if (name.equals("Content-Type", ignoreCase = true)) {
                    hasContentType = true
                }
                connection.setRequestProperty(name, value)
            }
            if (body != null) {
                connection.doOutput = true
                if (!hasContentType) {
                    connection.setRequestProperty("Content-Type", "application/json")
                }
                connection.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
            val status = connection.responseCode
            val retryAfterSeconds = parseRetryAfterSeconds(connection.getHeaderField("Retry-After"))
            val dateHeader = connection.getHeaderField("Date")
            val stream = if (status in 200..399) connection.inputStream else connection.errorStream
            val responseBody = stream?.use {
                readLimited(it) { synchronized(activeLock) { cancellationEpoch != requestEpoch } }
            }.orEmpty()
            HttpResponse(status, responseBody, retryAfterSeconds, dateHeader)
        } finally {
            synchronized(activeLock) {
                if (activeConnection === connection) activeConnection = null
            }
            HttpCancellationDispatcher.safelyDisconnect(connection)
        }
    }

    fun asAuthorizedTransport(): AuthorizedHttpTransport = AuthorizedHttpTransport { method, url, body, headers, connectTimeoutMillis, readTimeoutMillis ->
        val response = request(
            method = method,
            url = url,
            body = body,
            headers = headers,
            connectTimeoutMillis = connectTimeoutMillis,
            readTimeoutMillis = readTimeoutMillis,
        )
        AuthHttpResponse(
            statusCode = response.statusCode,
            body = response.body,
            retryAfterSeconds = response.retryAfterSeconds,
            dateHeader = response.dateHeader,
        )
    }

    override fun cancel() {
        val connection = synchronized(activeLock) {
            cancellationEpoch += 1
            activeConnection
        }
        if (connection != null) {
            HttpCancellationDispatcher.submit(connection)
        }
    }

    override fun close() {
        cancel()
    }

    internal fun hasActiveConnection(): Boolean = synchronized(activeLock) { activeConnection != null }

    private fun readLimited(stream: java.io.InputStream, isCancelled: () -> Boolean): String {
        val output = java.io.ByteArrayOutputStream()
        val buffer = ByteArray(4096)
        var total = 0
        while (true) {
            if (isCancelled()) throw CancellationException("HTTP request cancelled")
            val count = stream.read(buffer)
            if (count < 0) break
            total += count
            if (total > MAX_RESPONSE_BODY_BYTES) throw InvalidResponseException("response body exceeds 64 KiB")
            output.write(buffer, 0, count)
        }
        return output.toString(Charsets.UTF_8.name())
    }
}

class CoordinatorConnectivityClient(
    private val endpoint: CoordinatorEndpoint,
    private val identity: WorkerIdentity,
    private val transport: HttpTransport = UrlConnectionTransport(),
    private val connectTimeoutMillis: Int = 3_000,
    private val readTimeoutMillis: Int = 3_000,
    private val onStateChanged: (ConnectivityState) -> Unit = {},
) : ConnectivitySession {
    @Volatile override var state: ConnectivityState = ConnectivityState.DISCONNECTED
        private set
    @Volatile override var lastError: String? = null
        private set
    private val operationLock = Mutex()
    private val stateLock = Any()
    private var operationSequence = 0L
    private var disconnected = true

    init {
        require(connectTimeoutMillis > 0 && readTimeoutMillis > 0) { "timeouts must be positive" }
    }

    override suspend fun connect(canStart: () -> Boolean): ConnectivityResult {
        currentCoroutineContext().ensureActive()
        if (!canStart()) return ConnectivityResult(ConnectivityState.DISCONNECTED, 0, "monitor is inactive")
        if (!operationLock.tryLock()) return ConnectivityResult(currentState(), 0, "connection operation already in progress")
        return try {
            val operation = synchronized(stateLock) {
                if (!canStart()) {
                    return ConnectivityResult(ConnectivityState.DISCONNECTED, 0, "monitor is inactive")
                }
                if (!disconnected && state == ConnectivityState.CONNECTED) {
                    return ConnectivityResult(state, 0)
                }
                disconnected = false
                operationSequence += 1
                val retrying = state == ConnectivityState.FAILED || lastError != null
                lastError = null
                publishStateLocked(if (retrying) ConnectivityState.RETRYING else ConnectivityState.CONNECTING)
                operationSequence
            }
            try {
                validateHealth(request("GET", endpoint.url("/health"), operation = operation, canContinue = canStart))
                validateHandshake(request("GET", endpoint.url("/api/v1/handshake"), operation = operation, canContinue = canStart))
                validateAnnouncement(request("POST", endpoint.url("/api/v1/connectivity/announce"), JsonCodec.announcement(identity), operation = operation, canContinue = canStart))
                synchronized(stateLock) {
                    if (!canStart()) throw CancellationException("monitor lifecycle is stale")
                    ensureCurrentLocked(operation)
                    lastError = null
                    publishStateLocked(ConnectivityState.CONNECTED)
                    ConnectivityResult(ConnectivityState.CONNECTED, 1)
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: HttpStatusException) {
                failure(error.message ?: "coordinator returned HTTP ${error.statusCode}", operation)
            } catch (error: InvalidResponseException) {
                failure(error.message ?: "invalid coordinator response", operation)
            } catch (error: IOException) {
                failure(error.message ?: "coordinator connection failed", operation)
            }
        } finally {
            operationLock.unlock()
        }
    }

    override fun disconnect() {
        synchronized(stateLock) {
            operationSequence += 1
            disconnected = true
            lastError = null
            publishStateLocked(ConnectivityState.DISCONNECTED)
        }
        (transport as? CancellableHttpTransport)?.cancel()
    }

    override suspend fun checkHealth(canContinue: () -> Boolean): Boolean {
        currentCoroutineContext().ensureActive()
        if (!canContinue()) return false
        if (!operationLock.tryLock()) return false
        return try {
            val operation = synchronized(stateLock) {
                if (!canContinue() || disconnected || state != ConnectivityState.CONNECTED) {
                    return false
                }
                operationSequence
            }
            try {
                validateHealth(request("GET", endpoint.url("/health"), operation = operation, canContinue = canContinue))
                ensureCurrent(operation, canContinue)
                true
            } catch (error: CancellationException) {
                if (!currentCoroutineContext().isActive) throw error
                false
            } catch (error: HttpStatusException) {
                healthFailure(error.message ?: "coordinator health check failed", operation)
                false
            } catch (error: InvalidResponseException) {
                healthFailure(error.message ?: "invalid health response", operation)
                false
            } catch (error: IOException) {
                healthFailure(error.message ?: "coordinator health check failed", operation)
                false
            }
        } finally {
            operationLock.unlock()
        }
    }

    private suspend fun request(method: String, url: String, body: String? = null, operation: Long, canContinue: () -> Boolean): HttpResponse {
        ensureCurrent(operation, canContinue)
        val response = transport.request(method, url, body, connectTimeoutMillis, readTimeoutMillis)
        ensureCurrent(operation, canContinue)
        if (response.statusCode !in 200..299) throw HttpStatusException(response.statusCode)
        return response
    }

    private suspend fun ensureCurrent(operation: Long, canContinue: () -> Boolean) {
        currentCoroutineContext().ensureActive()
        if (!canContinue()) throw CancellationException("monitor lifecycle is stale")
        synchronized(stateLock) { ensureCurrentLocked(operation) }
    }

    private fun ensureCurrentLocked(operation: Long) {
        if (disconnected || operationSequence != operation) throw CancellationException("connection operation is stale")
    }

    private fun failure(error: String, operation: Long): ConnectivityResult = synchronized(stateLock) {
        if (operationSequence == operation && !disconnected) {
            lastError = error
            publishStateLocked(ConnectivityState.FAILED)
            ConnectivityResult(ConnectivityState.FAILED, 1, error)
        } else {
            ConnectivityResult(state, 1, error)
        }
    }

    private fun healthFailure(error: String, operation: Long) {
        var invalidate = false
        synchronized(stateLock) {
            if (operationSequence == operation && !disconnected) {
                operationSequence += 1
                disconnected = true
                lastError = error
                publishStateLocked(ConnectivityState.DISCONNECTED)
                invalidate = true
            }
        }
        if (invalidate) (transport as? CancellableHttpTransport)?.cancel()
    }

    private fun currentState(): ConnectivityState = synchronized(stateLock) { state }

    private fun publishStateLocked(value: ConnectivityState) {
        state = value
        try {
            onStateChanged(value)
        } catch (error: CancellationException) {
            throw error
        } catch (_: Exception) {
            // Listener exceptions must not corrupt connectivity state transitions.
        }
    }

    fun close() {
        disconnect()
        (transport as? CancellableHttpTransport)?.close()
    }

    private fun validateHealth(response: HttpResponse) {
        val json = JsonCodec.parse(response.body)
        requireString(json, "status", "ok")
        validateProtocol(json)
    }

    private fun validateHandshake(response: HttpResponse) {
        val json = JsonCodec.parse(response.body)
        requireString(json, "coordinator_id", endpoint.expectedCoordinatorId)
        requireString(json, "role", "coordinator")
        validateProtocol(json)
        if (json.opt("authentication_required") !is Boolean) throw InvalidResponseException("authentication_required must be a boolean")
        val endpoints = json.opt("supported_endpoints")
        if (endpoints !is JSONArray) throw InvalidResponseException("supported_endpoints must be an array")
        for (index in 0 until endpoints.length()) {
            if (endpoints.opt(index) !is String) throw InvalidResponseException("supported_endpoints must contain strings")
        }
    }

    private fun validateAnnouncement(response: HttpResponse) {
        val json = JsonCodec.parse(response.body)
        requireString(json, "status", "connected")
        requireString(json, "coordinator_id", endpoint.expectedCoordinatorId)
        validateProtocol(json)
    }

    private fun validateProtocol(json: JSONObject) {
        val version = json.opt("protocol_version")
        if (version !is String || !version.matches(Regex("^\\d+\\.\\d+\\.\\d+$")) || version.substringBefore('.') != "1") {
            throw InvalidResponseException("protocol major version mismatch or invalid version")
        }
    }

    private fun requireString(json: JSONObject, field: String, expected: String) {
        if (json.opt(field) !is String || json.getString(field) != expected) throw InvalidResponseException("invalid coordinator response field: $field")
    }

}

internal object JsonCodec {
    fun announcement(identity: WorkerIdentity): String = JSONObject().apply {
        put("app_id", identity.appId)
        put("app_version", identity.appVersion)
        put("device_id", identity.deviceId)
        put("platform", "android")
        put("transport", "usb-adb")
        put("protocol_version", "1.0.0")
    }.toString()

    fun parse(input: String): JSONObject {
        if (input.toByteArray(Charsets.UTF_8).size > MAX_RESPONSE_BODY_BYTES) throw InvalidResponseException("response body exceeds 64 KiB")
        return try {
            JSONObject(input)
        } catch (_: JSONException) {
            throw InvalidResponseException("invalid JSON response")
        }
    }
}

class CoordinatorConnectivityMonitor(
    private val session: ConnectivitySession,
    private val config: ConnectivityMonitorConfig = ConnectivityMonitorConfig(),
    private val onError: (String?) -> Unit = {},
) {
    private data class LifecycleState(
        val foreground: Boolean,
        val monitoringEnabled: Boolean,
        val generation: Long,
    ) {
        val active: Boolean get() = foreground && monitoringEnabled
    }

    private val wakeRequests = Channel<Unit>(Channel.CONFLATED)
    private val monitorLock = Any()
    private val resetBackoff = AtomicBoolean(false)
    // Lifecycle snapshots are mutated exclusively under monitorLock and read
    // lock-free so session.connect()/checkHealth() callbacks never create a
    // stateLock -> monitorLock inversion with setActive()/setMonitoringEnabled()/stop().
    private val lifecycleState = AtomicReference(
        LifecycleState(foreground = false, monitoringEnabled = true, generation = 0L),
    )
    private var monitorJob: Job? = null

    fun start(scope: CoroutineScope) {
        synchronized(monitorLock) {
            if (monitorJob?.isActive == true) return
            monitorJob = scope.launch(Dispatchers.IO) { runLoop() }
        }
    }

    fun setActive(value: Boolean) {
        var shouldWake = false
        synchronized(monitorLock) {
            val current = lifecycleState.get()
            val nextActive = value && current.monitoringEnabled
            val nextGeneration = if (current.active != nextActive) {
                current.generation + 1
            } else {
                current.generation
            }
            val next = current.copy(foreground = value, generation = nextGeneration)
            lifecycleState.set(next)
            if (next.active) {
                resetBackoff.set(true)
                shouldWake = true
            }
            if (!next.active) {
                try {
                    session.disconnect()
                } catch (_: Exception) {
                    // Best-effort disconnect on background transition.
                }
                if (current.active) shouldWake = true
            }
        }
        if (shouldWake) wakeRequests.trySend(Unit)
    }

    fun setMonitoringEnabled(enabled: Boolean) {
        var shouldWake = false
        synchronized(monitorLock) {
            val current = lifecycleState.get()
            val nextGeneration = if (current.monitoringEnabled != enabled) {
                current.generation + 1
            } else {
                current.generation
            }
            val next = current.copy(monitoringEnabled = enabled, generation = nextGeneration)
            lifecycleState.set(next)
            if (enabled) {
                resetBackoff.set(true)
                shouldWake = next.active && (
                    !current.monitoringEnabled ||
                        session.state == ConnectivityState.DISCONNECTED ||
                        session.state == ConnectivityState.FAILED
                    )
            } else {
                try {
                    session.disconnect()
                } catch (_: Exception) {
                    // Best-effort disconnect on manual pause.
                }
                shouldWake = true
            }
        }
        if (shouldWake) wakeRequests.trySend(Unit)
    }

    fun isMonitoringEnabled(): Boolean = lifecycleState.get().monitoringEnabled

    fun requestImmediateCheck() {
        if (isActive()) wakeRequests.trySend(Unit)
    }

    fun stop() {
        synchronized(monitorLock) {
            val current = lifecycleState.get()
            lifecycleState.set(current.copy(foreground = false, generation = current.generation + 1))
            try {
                session.disconnect()
            } catch (_: Exception) {
                // Best-effort disconnect on monitor stop.
            } finally {
                monitorJob?.cancel()
                monitorJob = null
            }
        }
        // The channel deliberately remains open for the lifetime of the monitor
        // object. Cancellation of the job is the lifecycle boundary; closing a
        // channel here races with a later foreground transition and can throw
        // ClosedReceiveChannelException.
    }

    private suspend fun runLoop() {
        var backoff = config.initialBackoffMillis
        while (currentCoroutineContext().isActive) {
            var activeGeneration: Long? = null
            try {
                val snapshot = lifecycleState.get()
                if (!snapshot.active) {
                    wakeRequests.receive()
                    continue
                }
                activeGeneration = snapshot.generation
                drainWakeRequests()
                if (resetBackoff.compareAndSet(true, false)) backoff = config.initialBackoffMillis
                if (!isGenerationCurrent(activeGeneration)) continue
                if (session.state != ConnectivityState.CONNECTED) {
                    val result = session.connect { isGenerationCurrent(activeGeneration) }
                    if (!isGenerationCurrent(activeGeneration)) continue
                    if (result.state == ConnectivityState.CONNECTED) {
                        backoff = config.initialBackoffMillis
                        reportError(activeGeneration, null)
                        waitForNextCheck(config.healthPollIntervalMillis)
                    } else {
                        reportError(activeGeneration, result.error ?: session.lastError)
                        backoff = waitAndAdvanceBackoff(backoff, activeGeneration)
                    }
                } else if (session.checkHealth { isGenerationCurrent(activeGeneration) }) {
                    if (!isGenerationCurrent(activeGeneration)) continue
                    backoff = config.initialBackoffMillis
                    reportError(activeGeneration, null)
                    waitForNextCheck(config.healthPollIntervalMillis)
                } else {
                    if (!isGenerationCurrent(activeGeneration)) continue
                    reportError(activeGeneration, session.lastError ?: "coordinator health check failed")
                    backoff = waitAndAdvanceBackoff(backoff, activeGeneration)
                }
            } catch (_: CancellationException) {
                if (!currentCoroutineContext().isActive) return
                val generation = activeGeneration
                // A lifecycle disconnect can cancel an in-flight request just as
                // foreground resumes. Never let that race terminate monitoring,
                // and do not back off when the lifecycle generation has changed.
                if (generation != null && isGenerationCurrent(generation)) {
                    backoff = waitAndAdvanceBackoff(backoff, generation)
                }
            } catch (error: Exception) {
                if (!currentCoroutineContext().isActive) return
                val generation = activeGeneration
                if (generation != null && !isGenerationCurrent(generation)) continue
                if (generation == null && !isActive()) continue
                try {
                    session.disconnect()
                } catch (_: Exception) {
                    // Best-effort cleanup after unexpected failure.
                }
                reportError(generation, error.message ?: "unexpected connectivity monitor failure")
                if (generation != null && isGenerationCurrent(generation)) {
                    backoff = waitAndAdvanceBackoff(backoff, generation)
                }
            }
        }
    }

    private fun isActive(): Boolean = lifecycleState.get().active

    private fun isGenerationCurrent(generation: Long): Boolean {
        val snapshot = lifecycleState.get()
        return snapshot.active && snapshot.generation == generation
    }

    private fun drainWakeRequests() {
        while (wakeRequests.tryReceive().isSuccess) {
            // Consume stale wake signals accumulated prior to starting this cycle.
        }
    }

    private fun reportError(generation: Long?, message: String?) {
        synchronized(monitorLock) {
            val snapshot = lifecycleState.get()
            if (!snapshot.active || (generation != null && snapshot.generation != generation)) return
            try {
                onError(message)
            } catch (error: CancellationException) {
                throw error
            } catch (_: Exception) {
                // Error listener failures must not terminate monitoring.
            }
        }
    }

    private fun nextBackoff(current: Long): Long =
        if (current >= config.maxBackoffMillis || current > config.maxBackoffMillis / 2) {
            config.maxBackoffMillis
        } else {
            current * 2
        }

    private suspend fun waitAndAdvanceBackoff(current: Long, generation: Long): Long {
        waitForNextCheck(current)
        return if (isGenerationCurrent(generation)) nextBackoff(current) else config.initialBackoffMillis
    }

    private suspend fun waitForNextCheck(timeoutMillis: Long) {
        withTimeoutOrNull(timeoutMillis) { wakeRequests.receive() }
    }
}

internal class CoordinatorConnectivityController(
    private val monitor: CoordinatorConnectivityMonitor,
    val state: MutableStateFlow<ConnectivityState>,
    val error: MutableStateFlow<String?>,
    val monitoringEnabled: MutableStateFlow<Boolean>,
    scope: CoroutineScope,
    private val onDispose: () -> Unit = {},
) {
    private val controlLock = Any()
    @Volatile private var cleared = false

    init {
        monitor.start(scope)
    }

    fun onForeground() {
        synchronized(controlLock) {
            if (!cleared) monitor.setActive(true)
        }
    }

    fun onBackground() {
        synchronized(controlLock) {
            if (!cleared) {
                monitor.setActive(false)
                error.value = null
            }
        }
    }

    fun connect() {
        synchronized(controlLock) {
            if (cleared) return
            val currentState = state.value
            if (monitoringEnabled.value && (
                    currentState == ConnectivityState.CONNECTING ||
                        currentState == ConnectivityState.RETRYING ||
                        currentState == ConnectivityState.CONNECTED
                    )
            ) {
                return
            }
            error.value = null
            monitoringEnabled.value = true
            monitor.setMonitoringEnabled(true)
        }
    }

    fun disconnect() {
        synchronized(controlLock) {
            if (cleared) return
            monitoringEnabled.value = false
            monitor.setMonitoringEnabled(false)
            error.value = null
        }
    }

    fun dispose() {
        synchronized(controlLock) {
            if (cleared) return
            cleared = true
            monitor.stop()
            onDispose()
        }
    }
}

internal fun computePreExpiryRenewalDelayMillis(
    expiresAt: String?,
    renewThreshold: Duration,
    now: Instant,
    minRetryDelayMillis: Long = 5_000L,
): Long? {
    if (expiresAt.isNullOrBlank()) return null
    val expiry = try {
        Instant.parse(expiresAt)
    } catch (_: DateTimeParseException) {
        return null
    }
    val renewAt = expiry.minus(renewThreshold)
    val rawDelay = Duration.between(now, renewAt).toMillis()
    return if (rawDelay <= 0L) minRetryDelayMillis else rawDelay
}

class CoordinatorConnectivityViewModel(application: Application) : AndroidViewModel(application) {
    val state = MutableStateFlow(ConnectivityState.DISCONNECTED)
    val error = MutableStateFlow<String?>(null)
    val monitoringEnabled = MutableStateFlow(true)
    @Volatile private var cleared = false
    @Volatile private var isForeground = false
    private val authJobLock = Any()
    private val activeAuthJobs = mutableSetOf<Job>()
    private var authLifecycleGeneration = 0L
    private var authSyncInFlight = false
    private var authSyncRerunRequested = false
    private var disconnectAuthJob: Job? = null
    private var authSyncRetryJob: Job? = null
    private var pairingWatcherJob: Job? = null
    private var renewalTimerJob: Job? = null
    private var authDisconnectNotified = false
    private val renewLeadTime: Duration = Duration.ofMinutes(5)
    private val _capabilityProfile = MutableStateFlow<AndroidCapabilityProfile?>(null)
    private val endpoint = CoordinatorEndpointPreferences.load(application)
    private val credentialStore = AndroidKeystoreCredentialStore(application)
    private val identity = AndroidWorkerIdentity.from(application, credentialStore.getOrCreateNodeId())
    private val authTransport = UrlConnectionTransport()
    // CLOCK_BOOTTIME: keeps advancing during Android deep sleep so lease/verify/backoff ages stay accurate.
    private val bootClockMillis: () -> Long = { android.os.SystemClock.elapsedRealtime() }
    private val backoffController = OperationBackoffController(clockMillis = bootClockMillis)
    private val delayedAuthSyncScheduler = DelayedAuthSyncScheduler()
    private val authCoordinator = WorkerAuthCoordinator(
        store = credentialStore,
        client = WorkerPairingClient(endpoint.baseUrl, authTransport.asAuthorizedTransport()),
        displayName = android.os.Build.MODEL?.takeIf { it.isNotBlank() } ?: "Android Worker",
        agentVersion = identity.appVersion,
        capabilityProfileProvider = { buildCapabilityProfileJson(application) },
        renewThreshold = renewLeadTime,
        expectedCoordinatorId = endpoint.expectedCoordinatorId,
        requireCoordinatorIdentityVerification = true,
        backoffController = backoffController,
    )
    private val wsManager = WorkerWebSocketManager(
        connector = WorkerWebSocketClient(),
        wsUrlProvider = { endpoint.webSocketUrl(authCoordinator.nodeId.value) },
        accessTokenProvider = { credentialStore.load().accessToken },
        expectedNodeIdProvider = { authCoordinator.nodeId.value },
        canConnect = {
            !cleared &&
                isForeground &&
                monitoringEnabled.value &&
                state.value == ConnectivityState.CONNECTED &&
                authCoordinator.state.value == WorkerAuthState.AUTHENTICATED &&
                !authCoordinator.coordinatorTrustRequired.value &&
                !authCoordinator.coordinatorIdentityMismatch.value
        },
        verifyCoordinatorBeforeConnect = {
            val expectedGen = synchronized(authJobLock) { authLifecycleGeneration }
            when (
                val result = authCoordinator.verifyCoordinatorIdentity(
                    shouldApply = { isAuthGenerationCurrent(expectedGen) },
                )
            ) {
                is CoordinatorVerifyResult.Ok -> WsCoordinatorVerification.Ok
                is CoordinatorVerifyResult.IdentityMismatch -> WsCoordinatorVerification.IdentityMismatch(result.message)
                is CoordinatorVerifyResult.TrustRequired -> WsCoordinatorVerification.TrustRequired(result.message)
                is CoordinatorVerifyResult.TransientError -> WsCoordinatorVerification.TransientError(result.message)
            }
        },
        onAuthSignal = { wsState, reason ->
            if (cleared) return@WorkerWebSocketManager
            when {
                wsState == WorkerWebSocketState.AUTH_FAILED &&
                    (reason == "coordinator_identity_mismatch" || reason == "coordinator_trust_required") -> {
                    stopAuthSyncWatcher()
                    stopRenewalTimer()
                }
                wsState == WorkerWebSocketState.EXPIRED || wsState == WorkerWebSocketState.REVOKED -> {
                    scheduleCoalescedAuthSync(bypassBackoff = true)
                }
                wsState == WorkerWebSocketState.RECONNECTING && reason == "session_renewed" -> {
                    // Only trigger sync if we are not already mid-renewal.
                    if (authCoordinator.state.value != WorkerAuthState.AUTHENTICATING) {
                        scheduleCoalescedAuthSync()
                    }
                }
            }
        },
        onStateEvent = { stateEvent ->
            if (!cleared) {
                when (stateEvent.eventType) {
                    "worker.session.revoked", "worker.removed" -> {
                        executionCoordinator.stop()
                        scheduleCoalescedAuthSync(bypassBackoff = true)
                    }
                    "worker.session.renewed" -> {
                        if (authCoordinator.state.value != WorkerAuthState.AUTHENTICATING) {
                            scheduleCoalescedAuthSync()
                        }
                    }
                    "work.available" -> {
                        executionCoordinator.onWorkAvailable()
                    }
                    "work.cancelled" -> {
                        executionCoordinator.onWorkCancelled(stateEvent.attemptId)
                    }
                    else -> Unit
                }
            }
        },
        onConnected = {
            if (!cleared) {
                viewModelScope.launch(Dispatchers.IO) {
                    authCoordinator.confirmSessionFromWebSocket()
                }
            }
        },
    )

    private val executionCoordinator = com.pocketcompute.androidworker.execution.WorkerExecutionCoordinator(
        client = com.pocketcompute.androidworker.execution.WorkerWorkloadClient(
            endpoint.baseUrl,
            authTransport.asAuthorizedTransport(),
        ),
        nodeIdProvider = { authCoordinator.nodeId.value },
        accessTokenProvider = { credentialStore.load().accessToken },
        canExecute = {
            !cleared &&
                isForeground &&
                monitoringEnabled.value &&
                state.value == ConnectivityState.CONNECTED &&
                authCoordinator.state.value == WorkerAuthState.AUTHENTICATED &&
                !authCoordinator.coordinatorTrustRequired.value &&
                !authCoordinator.coordinatorIdentityMismatch.value
        },
        verifyCoordinator = {
            val expectedGen = synchronized(authJobLock) { authLifecycleGeneration }
            authCoordinator.verifyCoordinatorIdentity(
                shouldApply = { isAuthGenerationCurrent(expectedGen) },
            )
        },
        backoffController = backoffController,
        clockMillis = bootClockMillis,
    )

    val coordinatorEndpoint: StateFlow<String> = MutableStateFlow(endpoint.baseUrl).asStateFlow()
    val executionEnabled: StateFlow<Boolean> = executionCoordinator.executionEnabled
    val executionState: StateFlow<com.pocketcompute.androidworker.execution.WorkerExecutionState> = executionCoordinator.state
    val executionProgressPercent: StateFlow<Int> = executionCoordinator.progressPercent
    val executionCompletedUnits: StateFlow<Int> = executionCoordinator.completedUnits
    val executionFailedUnits: StateFlow<Int> = executionCoordinator.failedUnits
    val executionLastResultSha256: StateFlow<String?> = executionCoordinator.lastResultSha256
    val executionMessage: StateFlow<String?> = executionCoordinator.message
    val executionHandlerLabel: String = executionCoordinator.supportedHandlerLabel
    val authState: StateFlow<WorkerAuthState> = authCoordinator.state
    val authMessage: StateFlow<String?> = authCoordinator.message
    val workerNodeId: StateFlow<String> = authCoordinator.nodeId
    val sessionExpiresAt: StateFlow<String?> = authCoordinator.sessionExpiresAt
    val verificationCode: StateFlow<String?> = authCoordinator.verificationCode
    val coordinatorTrustRequired: StateFlow<Boolean> = authCoordinator.coordinatorTrustRequired
    val pendingCoordinatorFingerprint: StateFlow<String?> = authCoordinator.pendingCoordinatorFingerprint
    val capabilityProfile: StateFlow<AndroidCapabilityProfile?> = _capabilityProfile.asStateFlow()
    val wsState: StateFlow<WorkerWebSocketState> = wsManager.state
    val wsMessage: StateFlow<String?> = wsManager.message
    val wsLastHeartbeatAckAt: StateFlow<String?> = wsManager.lastHeartbeatAckAt

    private val client = CoordinatorConnectivityClient(
        endpoint = endpoint,
        identity = identity,
        onStateChanged = { next ->
            if (!cleared) {
                val previous = state.value
                state.value = next
                if (next == ConnectivityState.CONNECTED) {
                    error.value = null
                    if (previous != ConnectivityState.CONNECTED && monitoringEnabled.value) {
                        cancelPendingDisconnectAndBumpGeneration()
                        scheduleCoalescedAuthSync()
                    }
                    evaluateAuthSyncWatcher()
                    evaluateRenewalTimer()
                } else if (previous == ConnectivityState.CONNECTED &&
                    (next == ConnectivityState.DISCONNECTED || next == ConnectivityState.FAILED)
                ) {
                    stopPairingWatcher()
                    stopAuthSyncWatcher()
                    stopRenewalTimer()
                    executionCoordinator.stop()
                    wsManager.stop(resetState = true)
                    notifyAuthDisconnected()
                }
                evaluatePairingWatcher()
            }
        },
    )
    private val monitor = CoordinatorConnectivityMonitor(
        client,
        onError = { if (!cleared) error.value = it },
    )
    private val controller = CoordinatorConnectivityController(
        monitor = monitor,
        state = state,
        error = error,
        monitoringEnabled = monitoringEnabled,
        scope = viewModelScope,
        onDispose = {
            cleared = true
            isForeground = false
            stopRenewalTimer()
            executionCoordinator.stop()
            wsManager.stop(resetState = true)
            cancelAuthWork()
            authTransport.close()
            client.close()
        },
    )

    init {
        viewModelScope.launch(Dispatchers.IO) {
            _capabilityProfile.value = runCatching { AndroidHardwareProfiler(application).profile() }.getOrNull()
        }
        viewModelScope.launch(Dispatchers.IO) {
            authCoordinator.initialize()
        }
        viewModelScope.launch {
            authCoordinator.state.collect { currentAuth ->
                if (currentAuth == WorkerAuthState.AUTHENTICATED) {
                    stopAuthSyncWatcher()
                    evaluateWebSocketLifecycle()
                    evaluateRenewalTimer()
                } else {
                    stopRenewalTimer()
                    val keepTerminalState = wsManager.state.value == WorkerWebSocketState.EXPIRED ||
                        wsManager.state.value == WorkerWebSocketState.REVOKED ||
                        wsManager.state.value == WorkerWebSocketState.AUTH_FAILED ||
                        wsManager.state.value == WorkerWebSocketState.AUTHENTICATION_REQUIRED
                    if (!keepTerminalState || currentAuth == WorkerAuthState.UNPAIRED) {
                        executionCoordinator.stop()
                        wsManager.stop(resetState = true)
                    } else {
                        executionCoordinator.stop()
                        wsManager.stop(resetState = false)
                    }
                    evaluateAuthSyncWatcher()
                }
                evaluatePairingWatcher()
            }
        }
        viewModelScope.launch {
            authCoordinator.sessionExpiresAt.collect {
                evaluateRenewalTimer()
            }
        }
    }

    fun onForeground() {
        isForeground = true
        controller.onForeground()
        if (state.value == ConnectivityState.CONNECTED && monitoringEnabled.value) {
            cancelPendingDisconnectAndBumpGeneration()
            scheduleCoalescedAuthSync()
        }
        evaluateWebSocketLifecycle()
        evaluateAuthSyncWatcher()
        evaluatePairingWatcher()
        evaluateRenewalTimer()
    }

    fun onBackground() {
        isForeground = false
        stopPairingWatcher()
        stopAuthSyncWatcher()
        delayedAuthSyncScheduler.cancel()
        stopRenewalTimer()
        executionCoordinator.stop()
        wsManager.stop(resetState = true)
        notifyAuthDisconnected()
        controller.onBackground()
    }

    fun connect() {
        authCoordinator.clearIdentityMismatchForRetry()
        controller.connect()
        evaluateAuthSyncWatcher()
        evaluatePairingWatcher()
        evaluateRenewalTimer()
    }

    fun disconnect() {
        stopPairingWatcher()
        stopAuthSyncWatcher()
        delayedAuthSyncScheduler.cancel()
        stopRenewalTimer()
        executionCoordinator.stop()
        wsManager.stop(resetState = true)
        notifyAuthDisconnected()
        controller.disconnect()
    }

    fun requestPairing() {
        launchAuthWork(requireConnected = true) { expectedGen ->
            authCoordinator.requestPairing(shouldApply = { isAuthGenerationCurrent(expectedGen) })
        }
    }

    fun checkPairingStatus() {
        scheduleCoalescedAuthSync()
    }

    fun trustAndPinCoordinator() {
        launchAuthWork(requireConnected = true) { expectedGen ->
            val outcome = authCoordinator.trustAndPinCoordinator(shouldApply = { isAuthGenerationCurrent(expectedGen) })
            if (!isAuthGenerationCurrent(expectedGen)) return@launchAuthWork
            handleAuthOutcome(outcome)
        }
    }

    fun renewSession() {
        if (authCoordinator.state.value == WorkerAuthState.AUTHENTICATING) return
        launchAuthWork(requireConnected = true) { expectedGen ->
            val outcome = authCoordinator.renewSessionNowOutcome(shouldApply = { isAuthGenerationCurrent(expectedGen) })
            if (!isAuthGenerationCurrent(expectedGen)) return@launchAuthWork
            if (outcome.state == WorkerAuthState.AUTHENTICATED && outcome.tokenRotated) {
                wsManager.stop(resetState = true)
                evaluateWebSocketLifecycle()
                evaluateRenewalTimer()
            } else if (outcome.transientRenewalFailure) {
                evaluateAuthSyncWatcher()
            }
        }
    }

    fun setExecutionEnabled(enabled: Boolean) {
        executionCoordinator.setExecutionEnabled(enabled, viewModelScope)
    }

    fun cancelCurrentWork() {
        executionCoordinator.cancelCurrentWork()
    }

    fun clearLocalPairing() {
        stopAuthSyncWatcher()
        delayedAuthSyncScheduler.cancel()
        stopPairingWatcher()
        stopRenewalTimer()
        executionCoordinator.stop()
        wsManager.stop(resetState = true)
        cancelPendingDisconnectAndBumpGeneration()
        launchAuthWork(requireConnected = false) { authCoordinator.clearLocalPairing() }
    }

    private suspend fun syncAuthAndRefreshWs(expectedGen: Long) {
        val outcome = authCoordinator.syncWithCoordinatorOutcome(
            shouldApply = { isAuthGenerationCurrent(expectedGen) },
        )
        if (!isAuthGenerationCurrent(expectedGen)) return
        handleAuthOutcome(outcome)
    }

    private fun handleAuthOutcome(outcome: com.pocketcompute.androidworker.auth.AuthSyncOutcome) {
        when (outcome.state) {
            WorkerAuthState.AUTHENTICATED -> {
                stopAuthSyncWatcher()
                if (outcome.tokenRotated) {
                    wsManager.stop(resetState = true)
                }
                evaluateWebSocketLifecycle()
                evaluateRenewalTimer()
            }
            WorkerAuthState.PAIRED -> {
                if (!authCoordinator.coordinatorTrustRequired.value &&
                    !authCoordinator.coordinatorIdentityMismatch.value
                ) {
                    evaluateAuthSyncWatcher()
                } else {
                    stopAuthSyncWatcher()
                }
            }
            else -> {
                stopAuthSyncWatcher()
                stopRenewalTimer()
            }
        }
    }

    private fun isAuthGenerationCurrent(expectedGen: Long): Boolean =
        synchronized(authJobLock) { !cleared && authLifecycleGeneration == expectedGen }

    private fun cancelPendingDisconnectAndBumpGeneration() {
        val toCancel: Job?
        synchronized(authJobLock) {
            authDisconnectNotified = false
            authLifecycleGeneration += 1
            authSyncInFlight = false
            authSyncRerunRequested = false
            toCancel = disconnectAuthJob
            disconnectAuthJob = null
        }
        toCancel?.cancel()
    }

    private fun scheduleCoalescedAuthSync(bypassBackoff: Boolean = false) {
        if (bypassBackoff) {
            delayedAuthSyncScheduler.cancel()
        } else {
            val gateWaitMs = backoffController.maxRemainingDelayMillis(AuthBackoffOps.AUTH_SYNC_OPS)
            if (gateWaitMs > 0L) {
                if (authCoordinator.state.value == WorkerAuthState.PAIRED) {
                    evaluateAuthSyncWatcher()
                } else if (!cleared && isForeground && monitoringEnabled.value &&
                    state.value == ConnectivityState.CONNECTED
                ) {
                    delayedAuthSyncScheduler.schedule(viewModelScope, gateWaitMs) {
                        if (!cleared && isForeground && monitoringEnabled.value &&
                            state.value == ConnectivityState.CONNECTED
                        ) {
                            scheduleCoalescedAuthSync()
                        }
                    }
                }
                return
            }
            delayedAuthSyncScheduler.cancel()
        }
        synchronized(authJobLock) {
            if (cleared || state.value != ConnectivityState.CONNECTED || !monitoringEnabled.value) return
            if (authSyncInFlight) {
                authSyncRerunRequested = true
                return
            }
            authSyncInFlight = true
            authSyncRerunRequested = false
            val expectedGen = authLifecycleGeneration
            val job = viewModelScope.launch(Dispatchers.IO) {
                try {
                    while (!cleared) {
                        if (!isAuthGenerationCurrent(expectedGen)) return@launch
                        syncAuthAndRefreshWs(expectedGen)
                        val rerun = synchronized(authJobLock) {
                            if (authSyncRerunRequested && !cleared && authLifecycleGeneration == expectedGen &&
                                state.value == ConnectivityState.CONNECTED && monitoringEnabled.value
                            ) {
                                authSyncRerunRequested = false
                                true
                            } else {
                                authSyncInFlight = false
                                authSyncRerunRequested = false
                                false
                            }
                        }
                        if (!rerun) break
                    }
                } catch (error: CancellationException) {
                    throw error
                } finally {
                    synchronized(authJobLock) {
                        if (authLifecycleGeneration == expectedGen) {
                            authSyncInFlight = false
                            authSyncRerunRequested = false
                        }
                    }
                }
            }
            if (!job.isCompleted) {
                activeAuthJobs += job
                job.invokeOnCompletion {
                    synchronized(authJobLock) { activeAuthJobs.remove(job) }
                }
            }
        }
    }

    private fun evaluateRenewalTimer() {
        val shouldSchedule = !cleared &&
            isForeground &&
            monitoringEnabled.value &&
            state.value == ConnectivityState.CONNECTED &&
            authCoordinator.state.value == WorkerAuthState.AUTHENTICATED &&
            !authCoordinator.coordinatorTrustRequired.value
        val expiresAt = authCoordinator.sessionExpiresAt.value
        if (!shouldSchedule || expiresAt.isNullOrBlank()) {
            stopRenewalTimer()
            return
        }
        val delayMillis = computePreExpiryRenewalDelayMillis(
            expiresAt = expiresAt,
            renewThreshold = renewLeadTime,
            now = Instant.now(),
        ) ?: run {
            stopRenewalTimer()
            return
        }
        synchronized(authJobLock) {
            renewalTimerJob?.cancel()
            val expectedGen = authLifecycleGeneration
            val job = viewModelScope.launch(Dispatchers.IO) {
                kotlinx.coroutines.delay(delayMillis)
                if (!isAuthGenerationCurrent(expectedGen)) return@launch
                if (!cleared &&
                    isForeground &&
                    monitoringEnabled.value &&
                    state.value == ConnectivityState.CONNECTED &&
                    authCoordinator.state.value == WorkerAuthState.AUTHENTICATED
                ) {
                    renewSession()
                }
            }
            renewalTimerJob = job
            job.invokeOnCompletion {
                synchronized(authJobLock) {
                    if (renewalTimerJob === job) renewalTimerJob = null
                }
            }
        }
    }

    private fun stopRenewalTimer() {
        val jobToCancel = synchronized(authJobLock) {
            val existing = renewalTimerJob
            renewalTimerJob = null
            existing
        }
        jobToCancel?.cancel()
    }

    private fun evaluateAuthSyncWatcher() {
        val shouldRetry = !cleared &&
            isForeground &&
            monitoringEnabled.value &&
            state.value == ConnectivityState.CONNECTED &&
            authCoordinator.state.value == WorkerAuthState.PAIRED &&
            !authCoordinator.coordinatorTrustRequired.value &&
            !authCoordinator.coordinatorIdentityMismatch.value
        if (!shouldRetry) {
            stopAuthSyncWatcher()
            return
        }
        synchronized(authJobLock) {
            if (authSyncRetryJob?.isActive == true) return
            val expectedGen = authLifecycleGeneration
            val job = viewModelScope.launch(Dispatchers.IO) {
                while (!cleared &&
                    isForeground &&
                    monitoringEnabled.value &&
                    state.value == ConnectivityState.CONNECTED &&
                    authCoordinator.state.value == WorkerAuthState.PAIRED &&
                    !authCoordinator.coordinatorTrustRequired.value &&
                    !authCoordinator.coordinatorIdentityMismatch.value
                ) {
                    if (!isAuthGenerationCurrent(expectedGen)) return@launch
                    val waitMs = backoffController
                        .maxRemainingDelayMillis(AuthBackoffOps.AUTH_SYNC_OPS)
                        .coerceAtLeast(2_000L)
                    kotlinx.coroutines.delay(waitMs)
                    val canRun = !cleared &&
                        isForeground &&
                        monitoringEnabled.value &&
                        state.value == ConnectivityState.CONNECTED &&
                        authCoordinator.state.value == WorkerAuthState.PAIRED &&
                        !authCoordinator.coordinatorTrustRequired.value &&
                        !authCoordinator.coordinatorIdentityMismatch.value &&
                        isAuthGenerationCurrent(expectedGen)
                    if (!canRun) return@launch
                    syncAuthAndRefreshWs(expectedGen)
                }
            }
            authSyncRetryJob = job
            job.invokeOnCompletion {
                synchronized(authJobLock) {
                    if (authSyncRetryJob === job) authSyncRetryJob = null
                }
            }
        }
    }

    private fun stopAuthSyncWatcher() {
        val jobToCancel = synchronized(authJobLock) {
            val existing = authSyncRetryJob
            authSyncRetryJob = null
            existing
        }
        jobToCancel?.cancel()
    }

    private fun evaluateWebSocketLifecycle() {
        if (!cleared &&
            isForeground &&
            monitoringEnabled.value &&
            state.value == ConnectivityState.CONNECTED &&
            authCoordinator.state.value == WorkerAuthState.AUTHENTICATED &&
            !authCoordinator.coordinatorTrustRequired.value &&
            !authCoordinator.coordinatorIdentityMismatch.value
        ) {
            wsManager.start(viewModelScope)
            executionCoordinator.start(viewModelScope)
        }
    }

    private fun evaluatePairingWatcher() {
        val shouldWatch = !cleared &&
            isForeground &&
            monitoringEnabled.value &&
            state.value == ConnectivityState.CONNECTED &&
            authCoordinator.state.value == WorkerAuthState.PAIRING_PENDING
        if (!shouldWatch) {
            stopPairingWatcher()
            return
        }
        synchronized(authJobLock) {
            if (pairingWatcherJob?.isActive == true) return
            val job = viewModelScope.launch(Dispatchers.IO) {
                while (!cleared &&
                    isForeground &&
                    monitoringEnabled.value &&
                    state.value == ConnectivityState.CONNECTED &&
                    authCoordinator.state.value == WorkerAuthState.PAIRING_PENDING
                ) {
                    kotlinx.coroutines.delay(2_000L)
                    if (!cleared &&
                        isForeground &&
                        monitoringEnabled.value &&
                        state.value == ConnectivityState.CONNECTED &&
                        authCoordinator.state.value == WorkerAuthState.PAIRING_PENDING
                    ) {
                        scheduleCoalescedAuthSync()
                    }
                }
            }
            pairingWatcherJob = job
            job.invokeOnCompletion {
                synchronized(authJobLock) {
                    if (pairingWatcherJob === job) pairingWatcherJob = null
                }
            }
        }
    }

    private fun stopPairingWatcher() {
        val jobToCancel = synchronized(authJobLock) {
            val existing = pairingWatcherJob
            pairingWatcherJob = null
            existing
        }
        jobToCancel?.cancel()
    }

    private fun launchAuthWork(requireConnected: Boolean, action: suspend (Long) -> Unit) {
        synchronized(authJobLock) {
            if (cleared) return
            if (requireConnected && (state.value != ConnectivityState.CONNECTED || !monitoringEnabled.value)) return
            val expectedGen = authLifecycleGeneration
            val job = viewModelScope.launch(Dispatchers.IO) {
                try {
                    action(expectedGen)
                } catch (error: CancellationException) {
                    throw error
                }
            }
            if (!job.isCompleted) {
                activeAuthJobs += job
                job.invokeOnCompletion {
                    synchronized(authJobLock) { activeAuthJobs.remove(job) }
                }
            }
        }
    }

    private fun notifyAuthDisconnected() {
        val jobsToCancel: List<Job>
        synchronized(authJobLock) {
            if (cleared || authDisconnectNotified) return
            authDisconnectNotified = true
            authLifecycleGeneration += 1
            authSyncInFlight = false
            authSyncRerunRequested = false
            val disconnectGen = authLifecycleGeneration
            jobsToCancel = activeAuthJobs.toList()
            activeAuthJobs.clear()
            disconnectAuthJob = null
            val disconnectJob = viewModelScope.launch(Dispatchers.IO) {
                authCoordinator.onTransportDisconnected(
                    shouldApply = {
                        synchronized(authJobLock) { !cleared && authLifecycleGeneration == disconnectGen }
                    },
                )
            }
            if (!disconnectJob.isCompleted) {
                disconnectAuthJob = disconnectJob
                activeAuthJobs += disconnectJob
                disconnectJob.invokeOnCompletion {
                    synchronized(authJobLock) {
                        activeAuthJobs.remove(disconnectJob)
                        if (disconnectAuthJob === disconnectJob) disconnectAuthJob = null
                    }
                }
            }
        }
        jobsToCancel.forEach { it.cancel() }
        authTransport.cancel()
    }

    private fun cancelAuthWork() {
        val jobsToCancel: List<Job>
        synchronized(authJobLock) {
            authLifecycleGeneration += 1
            authSyncInFlight = false
            authSyncRerunRequested = false
            disconnectAuthJob = null
            jobsToCancel = activeAuthJobs.toList()
            activeAuthJobs.clear()
        }
        jobsToCancel.forEach { it.cancel() }
        authTransport.cancel()
    }

    private fun buildCapabilityProfileJson(context: Context): JSONObject? {
        return try {
            val profile = _capabilityProfile.value ?: AndroidHardwareProfiler(context).profile()
                .also { _capabilityProfile.value = it }
            val fields = ProtocolCapabilityMapper.toSharedProtocolFields(profile)
            JSONObject().apply {
                for ((key, value) in fields) {
                    when (value) {
                        null -> Unit
                        is List<*> -> put(key, JSONArray(value))
                        else -> put(key, value)
                    }
                }
            }
        } catch (_: Exception) {
            null
        }
    }

    override fun onCleared() {
        cleared = true
        isForeground = false
        stopPairingWatcher()
        stopAuthSyncWatcher()
        delayedAuthSyncScheduler.cancel()
        stopRenewalTimer()
        wsManager.stop(resetState = true)
        cancelAuthWork()
        controller.dispose()
        super.onCleared()
    }
}

object AndroidWorkerIdentity {
    fun from(context: Context, stableNodeId: String? = null): WorkerIdentity {
        val packageInfo = if (android.os.Build.VERSION.SDK_INT >= 33) {
            context.packageManager.getPackageInfo(context.packageName, android.content.pm.PackageManager.PackageInfoFlags.of(0))
        } else {
            @Suppress("DEPRECATION") context.packageManager.getPackageInfo(context.packageName, 0)
        }
        val deviceId = stableNodeId?.takeIf { it.isNotBlank() }
            ?: Settings.Secure.getString(context.contentResolver, Settings.Secure.ANDROID_ID)
            ?: "unavailable"
        return WorkerIdentity(context.packageName, packageInfo.versionName ?: "unknown", deviceId)
    }
}

internal interface EndpointKeyValueStore {
    fun getString(key: String, default: String): String
    fun getInt(key: String, default: Int): Int
    fun putEndpoint(host: String, port: Int, coordinatorId: String)
}

internal class AndroidSharedPrefsEndpointStore(context: Context) : EndpointKeyValueStore {
    private val preferences = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    override fun getString(key: String, default: String): String =
        preferences.getString(key, default) ?: default

    override fun getInt(key: String, default: Int): Int =
        preferences.getInt(key, default)

    override fun putEndpoint(host: String, port: Int, coordinatorId: String) {
        preferences.edit()
            .putString(HOST, host)
            .putInt(PORT, port)
            .putString(COORDINATOR_ID, coordinatorId)
            .apply()
    }

    companion object {
        internal const val PREFS = "pocketcompute_connectivity"
        internal const val HOST = "coordinator_host"
        internal const val PORT = "coordinator_port"
        internal const val COORDINATOR_ID = "expected_coordinator_id"
    }
}

object CoordinatorEndpointPreferences {
    fun load(context: Context): CoordinatorEndpoint =
        load(AndroidSharedPrefsEndpointStore(context))

    fun save(context: Context, endpoint: CoordinatorEndpoint) {
        save(AndroidSharedPrefsEndpointStore(context), endpoint)
    }

    internal fun load(store: EndpointKeyValueStore): CoordinatorEndpoint {
        return try {
            val host = store.getString(AndroidSharedPrefsEndpointStore.HOST, DEFAULT_COORDINATOR_HOST)
            val port = store.getInt(AndroidSharedPrefsEndpointStore.PORT, DEFAULT_COORDINATOR_PORT)
            val coordinatorId = store.getString(
                AndroidSharedPrefsEndpointStore.COORDINATOR_ID,
                DEFAULT_COORDINATOR_ID,
            )
            if ((host == "127.0.0.1" || host == "localhost") && port == STALE_E2E_COORDINATOR_PORT) {
                val migrated = CoordinatorEndpoint(host, DEFAULT_COORDINATOR_PORT, coordinatorId)
                save(store, migrated)
                migrated
            } else {
                CoordinatorEndpoint(host, port, coordinatorId)
            }
        } catch (_: Exception) {
            CoordinatorEndpoint()
        }
    }

    internal fun save(store: EndpointKeyValueStore, endpoint: CoordinatorEndpoint) {
        store.putEndpoint(endpoint.host, endpoint.port, endpoint.expectedCoordinatorId)
    }
}
