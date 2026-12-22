package com.pocketcompute.androidworker.connectivity

import android.app.Application
import android.content.Context
import android.provider.Settings
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch

const val MAX_RESPONSE_BODY_BYTES = 64 * 1024

data class CoordinatorEndpoint(
    val host: String = "127.0.0.1",
    val port: Int = 8000,
    val expectedCoordinatorId: String = "windows-coordinator",
) {
    init {
        require(host == "127.0.0.1" || host == "localhost") { "USB connectivity only permits loopback" }
        require(port in 1..65535) { "Coordinator port must be between 1 and 65535" }
        require(expectedCoordinatorId.matches(Regex("[A-Za-z0-9_.:-]+"))) { "Invalid coordinator identity" }
    }

    fun url(path: String): String = "http://$host:$port$path"
}

data class WorkerIdentity(val appId: String, val appVersion: String, val deviceId: String)

enum class ConnectivityState { DISCONNECTED, CONNECTING, RETRYING, CONNECTED, FAILED }

data class ConnectivityResult(val state: ConnectivityState, val attempts: Int, val error: String? = null)

data class HttpResponse(val statusCode: Int, val body: String)

class HttpStatusException(val statusCode: Int) : IOException("coordinator returned HTTP $statusCode")

class InvalidResponseException(message: String) : IOException(message)

fun interface HttpTransport {
    suspend fun request(method: String, url: String, body: String?, connectTimeoutMillis: Int, readTimeoutMillis: Int): HttpResponse
}

interface CancellableHttpTransport : HttpTransport {
    fun cancel()
}

class UrlConnectionTransport : CancellableHttpTransport {
    private val activeLock = Any()
    @Volatile private var activeConnection: HttpURLConnection? = null

    override suspend fun request(method: String, url: String, body: String?, connectTimeoutMillis: Int, readTimeoutMillis: Int): HttpResponse {
        val connection = URL(url).openConnection() as HttpURLConnection
        synchronized(activeLock) { activeConnection = connection }
        return try {
            connection.requestMethod = method
            connection.instanceFollowRedirects = false
            connection.connectTimeout = connectTimeoutMillis
            connection.readTimeout = readTimeoutMillis
            connection.setRequestProperty("Accept", "application/json")
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json")
                connection.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
            val status = connection.responseCode
            val stream = if (status in 200..399) connection.inputStream else connection.errorStream
            val responseBody = stream?.use { readLimited(it) }.orEmpty()
            HttpResponse(status, responseBody)
        } finally {
            synchronized(activeLock) {
                if (activeConnection === connection) activeConnection = null
            }
            connection.disconnect()
        }
    }

    override fun cancel() {
        synchronized(activeLock) { activeConnection?.disconnect() }
    }

    private fun readLimited(stream: java.io.InputStream): String {
        val output = java.io.ByteArrayOutputStream()
        val buffer = ByteArray(4096)
        var total = 0
        while (true) {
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
    private val maxRetries: Int = 2,
    private val connectTimeoutMillis: Int = 3_000,
    private val readTimeoutMillis: Int = 3_000,
    private val onStateChanged: (ConnectivityState) -> Unit = {},
) {
    @Volatile var state: ConnectivityState = ConnectivityState.DISCONNECTED
        private set
    private val connecting = AtomicBoolean(false)
    @Volatile private var disconnected = true

    init {
        require(maxRetries in 0..5) { "maxRetries must be between 0 and 5" }
        require(connectTimeoutMillis > 0 && readTimeoutMillis > 0) { "timeouts must be positive" }
    }

    suspend fun connect(): ConnectivityResult {
        if (!connecting.compareAndSet(false, true)) return ConnectivityResult(state, 0, "connection attempt already in progress")
        disconnected = false
        var lastError = "coordinator unavailable"
        try {
            for (attempt in 1..(maxRetries + 1)) {
                ensureConnected()
                setState(if (attempt == 1) ConnectivityState.CONNECTING else ConnectivityState.RETRYING)
                try {
                    ensureConnected()
                    validateHealth(request("GET", endpoint.url("/health")))
                    ensureConnected()
                    validateHandshake(request("GET", endpoint.url("/api/v1/handshake")))
                    ensureConnected()
                    validateAnnouncement(request("POST", endpoint.url("/api/v1/connectivity/announce"), JsonCodec.announcement(identity)))
                    ensureConnected()
                    setState(ConnectivityState.CONNECTED)
                    return ConnectivityResult(state, attempt)
                } catch (error: HttpStatusException) {
                    lastError = error.message ?: "coordinator returned an HTTP error"
                    if (!isRetryableStatus(error.statusCode)) return failure(attempt, lastError)
                } catch (error: InvalidResponseException) {
                    return failure(attempt, error.message ?: "invalid coordinator response")
                } catch (error: IOException) {
                    lastError = error.message ?: "coordinator connection failed"
                }
                if (attempt <= maxRetries) delay((attempt * 250L).coerceAtMost(1_000L))
            }
            return failure(maxRetries + 1, lastError)
        } catch (_: CancellationException) {
            if (!disconnected) setState(ConnectivityState.FAILED)
            throw CancellationException("connection attempt cancelled")
        } finally {
            connecting.set(false)
        }
    }

    fun disconnect() {
        disconnected = true
        setState(ConnectivityState.DISCONNECTED)
        (transport as? CancellableHttpTransport)?.cancel()
    }

    private suspend fun request(method: String, url: String, body: String? = null): HttpResponse {
        ensureConnected()
        val response = transport.request(method, url, body, connectTimeoutMillis, readTimeoutMillis)
        ensureConnected()
        if (response.statusCode !in 200..299) throw HttpStatusException(response.statusCode)
        return response
    }

    private suspend fun ensureConnected() {
        currentCoroutineContext().ensureActive()
        if (disconnected) throw CancellationException("connection was disconnected")
    }

    private fun failure(attempts: Int, error: String): ConnectivityResult {
        if (!disconnected) setState(ConnectivityState.FAILED)
        return ConnectivityResult(state, attempts, error)
    }

    private fun setState(value: ConnectivityState) {
        state = value
        onStateChanged(value)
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

    private fun isRetryableStatus(status: Int): Boolean = status == 408 || status == 429 || status >= 500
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

class CoordinatorConnectivityViewModel(application: Application) : AndroidViewModel(application) {
    val state = MutableStateFlow(ConnectivityState.DISCONNECTED)
    val error = MutableStateFlow<String?>(null)
    @Volatile private var cleared = false
    private val client = CoordinatorConnectivityClient(
        endpoint = CoordinatorEndpointPreferences.load(application),
        identity = AndroidWorkerIdentity.from(application),
        onStateChanged = { if (!cleared) state.value = it },
    )

    init {
        viewModelScope.launch(Dispatchers.IO) {
            try {
                val result = client.connect()
                if (!cleared) error.value = result.error
            } catch (_: CancellationException) {
                // Expected during lifecycle teardown.
            }
        }
    }

    override fun onCleared() {
        cleared = true
        client.disconnect()
        super.onCleared()
    }
}

object AndroidWorkerIdentity {
    fun from(context: Context): WorkerIdentity {
        val packageInfo = if (android.os.Build.VERSION.SDK_INT >= 33) {
            context.packageManager.getPackageInfo(context.packageName, android.content.pm.PackageManager.PackageInfoFlags.of(0))
        } else {
            @Suppress("DEPRECATION") context.packageManager.getPackageInfo(context.packageName, 0)
        }
        val deviceId = Settings.Secure.getString(context.contentResolver, Settings.Secure.ANDROID_ID) ?: "unavailable"
        return WorkerIdentity(context.packageName, packageInfo.versionName ?: "unknown", deviceId)
    }
}

object CoordinatorEndpointPreferences {
    private const val PREFS = "pocketcompute_connectivity"
    private const val HOST = "coordinator_host"
    private const val PORT = "coordinator_port"
    private const val COORDINATOR_ID = "expected_coordinator_id"

    fun load(context: Context): CoordinatorEndpoint {
        val preferences = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        return runCatching {
            CoordinatorEndpoint(
                preferences.getString(HOST, "127.0.0.1") ?: "127.0.0.1",
                preferences.getInt(PORT, 8000),
                preferences.getString(COORDINATOR_ID, "windows-coordinator") ?: "windows-coordinator",
            )
        }.getOrDefault(CoordinatorEndpoint())
    }

    fun save(context: Context, endpoint: CoordinatorEndpoint) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            .putString(HOST, endpoint.host)
            .putInt(PORT, endpoint.port)
            .putString(COORDINATOR_ID, endpoint.expectedCoordinatorId)
            .apply()
    }
}
