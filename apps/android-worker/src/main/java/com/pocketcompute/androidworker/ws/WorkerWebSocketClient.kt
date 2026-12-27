package com.pocketcompute.androidworker.ws

import com.pocketcompute.androidworker.auth.sanitizeAuthMessage
import com.pocketcompute.androidworker.auth.validateHeaderSafeToken
import com.pocketcompute.androidworker.auth.validateNodeId
import java.io.ByteArrayOutputStream
import java.io.EOFException
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.Socket
import java.net.URI
import java.net.URISyntaxException
import java.security.MessageDigest
import java.security.SecureRandom
import java.time.Instant
import java.util.Base64
import java.util.UUID
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import org.json.JSONException
import org.json.JSONObject

const val MAX_WS_MESSAGE_BYTES = 64 * 1024
const val DEFAULT_WS_PROTOCOL_VERSION = "1.0.0"

private const val MAX_HANDSHAKE_HEADER_BYTES = 16 * 1024
private const val MAX_CONTROL_FRAME_BYTES = 125
private const val MAX_CLOSE_REASON_LENGTH = 128
private const val WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

private const val OPCODE_CONTINUATION = 0x0
private const val OPCODE_TEXT = 0x1
private const val OPCODE_BINARY = 0x2
private const val OPCODE_CLOSE = 0x8
private const val OPCODE_PING = 0x9
private const val OPCODE_PONG = 0xA

private val FORBIDDEN_QUERY_PARAMS = setOf("token", "access_token", "authorization", "auth", "bearer")

enum class WorkerWebSocketState {
    DISCONNECTED,
    CONNECTING,
    CONNECTED,
    RECONNECTING,
    AUTHENTICATION_REQUIRED,
    AUTH_FAILED,
    EXPIRED,
    REVOKED,
}

data class WsDisconnect(
    val closeCode: Int?,
    val reason: String,
)

data class WsReadyInfo(
    val nodeId: String,
    val connectionId: String,
    val heartbeatIntervalSeconds: Int? = null,
    val idleTimeoutSeconds: Int? = null,
    val coordinatorInstanceId: String? = null,
)

data class WsHeartbeatAck(
    val messageId: String,
    val ackMessageId: String?,
    val status: String?,
)

data class WsProtocolError(
    val code: String,
    val message: String,
)

data class WsStateEvent(
    val eventType: String,
    val instanceId: String?,
    val nodeId: String?,
    val sequence: Long,
    val eventId: String?,
    val attemptId: String? = null,
)

sealed class WsServerEvent {
    data class Ready(val info: WsReadyInfo) : WsServerEvent()
    data class HeartbeatAck(val ack: WsHeartbeatAck) : WsServerEvent()
    data class StateEvent(val event: WsStateEvent) : WsServerEvent()
    data class Error(val error: WsProtocolError) : WsServerEvent()
    data class Closed(val disconnect: WsDisconnect) : WsServerEvent()
}

interface WebSocketConnection {
    val ready: WsReadyInfo
    suspend fun sendHeartbeat(status: String = "available", messageId: String = UUID.randomUUID().toString())
    suspend fun readEvent(): WsServerEvent
    fun close(code: Int = 1000, reason: String = "client_close")
}

fun interface WebSocketConnector {
    suspend fun connect(url: String, accessToken: String, expectedNodeId: String): WebSocketConnection
}

class WsHandshakeException(
    val httpStatusCode: Int?,
    message: String,
) : IOException(message)

class WsProtocolException(
    val closeCode: Int?,
    message: String,
) : IOException(message)

class WsClosedBeforeReadyException(
    val disconnect: WsDisconnect,
) : IOException(disconnect.reason.ifBlank { "WebSocket closed before ready" })

data class ValidatedWsUrl(
    val host: String,
    val port: Int,
    val path: String,
)

internal fun validateLoopbackWebSocketUrl(rawUrl: String, expectedNodeId: String): ValidatedWsUrl {
    val validNodeId = validateNodeId(expectedNodeId)
    val uri = try {
        URI(rawUrl.trim())
    } catch (_: URISyntaxException) {
        throw IllegalArgumentException("Invalid WebSocket URL")
    }
    require(uri.scheme != null && uri.scheme.equals("ws", ignoreCase = true)) {
        "Only loopback ws:// URLs are permitted in Stage 3"
    }
    require(uri.userInfo == null) {
        "WebSocket URL must not contain user info"
    }
    val rawQuery = uri.rawQuery
    if (rawQuery != null) {
        val keys = rawQuery.split('&')
            .map { it.substringBefore('=').lowercase() }
            .filter { it.isNotEmpty() }
        if (keys.any { it in FORBIDDEN_QUERY_PARAMS }) {
            throw IllegalArgumentException("Tokens in WebSocket query parameters are forbidden")
        }
        throw IllegalArgumentException("WebSocket URL must not contain query parameters")
    }
    require(uri.rawFragment == null) {
        "WebSocket URL must not contain a fragment"
    }
    val host = uri.host
    require(host == "127.0.0.1" || host == "localhost") {
        "WebSocket URL must use loopback host 127.0.0.1 or localhost"
    }
    val port = if (uri.port != -1) uri.port else 80
    require(port in 1..65535) {
        "WebSocket port must be between 1 and 65535"
    }
    val expectedPath = "/api/v1/ws/worker/$validNodeId"
    require(uri.rawPath == expectedPath) {
        "WebSocket URL path must match expected worker endpoint"
    }
    return ValidatedWsUrl(host = host, port = port, path = expectedPath)
}

fun buildWorkerWebSocketUrl(httpBaseUrl: String, nodeId: String): String {
    val validNodeId = validateNodeId(nodeId)
    val uri = try {
        URI(httpBaseUrl.trim())
    } catch (_: URISyntaxException) {
        throw IllegalArgumentException("Invalid coordinator base URL")
    }
    require(uri.scheme != null && uri.scheme.equals("http", ignoreCase = true)) {
        "Only loopback http:// coordinator URLs are permitted"
    }
    require(uri.userInfo == null && uri.rawQuery == null && uri.rawFragment == null) {
        "Coordinator base URL must not contain user info, query, or fragment"
    }
    val host = uri.host
    require(host == "127.0.0.1" || host == "localhost") {
        "Coordinator base URL must use loopback host 127.0.0.1 or localhost"
    }
    val port = if (uri.port != -1) uri.port else 80
    require(port in 1..65535) {
        "Coordinator port must be between 1 and 65535"
    }
    return "ws://$host:$port/api/v1/ws/worker/$validNodeId"
}

internal fun computeWebSocketAccept(secWebSocketKey: String): String {
    val digest = MessageDigest.getInstance("SHA-1")
        .digest((secWebSocketKey + WS_MAGIC_GUID).toByteArray(Charsets.US_ASCII))
    return Base64.getEncoder().encodeToString(digest)
}

internal fun sanitizeWsMessage(message: String, secret: String?): String =
    sanitizeAuthMessage(message, listOf(secret)).take(MAX_CLOSE_REASON_LENGTH)

internal fun sanitizeEndpointForLog(rawUrl: String): String {
    return try {
        val uri = URI(rawUrl.trim())
        val scheme = uri.scheme ?: "ws"
        val host = uri.host ?: "invalid"
        val port = if (uri.port != -1) ":${uri.port}" else ""
        val path = uri.rawPath.orEmpty()
        "$scheme://$host$port$path"
    } catch (_: Exception) {
        "<invalid-endpoint>"
    }
}

internal fun defaultAndroidWsLog(message: String) {
    try {
        android.util.Log.i("PocketComputeWS", message)
    } catch (_: Throwable) {
        // Ignore in local JVM unit tests where android.util.Log is stubbed.
    }
}

private object WsSocketCloser {
    private val executor = ThreadPoolExecutor(
        1,
        1,
        2L,
        TimeUnit.SECONDS,
        LinkedBlockingQueue(64),
        { runnable -> Thread(runnable, "pocketcompute-ws-close").apply { isDaemon = true } },
        ThreadPoolExecutor.DiscardOldestPolicy(),
    ).apply { allowCoreThreadTimeOut(true) }

    fun closeAsync(socket: Socket, sendCloseFrame: (() -> Unit)? = null) {
        try {
            executor.execute {
                if (sendCloseFrame != null) {
                    try {
                        sendCloseFrame()
                    } catch (_: Exception) {
                        // Best-effort RFC 6455 close frame before closing TCP socket.
                    }
                }
                safelyClose(socket)
            }
        } catch (_: Exception) {
            safelyClose(socket)
        }
    }

    fun safelyClose(socket: Socket) {
        try {
            socket.close()
        } catch (_: Exception) {
            // Best-effort close on disconnect/cancellation.
        }
    }
}

class WorkerWebSocketClient(
    private val connectTimeoutMillis: Int = 3_000,
    private val readTimeoutMillis: Int = 35_000,
    private val clock: () -> Instant = { Instant.now() },
    private val random: SecureRandom = SecureRandom(),
    private val socketFactory: () -> Socket = { Socket() },
) : WebSocketConnector {
    init {
        require(connectTimeoutMillis > 0 && readTimeoutMillis > 0) {
            "timeouts must be positive"
        }
    }

    override suspend fun connect(
        url: String,
        accessToken: String,
        expectedNodeId: String,
    ): WebSocketConnection {
        currentCoroutineContext().ensureActive()
        val safeToken = validateHeaderSafeToken(accessToken)
        val validated = validateLoopbackWebSocketUrl(url, expectedNodeId)

        val socket = socketFactory()
        try {
            socket.tcpNoDelay = true
            socket.soTimeout = readTimeoutMillis
            socket.connect(InetSocketAddress(validated.host, validated.port), connectTimeoutMillis)
            currentCoroutineContext().ensureActive()

            val keyBytes = ByteArray(16).also { random.nextBytes(it) }
            val secKey = Base64.getEncoder().encodeToString(keyBytes)
            val expectedAccept = computeWebSocketAccept(secKey)

            val out = socket.getOutputStream()
            val input = socket.getInputStream()
            val upgradeRequest = buildString {
                append("GET ").append(validated.path).append(" HTTP/1.1\r\n")
                append("Host: ").append(validated.host).append(':').append(validated.port).append("\r\n")
                append("Upgrade: websocket\r\n")
                append("Connection: Upgrade\r\n")
                append("Sec-WebSocket-Key: ").append(secKey).append("\r\n")
                append("Sec-WebSocket-Version: 13\r\n")
                append("Authorization: Bearer ").append(safeToken).append("\r\n")
                append("\r\n")
            }
            out.write(upgradeRequest.toByteArray(Charsets.US_ASCII))
            out.flush()

            verifyUpgradeResponse(input, expectedAccept)

            val tempConnection = SocketWebSocketConnection(
                socket = socket,
                input = input,
                output = out,
                accessToken = accessToken,
                initialReady = WsReadyInfo(nodeId = expectedNodeId, connectionId = ""),
                clock = clock,
                random = random,
            )

            // Wait for connection.ready (or immediate Close with auth error reason).
            val ready = when (val firstEvent = tempConnection.readEvent()) {
                is WsServerEvent.Ready -> {
                    if (firstEvent.info.nodeId != expectedNodeId) {
                        tempConnection.close(1002, "node_id_mismatch")
                        throw WsProtocolException(1002, "connection.ready node_id mismatch")
                    }
                    firstEvent.info
                }
                is WsServerEvent.Closed -> {
                    tempConnection.close(firstEvent.disconnect.closeCode ?: 1000, "")
                    throw WsClosedBeforeReadyException(firstEvent.disconnect)
                }
                is WsServerEvent.Error -> {
                    tempConnection.close(1002, "unexpected_error_before_ready")
                    throw WsProtocolException(1002, sanitizeWsMessage(firstEvent.error.message, accessToken))
                }
                is WsServerEvent.HeartbeatAck -> {
                    tempConnection.close(1002, "unexpected_ack_before_ready")
                    throw WsProtocolException(1002, "Unexpected heartbeat.ack before connection.ready")
                }
                is WsServerEvent.StateEvent -> {
                    tempConnection.close(1002, "unexpected_event_before_ready")
                    throw WsProtocolException(1002, "Unexpected state.event before connection.ready")
                }
            }

            // Adjust socket read timeout based on server heartbeat interval if provided.
            val intervalMillis = ((ready.heartbeatIntervalSeconds?.toLong() ?: 20L) * 1000L).coerceIn(5_000L, 60_000L)
            socket.soTimeout = maxOf(readTimeoutMillis.toLong(), intervalMillis + 20_000L).coerceAtMost(120_000L).toInt()
            tempConnection.updateReady(ready)
            return tempConnection
        } catch (error: CancellationException) {
            WsSocketCloser.safelyClose(socket)
            throw error
        } catch (error: Exception) {
            WsSocketCloser.safelyClose(socket)
            throw error
        }
    }

    private fun verifyUpgradeResponse(input: InputStream, expectedAccept: String) {
        val headerBytes = ByteArrayOutputStream()
        var matched = 0
        while (true) {
            val b = input.read()
            if (b < 0) {
                throw WsHandshakeException(null, "Unexpected EOF during WebSocket handshake")
            }
            headerBytes.write(b)
            if (headerBytes.size() > MAX_HANDSHAKE_HEADER_BYTES) {
                throw WsHandshakeException(null, "WebSocket handshake headers exceed limit")
            }
            matched = when {
                (matched == 0 || matched == 2) && b == '\r'.code -> matched + 1
                (matched == 1 || matched == 3) && b == '\n'.code -> matched + 1
                b == '\r'.code -> 1
                else -> 0
            }
            if (matched == 4) break
        }

        val headerText = headerBytes.toString(Charsets.ISO_8859_1.name())
        val lines = headerText.split("\r\n").filter { it.isNotEmpty() }
        if (lines.isEmpty()) {
            throw WsHandshakeException(null, "Empty WebSocket handshake response")
        }
        val statusParts = lines.first().split(' ', limit = 3)
        val statusCode = statusParts.getOrNull(1)?.toIntOrNull()
        if (statusCode != 101) {
            throw WsHandshakeException(statusCode, "WebSocket upgrade rejected with HTTP ${statusCode ?: 0}")
        }

        val headers = HashMap<String, String>()
        for (line in lines.drop(1)) {
            val colon = line.indexOf(':')
            if (colon > 0) {
                val name = line.substring(0, colon).trim().lowercase()
                val value = line.substring(colon + 1).trim()
                val existing = headers[name]
                headers[name] = if (existing == null) value else "$existing, $value"
            }
        }

        val upgrade = headers["upgrade"]?.lowercase()
        if (upgrade != "websocket") {
            throw WsHandshakeException(101, "Missing or invalid Upgrade header")
        }
        val connectionTokens = headers["connection"]
            ?.lowercase()
            ?.split(',')
            ?.map { it.trim() }
            .orEmpty()
        if ("upgrade" !in connectionTokens) {
            throw WsHandshakeException(101, "Missing Upgrade token in Connection header")
        }
        val accept = headers["sec-websocket-accept"]
            ?: throw WsHandshakeException(101, "Missing Sec-WebSocket-Accept header")
        if (!MessageDigest.isEqual(
                accept.toByteArray(Charsets.US_ASCII),
                expectedAccept.toByteArray(Charsets.US_ASCII),
            )
        ) {
            throw WsHandshakeException(101, "Invalid Sec-WebSocket-Accept header")
        }
    }
}

private class SocketWebSocketConnection(
    private val socket: Socket,
    private val input: InputStream,
    private val output: OutputStream,
    private val accessToken: String,
    initialReady: WsReadyInfo,
    private val clock: () -> Instant,
    private val random: SecureRandom,
) : WebSocketConnection {
    private val readLock = Any()
    private val writeLock = Any()
    private val closed = AtomicBoolean(false)
    @Volatile private var readyInfo: WsReadyInfo = initialReady

    override val ready: WsReadyInfo
        get() = readyInfo

    internal fun updateReady(value: WsReadyInfo) {
        readyInfo = value
    }

    override suspend fun sendHeartbeat(status: String, messageId: String) {
        currentCoroutineContext().ensureActive()
        if (closed.get()) throw IOException("WebSocket is closed")
        val nowIso = clock().toString()
        val payload = JSONObject().apply {
            put("message_id", messageId)
            put("protocol_version", DEFAULT_WS_PROTOCOL_VERSION)
            put("timestamp_utc", nowIso)
            put("type", "heartbeat")
            put(
                "payload",
                JSONObject().apply {
                    put("status", status)
                    put("sent_at", nowIso)
                },
            )
        }
        val bytes = payload.toString().toByteArray(Charsets.UTF_8)
        if (bytes.size > MAX_WS_MESSAGE_BYTES) {
            throw WsProtocolException(1009, "Outgoing heartbeat exceeds 64 KiB")
        }
        sendFrame(OPCODE_TEXT, bytes)
    }

    override suspend fun readEvent(): WsServerEvent {
        currentCoroutineContext().ensureActive()
        val textBuffer = ByteArrayOutputStream()
        var assemblingText = false

        while (true) {
            currentCoroutineContext().ensureActive()
            val frame = readFrame()
            when (frame.opcode) {
                OPCODE_PING -> {
                    if (!frame.fin || frame.payload.size > MAX_CONTROL_FRAME_BYTES) {
                        throw WsProtocolException(1002, "Invalid ping control frame")
                    }
                    sendFrame(OPCODE_PONG, frame.payload)
                }
                OPCODE_PONG -> {
                    if (!frame.fin || frame.payload.size > MAX_CONTROL_FRAME_BYTES) {
                        throw WsProtocolException(1002, "Invalid pong control frame")
                    }
                }
                OPCODE_CLOSE -> {
                    if (!frame.fin || frame.payload.size > MAX_CONTROL_FRAME_BYTES) {
                        throw WsProtocolException(1002, "Invalid close control frame")
                    }
                    val disconnect = parseClosePayload(frame.payload, accessToken)
                    if (closed.compareAndSet(false, true)) {
                        try {
                            sendCloseEcho(disconnect.closeCode ?: 1000)
                        } catch (_: Exception) {
                            // Server may have already closed the TCP stream.
                        }
                        WsSocketCloser.closeAsync(socket)
                    }
                    return WsServerEvent.Closed(disconnect)
                }
                OPCODE_TEXT -> {
                    if (assemblingText) {
                        throw WsProtocolException(1002, "Unexpected text frame during fragmentation")
                    }
                    if (frame.payload.size > MAX_WS_MESSAGE_BYTES) {
                        throw WsProtocolException(1009, "Incoming message exceeds 64 KiB")
                    }
                    if (frame.fin) {
                        return parseServerJsonEvent(frame.payload.toString(Charsets.UTF_8))
                    } else {
                        assemblingText = true
                        textBuffer.reset()
                        textBuffer.write(frame.payload)
                    }
                }
                OPCODE_CONTINUATION -> {
                    if (!assemblingText) {
                        throw WsProtocolException(1002, "Unexpected continuation frame")
                    }
                    if (textBuffer.size() + frame.payload.size > MAX_WS_MESSAGE_BYTES) {
                        throw WsProtocolException(1009, "Fragmented message exceeds 64 KiB")
                    }
                    textBuffer.write(frame.payload)
                    if (frame.fin) {
                        assemblingText = false
                        val text = textBuffer.toString(Charsets.UTF_8.name())
                        textBuffer.reset()
                        return parseServerJsonEvent(text)
                    }
                }
                OPCODE_BINARY -> {
                    throw WsProtocolException(1003, "Binary frames are not supported")
                }
                else -> {
                    throw WsProtocolException(1002, "Unsupported WebSocket opcode")
                }
            }
        }
    }

    override fun close(code: Int, reason: String) {
        if (!closed.compareAndSet(false, true)) return
        val closeCode = if (code in 1000..4999) code else 1000
        val reasonBytes = reason.toByteArray(Charsets.UTF_8).let { bytes ->
            if (bytes.size > MAX_CONTROL_FRAME_BYTES - 2) bytes.copyOf(MAX_CONTROL_FRAME_BYTES - 2) else bytes
        }
        val payload = ByteArray(2 + reasonBytes.size)
        payload[0] = ((closeCode ushr 8) and 0xFF).toByte()
        payload[1] = (closeCode and 0xFF).toByte()
        System.arraycopy(reasonBytes, 0, payload, 2, reasonBytes.size)
        WsSocketCloser.closeAsync(socket) {
            sendFrame(OPCODE_CLOSE, payload)
        }
    }

    private fun parseServerJsonEvent(raw: String): WsServerEvent {
        val json = try {
            JSONObject(raw)
        } catch (_: JSONException) {
            return WsServerEvent.Error(WsProtocolError("invalid_message", "Invalid JSON message"))
        }
        return when (json.optString("type")) {
            "connection.ready" -> {
                val payload = json.optJSONObject("payload")
                    ?: return WsServerEvent.Error(WsProtocolError("invalid_message", "Missing ready payload"))
                val nodeId = payload.opt("node_id") as? String
                val connectionId = payload.opt("connection_id") as? String
                if (nodeId.isNullOrBlank() || connectionId.isNullOrBlank()) {
                    return WsServerEvent.Error(WsProtocolError("invalid_message", "Invalid ready payload"))
                }
                val hbSeconds = payload.opt("heartbeat_interval_seconds")?.toString()?.toIntOrNull()
                val idleSeconds = payload.opt("idle_timeout_seconds")?.toString()?.toIntOrNull()
                val instanceId = (payload.opt("coordinator_instance_id") as? String)
                    ?.takeIf { it.isNotBlank() }
                    ?.let { sanitizeWsMessage(it, accessToken) }
                WsServerEvent.Ready(
                    WsReadyInfo(
                        nodeId = nodeId,
                        connectionId = connectionId,
                        heartbeatIntervalSeconds = hbSeconds,
                        idleTimeoutSeconds = idleSeconds,
                        coordinatorInstanceId = instanceId,
                    ),
                )
            }
            "heartbeat.ack" -> {
                val messageId = json.optString("message_id")
                val payload = json.optJSONObject("payload")
                WsServerEvent.HeartbeatAck(
                    WsHeartbeatAck(
                        messageId = messageId,
                        ackMessageId = payload?.opt("ack_message_id") as? String,
                        status = payload?.opt("status") as? String,
                    ),
                )
            }
            "state.event" -> {
                val payload = json.optJSONObject("payload")
                    ?: return WsServerEvent.Error(WsProtocolError("invalid_message", "Missing state event payload"))
                val eventType = (payload.opt("event_type") as? String)?.takeIf { it.isNotBlank() }
                    ?: return WsServerEvent.Error(WsProtocolError("invalid_message", "Invalid state event type"))
                val sequence = when (val rawSeq = payload.opt("sequence")) {
                    is Number -> rawSeq.toLong()
                    is String -> rawSeq.toLongOrNull() ?: 0L
                    else -> 0L
                }
                if (sequence <= 0L) {
                    return WsServerEvent.Error(WsProtocolError("invalid_message", "Invalid state event sequence"))
                }
                val instanceId = (payload.opt("instance_id") as? String)?.takeIf { it.isNotBlank() }
                val nodeId = (payload.opt("node_id") as? String)?.takeIf { it.isNotBlank() }
                val eventId = (payload.opt("event_id") as? String)?.takeIf { it.isNotBlank() }
                val nestedPayload = payload.optJSONObject("payload")
                val attemptId = (nestedPayload?.opt("attempt_id") as? String)?.takeIf { it.isNotBlank() }
                WsServerEvent.StateEvent(
                    WsStateEvent(
                        eventType = sanitizeWsMessage(eventType, accessToken),
                        instanceId = instanceId?.let { sanitizeWsMessage(it, accessToken) },
                        nodeId = nodeId?.let { sanitizeWsMessage(it, accessToken) },
                        sequence = sequence,
                        eventId = eventId?.let { sanitizeWsMessage(it, accessToken) },
                        attemptId = attemptId?.let { sanitizeWsMessage(it, accessToken) },
                    ),
                )
            }
            "error" -> {
                val payload = json.optJSONObject("payload")
                val code = (payload?.opt("code") as? String)?.takeIf { it.isNotBlank() } ?: "server_error"
                val message = (payload?.opt("message") as? String)?.takeIf { it.isNotBlank() }
                    ?: "Coordinator returned a WebSocket error"
                WsServerEvent.Error(
                    WsProtocolError(
                        code = sanitizeWsMessage(code, accessToken),
                        message = sanitizeWsMessage(message, accessToken),
                    ),
                )
            }
            else -> WsServerEvent.Error(WsProtocolError("invalid_message", "Unsupported WebSocket message type"))
        }
    }

    private fun parseClosePayload(payload: ByteArray, secret: String): WsDisconnect {
        if (payload.isEmpty()) return WsDisconnect(null, "")
        if (payload.size == 1) return WsDisconnect(1002, "Invalid close frame")
        val code = ((payload[0].toInt() and 0xFF) shl 8) or (payload[1].toInt() and 0xFF)
        val reason = if (payload.size > 2) {
            sanitizeWsMessage(String(payload, 2, payload.size - 2, Charsets.UTF_8), secret)
        } else {
            ""
        }
        return WsDisconnect(code, reason)
    }

    private fun sendCloseEcho(code: Int) {
        val payload = byteArrayOf(((code ushr 8) and 0xFF).toByte(), (code and 0xFF).toByte())
        sendFrame(OPCODE_CLOSE, payload)
    }

    private fun sendFrame(opcode: Int, payload: ByteArray) {
        val mask = ByteArray(4).also { random.nextBytes(it) }
        val header = ByteArrayOutputStream()
        header.write(0x80 or (opcode and 0x0F))
        val len = payload.size
        when {
            len <= 125 -> header.write(0x80 or len)
            len <= 65_535 -> {
                header.write(0x80 or 126)
                header.write((len ushr 8) and 0xFF)
                header.write(len and 0xFF)
            }
            else -> {
                header.write(0x80 or 127)
                val lenLong = len.toLong()
                for (shift in 56 downTo 0 step 8) {
                    header.write(((lenLong ushr shift) and 0xFFL).toInt())
                }
            }
        }
        header.write(mask)
        val masked = ByteArray(len)
        for (i in 0 until len) {
            masked[i] = (payload[i].toInt() xor mask[i and 3].toInt()).toByte()
        }
        synchronized(writeLock) {
            output.write(header.toByteArray())
            output.write(masked)
            output.flush()
        }
    }

    private data class WsFrame(val fin: Boolean, val opcode: Int, val payload: ByteArray)

    private fun readFrame(): WsFrame = synchronized(readLock) {
        val b0 = readByte()
        val b1 = readByte()
        val fin = (b0 and 0x80) != 0
        val rsv = b0 and 0x70
        if (rsv != 0) {
            throw WsProtocolException(1002, "Reserved WebSocket bits are set")
        }
        val opcode = b0 and 0x0F
        val masked = (b1 and 0x80) != 0
        if (masked) {
            throw WsProtocolException(1002, "Unexpected masked server frame")
        }
        val len7 = b1 and 0x7F
        val length: Long = when (len7) {
            126 -> {
                val hi = readByte()
                val lo = readByte()
                ((hi shl 8) or lo).toLong()
            }
            127 -> {
                var value = 0L
                repeat(8) {
                    value = (value shl 8) or readByte().toLong()
                }
                if (value < 0L) {
                    throw WsProtocolException(1002, "Invalid 64-bit WebSocket payload length")
                }
                value
            }
            else -> len7.toLong()
        }
        if (length > MAX_WS_MESSAGE_BYTES.toLong()) {
            throw WsProtocolException(1009, "Incoming frame exceeds 64 KiB")
        }
        val payload = readExact(length.toInt())
        WsFrame(fin = fin, opcode = opcode, payload = payload)
    }

    private fun readByte(): Int {
        val value = input.read()
        if (value < 0) throw EOFException("WebSocket stream closed")
        return value
    }

    private fun readExact(length: Int): ByteArray {
        if (length == 0) return ByteArray(0)
        val buffer = ByteArray(length)
        var offset = 0
        while (offset < length) {
            val read = input.read(buffer, offset, length - offset)
            if (read < 0) throw EOFException("WebSocket stream closed mid-frame")
            offset += read
        }
        return buffer
    }
}
