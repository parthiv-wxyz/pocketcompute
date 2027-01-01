package com.pocketcompute.androidworker.auth

import java.io.IOException
import java.net.URI
import java.net.URISyntaxException
import java.time.Instant
import java.util.UUID
import kotlinx.coroutines.CancellationException
import org.json.JSONException
import org.json.JSONObject

const val MAX_AUTH_RESPONSE_BODY_BYTES = 64 * 1024
const val DEFAULT_PROTOCOL_VERSION = "1.0.0"
private const val MAX_ERROR_MESSAGE_LENGTH = 256
private val ALLOWED_HEARTBEAT_STATUSES = setOf("available", "busy", "paused", "offline")

fun interface AuthorizedHttpTransport {
    suspend fun request(
        method: String,
        url: String,
        body: String?,
        headers: Map<String, String>,
        connectTimeoutMillis: Int,
        readTimeoutMillis: Int,
    ): AuthHttpResponse
}

data class AuthHttpResponse(
    val statusCode: Int,
    val body: String,
    val retryAfterSeconds: Long? = null,
    val dateHeader: String? = null,
)

data class AuthApiError(
    val statusCode: Int,
    val code: String,
    val message: String,
    val retryAfterSeconds: Long? = null,
)

sealed class AuthApiResult<out T> {
    data class Success<T>(val value: T) : AuthApiResult<T>()
    data class Failure(val error: AuthApiError) : AuthApiResult<Nothing>()
}

data class PairRequestInfo(
    val requestId: String,
    val nodeId: String,
    val status: String,
    val expiresAt: String,
    val claimToken: String,
    val verificationCode: String? = null,
    val coordinatorPublicKeySpkiB64: String? = null,
    val coordinatorFingerprintSha256: String? = null,
) {
    override fun toString(): String =
        "PairRequestInfo(requestId=$requestId, nodeId=$nodeId, status=$status, " +
            "expiresAt=$expiresAt, claimToken=<redacted>, verificationCode=$verificationCode, " +
            "coordinatorFingerprintSha256=$coordinatorFingerprintSha256)"
}

data class PairStatusInfo(
    val requestId: String,
    val nodeId: String,
    val status: String,
    val expiresAt: String,
    val verificationCode: String? = null,
    val coordinatorPublicKeySpkiB64: String? = null,
    val coordinatorFingerprintSha256: String? = null,
)

data class SessionStatusInfo(
    val sessionId: String,
    val nodeId: String,
    val expiresAt: String,
    val status: String,
    val protocolVersion: String,
)

data class SessionGrant(
    val nodeId: String,
    val status: String,
    val sessionId: String,
    val expiresAt: String,
    val accessToken: String,
    val requestId: String? = null,
) {
    override fun toString(): String =
        "SessionGrant(nodeId=$nodeId, status=$status, sessionId=$sessionId, " +
            "expiresAt=$expiresAt, accessToken=<redacted>, requestId=$requestId)"
}

class WorkerPairingClient(
    endpointBaseUrl: String,
    private val transport: AuthorizedHttpTransport,
    private val connectTimeoutMillis: Int = 3_000,
    private val readTimeoutMillis: Int = 3_000,
    private val clock: () -> Instant = { Instant.now() },
    private val messageIdGenerator: () -> String = { UUID.randomUUID().toString() },
) {
    private val baseUrl: String = validateLoopbackBaseUrl(endpointBaseUrl)

    init {
        require(connectTimeoutMillis > 0 && readTimeoutMillis > 0) {
            "timeouts must be positive"
        }
    }

    suspend fun requestPairing(
        nodeId: String,
        displayName: String,
        agentVersion: String,
        protocolVersion: String = DEFAULT_PROTOCOL_VERSION,
        capabilityProfileJson: JSONObject? = null,
    ): AuthApiResult<PairRequestInfo> {
        val validNodeId = validateNodeId(nodeId)
        val payload = JSONObject().apply {
            put(
                "node",
                JSONObject().apply {
                    put("node_id", validNodeId)
                    put("display_name", displayName)
                    put("role", "worker")
                    put("agent_version", agentVersion)
                    put("protocol_version", protocolVersion)
                },
            )
            if (capabilityProfileJson != null) {
                put("capability_profile", capabilityProfileJson)
            }
        }
        return executeJson(
            method = "POST",
            path = "/api/v1/pair/request",
            body = payload.toString(),
            headers = JSON_HEADERS,
            secrets = emptyList(),
        ) { json ->
            val responseNodeId = json.requireNonBlankString("node_id")
            if (responseNodeId != validNodeId) {
                throw JSONException("node_id mismatch")
            }
            PairRequestInfo(
                requestId = json.requireNonBlankString("request_id"),
                nodeId = responseNodeId,
                status = json.requireNonBlankString("status"),
                expiresAt = json.requireNonBlankString("expires_at"),
                claimToken = json.requireNonBlankString("claim_token"),
                verificationCode = json.optValidVerificationCode("verification_code"),
                coordinatorPublicKeySpkiB64 = json.optNonBlankString("coordinator_public_key_spki_b64"),
                coordinatorFingerprintSha256 = json.optNonBlankString("coordinator_fingerprint_sha256"),
            )
        }
    }

    suspend fun checkPairingStatus(
        requestId: String,
        nodeId: String,
        claimToken: String,
    ): AuthApiResult<PairStatusInfo> {
        val validNodeId = validateNodeId(nodeId)
        val payload = JSONObject().apply {
            put("request_id", requestId)
            put("node_id", validNodeId)
            put("claim_token", claimToken)
        }
        return executeJson(
            method = "POST",
            path = "/api/v1/pair/status",
            body = payload.toString(),
            headers = JSON_HEADERS,
            secrets = listOf(claimToken),
        ) { json ->
            val responseRequestId = json.requireNonBlankString("request_id")
            val responseNodeId = json.requireNonBlankString("node_id")
            if (responseRequestId != requestId || responseNodeId != validNodeId) {
                throw JSONException("pairing status identity mismatch")
            }
            PairStatusInfo(
                requestId = responseRequestId,
                nodeId = responseNodeId,
                status = json.requireNonBlankString("status"),
                expiresAt = json.requireNonBlankString("expires_at"),
                verificationCode = json.optValidVerificationCode("verification_code"),
                coordinatorPublicKeySpkiB64 = json.optNonBlankString("coordinator_public_key_spki_b64"),
                coordinatorFingerprintSha256 = json.optNonBlankString("coordinator_fingerprint_sha256"),
            )
        }
    }

    suspend fun claimPairing(
        requestId: String,
        nodeId: String,
        claimToken: String,
    ): AuthApiResult<SessionGrant> {
        val validNodeId = validateNodeId(nodeId)
        val payload = JSONObject().apply {
            put("request_id", requestId)
            put("node_id", validNodeId)
            put("claim_token", claimToken)
        }
        return executeJson(
            method = "POST",
            path = "/api/v1/pair/claim",
            body = payload.toString(),
            headers = JSON_HEADERS,
            secrets = listOf(claimToken),
        ) { json ->
            val responseRequestId = json.requireNonBlankString("request_id")
            val responseNodeId = json.requireNonBlankString("node_id")
            if (responseRequestId != requestId || responseNodeId != validNodeId) {
                throw JSONException("pairing claim identity mismatch")
            }
            val session = json.requireObject("session")
            SessionGrant(
                nodeId = responseNodeId,
                status = json.requireNonBlankString("status"),
                sessionId = session.requireNonBlankString("session_id"),
                expiresAt = session.requireNonBlankString("expires_at"),
                accessToken = json.requireNonBlankString("access_token"),
                requestId = responseRequestId,
            )
        }
    }

    suspend fun requestAuthChallenge(nonce: String): AuthApiResult<CoordinatorIdentityChallenge> {
        require(CHALLENGE_NONCE_PATTERN.matches(nonce)) { "Invalid challenge nonce format" }
        val payload = JSONObject().apply {
            put("nonce", nonce)
        }
        return executeJson(
            method = "POST",
            path = "/api/v1/auth/challenge",
            body = payload.toString(),
            headers = JSON_HEADERS,
            secrets = emptyList(),
        ) { json ->
            CoordinatorIdentityChallenge(
                coordinatorId = json.requireNonBlankString("coordinator_id"),
                coordinatorPublicKeySpkiB64 = json.requireNonBlankString("coordinator_public_key_spki_b64"),
                coordinatorFingerprintSha256 = json.requireNonBlankString("coordinator_fingerprint_sha256"),
                nonce = json.requireNonBlankString("nonce"),
                issuedAtUtc = json.requireNonBlankString("issued_at_utc"),
                signatureAlgorithm = json.requireNonBlankString("signature_algorithm"),
                signatureB64 = json.requireNonBlankString("signature_b64"),
            )
        }
    }

    suspend fun verifySession(accessToken: String): AuthApiResult<SessionStatusInfo> = executeJson(
        method = "GET",
        path = "/api/v1/sessions/me",
        body = null,
        headers = bearerHeaders(accessToken),
        secrets = listOf(accessToken),
    ) { json ->
        SessionStatusInfo(
            sessionId = json.requireNonBlankString("session_id"),
            nodeId = json.requireNonBlankString("node_id"),
            expiresAt = json.requireNonBlankString("expires_at"),
            status = json.requireNonBlankString("status"),
            protocolVersion = json.requireNonBlankString("protocol_version"),
        )
    }

    suspend fun renewSession(
        accessToken: String,
        idempotencyKey: String? = null,
    ): AuthApiResult<SessionGrant> {
        val headers = buildMap {
            putAll(bearerHeaders(accessToken))
            if (idempotencyKey != null) {
                put("X-Idempotency-Key", validateHeaderSafeToken(idempotencyKey, "idempotencyKey"))
            }
        }
        return executeJson(
            method = "POST",
            path = "/api/v1/sessions/renew",
            body = null,
            headers = headers,
            secrets = listOf(accessToken),
        ) { json ->
            val session = json.requireObject("session")
            SessionGrant(
                nodeId = json.requireNonBlankString("node_id"),
                status = json.requireNonBlankString("status"),
                sessionId = session.requireNonBlankString("session_id"),
                expiresAt = session.requireNonBlankString("expires_at"),
                accessToken = json.requireNonBlankString("access_token"),
            )
        }
    }

    suspend fun uploadProfile(
        nodeId: String,
        accessToken: String,
        profileJson: JSONObject,
    ): AuthApiResult<Unit> {
        val validNodeId = validateNodeId(nodeId)
        return executeJson(
            method = "PUT",
            path = "/api/v1/nodes/$validNodeId/profile",
            body = profileJson.toString(),
            headers = bearerHeaders(accessToken, includeContentType = true),
            secrets = listOf(accessToken),
        ) { json ->
            json.requireObject("node")
            json.requireObject("profile")
        }
    }

    suspend fun sendHeartbeat(
        nodeId: String,
        accessToken: String,
        status: String = "available",
    ): AuthApiResult<Unit> {
        val validNodeId = validateNodeId(nodeId)
        require(status in ALLOWED_HEARTBEAT_STATUSES) { "Invalid heartbeat status" }
        val nowIso = clock().toString()
        val payload = JSONObject().apply {
            put("message_id", messageIdGenerator())
            put("protocol_version", DEFAULT_PROTOCOL_VERSION)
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
        return executeJson(
            method = "POST",
            path = "/api/v1/nodes/$validNodeId/heartbeat",
            body = payload.toString(),
            headers = bearerHeaders(accessToken, includeContentType = true),
            secrets = listOf(accessToken),
        ) { json ->
            json.requireNonBlankString("node_id")
        }
    }

    private suspend fun <T> executeJson(
        method: String,
        path: String,
        body: String?,
        headers: Map<String, String>,
        secrets: List<String>,
        parser: (JSONObject) -> T,
    ): AuthApiResult<T> {
        val response = try {
            transport.request(
                method = method,
                url = "$baseUrl$path",
                body = body,
                headers = headers,
                connectTimeoutMillis = connectTimeoutMillis,
                readTimeoutMillis = readTimeoutMillis,
            )
        } catch (error: CancellationException) {
            throw error
        } catch (error: IOException) {
            return AuthApiResult.Failure(
                AuthApiError(
                    statusCode = 0,
                    code = "transport_error",
                    message = sanitizeAuthMessage(error.message ?: "Coordinator request failed", secrets),
                ),
            )
        } catch (error: Exception) {
            return AuthApiResult.Failure(
                AuthApiError(
                    statusCode = 0,
                    code = "transport_error",
                    message = sanitizeAuthMessage(error.message ?: "Coordinator request failed", secrets),
                ),
            )
        }

        if (response.body.toByteArray(Charsets.UTF_8).size > MAX_AUTH_RESPONSE_BODY_BYTES) {
            return AuthApiResult.Failure(
                AuthApiError(
                    statusCode = response.statusCode,
                    code = "response_too_large",
                    message = "Response body exceeds 64 KiB",
                ),
            )
        }

        if (response.statusCode !in 200..299) {
            val safeRetryAfter = response.retryAfterSeconds?.coerceIn(0L, MAX_RETRY_AFTER_SECONDS)
            return AuthApiResult.Failure(
                parseErrorEnvelope(response.statusCode, response.body, secrets, safeRetryAfter),
            )
        }

        val json = try {
            JSONObject(response.body)
        } catch (_: JSONException) {
            return AuthApiResult.Failure(
                AuthApiError(
                    statusCode = response.statusCode,
                    code = "invalid_response",
                    message = "Invalid coordinator JSON response",
                ),
            )
        }

        return try {
            AuthApiResult.Success(parser(json))
        } catch (_: JSONException) {
            AuthApiResult.Failure(
                AuthApiError(
                    statusCode = response.statusCode,
                    code = "invalid_response",
                    message = "Coordinator response did not match expected schema",
                ),
            )
        }
    }

    private fun parseErrorEnvelope(
        statusCode: Int,
        body: String,
        secrets: List<String>,
        retryAfterSeconds: Long? = null,
    ): AuthApiError {
        if (body.isNotBlank()) {
            try {
                val root = JSONObject(body)
                val errorObj = root.optJSONObject("error")
                if (errorObj != null) {
                    val code = errorObj.opt("code") as? String
                    val message = errorObj.opt("message") as? String
                    if (!code.isNullOrBlank()) {
                        val safeCode = sanitizeAuthMessage(code, secrets)
                        val safeMessage = sanitizeAuthMessage(
                            if (!message.isNullOrBlank()) message else "Coordinator returned HTTP $statusCode",
                            secrets,
                        )
                        return AuthApiError(
                            statusCode = statusCode,
                            code = safeCode,
                            message = safeMessage,
                            retryAfterSeconds = retryAfterSeconds,
                        )
                    }
                }
            } catch (_: JSONException) {
                // Fall back to generic status error without echoing raw body content.
            }
        }
        return AuthApiError(
            statusCode = statusCode,
            code = "http_error",
            message = "Coordinator returned HTTP $statusCode",
            retryAfterSeconds = retryAfterSeconds,
        )
    }

    private fun bearerHeaders(
        accessToken: String,
        includeContentType: Boolean = false,
    ): Map<String, String> = buildMap {
        val safeToken = validateHeaderSafeToken(accessToken)
        put("Accept", "application/json")
        put("Authorization", "Bearer $safeToken")
        if (includeContentType) {
            put("Content-Type", "application/json")
        }
    }

    companion object {
        private val JSON_HEADERS = mapOf(
            "Accept" to "application/json",
            "Content-Type" to "application/json",
        )

        internal fun validateLoopbackBaseUrl(rawUrl: String): String {
            val trimmed = rawUrl.trim()
            val uri = try {
                URI(trimmed)
            } catch (_: URISyntaxException) {
                throw IllegalArgumentException("Invalid coordinator base URL")
            }
            require(uri.scheme != null && uri.scheme.equals("http", ignoreCase = true)) {
                "Only loopback http:// coordinator URLs are permitted"
            }
            require(uri.userInfo == null) {
                "Coordinator base URL must not contain user info"
            }
            val host = uri.host
            require(host == "127.0.0.1" || host == "localhost") {
                "Coordinator base URL must use loopback host 127.0.0.1 or localhost"
            }
            require(uri.rawQuery == null && uri.rawFragment == null) {
                "Coordinator base URL must not contain query or fragment"
            }
            val path = uri.rawPath.orEmpty()
            require(path.isEmpty() || path == "/") {
                "Coordinator base URL must not contain a path"
            }
            if (uri.port != -1) {
                require(uri.port in 1..65535) {
                    "Coordinator port must be between 1 and 65535"
                }
            }
            return if (uri.port != -1) "http://$host:${uri.port}" else "http://$host"
        }
    }
}

private fun JSONObject.requireNonBlankString(field: String): String {
    val value = opt(field)
    if (value !is String || value.isBlank()) {
        throw JSONException("Missing or invalid string field: $field")
    }
    return value
}

private fun JSONObject.requireObject(field: String): JSONObject {
    val value = opt(field)
    if (value !is JSONObject) {
        throw JSONException("Missing or invalid object field: $field")
    }
    return value
}

private fun JSONObject.optNonBlankString(field: String): String? {
    val value = opt(field)
    return (value as? String)?.takeIf { it.isNotBlank() }
}

private fun JSONObject.optValidVerificationCode(field: String): String? {
    val value = optNonBlankString(field) ?: return null
    return value.takeIf { PAIRING_SAS_PATTERN.matches(it) }
}

internal fun containsHeaderControlChars(value: String): Boolean =
    value.any { it == '\r' || it == '\n' || it == '\u0000' || it.code < 0x20 || it.code == 0x7F }

internal fun validateHeaderSafeToken(token: String, fieldName: String = "accessToken"): String {
    require(token.isNotBlank()) { "$fieldName must not be blank" }
    require(!containsHeaderControlChars(token) && token.none { it.isWhitespace() }) {
        "$fieldName contains invalid header characters"
    }
    require(token.length <= 512) { "$fieldName exceeds maximum allowed length" }
    return token
}

internal fun sanitizeAuthMessage(message: String, secrets: Collection<String?>): String {
    var sanitized = message
    for (secret in secrets) {
        if (!secret.isNullOrEmpty()) {
            sanitized = sanitized.replace(secret, "<redacted>")
        }
    }
    return if (sanitized.length > MAX_ERROR_MESSAGE_LENGTH) {
        sanitized.take(MAX_ERROR_MESSAGE_LENGTH)
    } else {
        sanitized
    }
}
