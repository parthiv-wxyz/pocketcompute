package com.pocketcompute.androidworker.auth

import java.time.Duration
import java.time.Instant
import java.time.format.DateTimeParseException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONObject

class WorkerAuthCoordinator(
    private val store: CredentialStore,
    private val client: WorkerPairingClient,
    private val displayName: String,
    private val agentVersion: String,
    private val protocolVersion: String = DEFAULT_PROTOCOL_VERSION,
    private val capabilityProfileProvider: () -> JSONObject? = { null },
    private val renewThreshold: Duration = Duration.ofMinutes(5),
    private val clock: () -> Instant = { Instant.now() },
) {
    private val mutex = Mutex()
    private val _state = MutableStateFlow(WorkerAuthState.UNPAIRED)
    private val _message = MutableStateFlow<String?>(null)
    private val _nodeId = MutableStateFlow(store.getOrCreateNodeId())
    private val _sessionExpiresAt = MutableStateFlow<String?>(null)
    private var profileUploadedForSessionId: String? = null

    val state: StateFlow<WorkerAuthState> = _state.asStateFlow()
    val message: StateFlow<String?> = _message.asStateFlow()
    val nodeId: StateFlow<String> = _nodeId.asStateFlow()
    val sessionExpiresAt: StateFlow<String?> = _sessionExpiresAt.asStateFlow()

    suspend fun initialize() = mutex.withLock {
        val currentNodeId = store.getOrCreateNodeId()
        val creds = store.load()
        _nodeId.value = currentNodeId
        _sessionExpiresAt.value = creds.sessionExpiresAt
        when {
            !creds.accessToken.isNullOrBlank() -> {
                _state.value = WorkerAuthState.PAIRED
                _message.value = "Stored session ready to authenticate"
            }
            !creds.requestId.isNullOrBlank() && !creds.claimToken.isNullOrBlank() -> {
                _state.value = when (creds.pairingStatus) {
                    "approved" -> WorkerAuthState.PAIRED
                    "rejected" -> WorkerAuthState.PAIRING_REJECTED
                    else -> WorkerAuthState.PAIRING_PENDING
                }
                _message.value = when (_state.value) {
                    WorkerAuthState.PAIRED -> "Pairing approved; ready to claim session"
                    WorkerAuthState.PAIRING_REJECTED -> "Pairing request was rejected"
                    else -> "Awaiting coordinator approval"
                }
            }
            else -> {
                _state.value = WorkerAuthState.UNPAIRED
                _message.value = "Not paired with coordinator"
            }
        }
    }

    suspend fun requestPairing(): WorkerAuthState = mutex.withLock {
        val currentNodeId = store.getOrCreateNodeId()
        _nodeId.value = currentNodeId
        val result = client.requestPairing(
            nodeId = currentNodeId,
            displayName = displayName,
            agentVersion = agentVersion,
            protocolVersion = protocolVersion,
            capabilityProfileJson = capabilityProfileProvider(),
        )
        when (result) {
            is AuthApiResult.Success -> {
                val info = result.value
                store.save(
                    WorkerCredentials(
                        nodeId = currentNodeId,
                        requestId = info.requestId,
                        claimToken = info.claimToken,
                        sessionId = null,
                        accessToken = null,
                        sessionExpiresAt = null,
                        pairingStatus = info.status,
                    ),
                )
                profileUploadedForSessionId = null
                _sessionExpiresAt.value = null
                _state.value = WorkerAuthState.PAIRING_PENDING
                _message.value = "Pairing requested; awaiting coordinator approval"
            }
            is AuthApiResult.Failure -> {
                _message.value = sanitizeAuthMessage(result.error.message, emptyList())
            }
        }
        _state.value
    }

    suspend fun syncWithCoordinator(): WorkerAuthState = mutex.withLock {
        val currentNodeId = store.getOrCreateNodeId()
        _nodeId.value = currentNodeId
        val creds = store.load()

        if (!creds.accessToken.isNullOrBlank()) {
            return@withLock syncAuthenticatedSessionLocked(creds)
        }
        if (!creds.requestId.isNullOrBlank() && !creds.claimToken.isNullOrBlank()) {
            return@withLock syncPendingPairingLocked(creds)
        }
        _sessionExpiresAt.value = null
        _state.value = WorkerAuthState.UNPAIRED
        _message.value = "Not paired with coordinator"
        _state.value
    }

    suspend fun renewSessionNow(): WorkerAuthState = mutex.withLock {
        val creds = store.load()
        val accessToken = creds.accessToken
        if (accessToken.isNullOrBlank()) {
            _state.value = WorkerAuthState.UNPAIRED
            _sessionExpiresAt.value = null
            _message.value = "No active session to renew"
            return@withLock _state.value
        }
        performRenewalLocked(creds.nodeId, accessToken, creds.claimToken)
        _state.value
    }

    suspend fun clearLocalPairing() = mutex.withLock {
        val currentNodeId = store.getOrCreateNodeId()
        store.clearPairing()
        store.clearSession()
        profileUploadedForSessionId = null
        _nodeId.value = currentNodeId
        _sessionExpiresAt.value = null
        _state.value = WorkerAuthState.UNPAIRED
        _message.value = "Local pairing cleared"
    }

    suspend fun onTransportDisconnected(shouldApply: () -> Boolean = { true }) = mutex.withLock {
        if (!shouldApply()) return@withLock
        val creds = store.load()
        _nodeId.value = creds.nodeId
        when {
            !creds.accessToken.isNullOrBlank() -> {
                _state.value = WorkerAuthState.PAIRED
                _message.value = "Disconnected; stored session preserved for reconnect"
            }
            !creds.requestId.isNullOrBlank() && !creds.claimToken.isNullOrBlank() -> {
                _state.value = if (creds.pairingStatus == "approved") {
                    WorkerAuthState.PAIRED
                } else {
                    WorkerAuthState.PAIRING_PENDING
                }
                _message.value = "Disconnected; pending pairing preserved"
            }
            else -> {
                if (_state.value == WorkerAuthState.UNPAIRED) {
                    _message.value = "Not paired with coordinator"
                }
            }
        }
    }

    private suspend fun syncAuthenticatedSessionLocked(creds: WorkerCredentials): WorkerAuthState {
        val initialToken = creds.accessToken ?: return WorkerAuthState.UNPAIRED
        _state.value = WorkerAuthState.AUTHENTICATING
        _message.value = "Authenticating session"

        val verifyResult = client.verifySession(initialToken)
        val status = when (verifyResult) {
            is AuthApiResult.Success -> verifyResult.value
            is AuthApiResult.Failure -> {
                return handleSessionFailureLocked(
                    error = verifyResult.error,
                    secrets = listOf(initialToken, creds.claimToken),
                )
            }
        }

        if (status.nodeId != creds.nodeId) {
            clearSessionLocked("Session identity mismatch; pair again")
            _state.value = WorkerAuthState.ACCESS_REVOKED
            return _state.value
        }

        var activeToken = initialToken
        var activeSessionId = status.sessionId
        var activeExpiresAt = status.expiresAt

        store.save(
            creds.copy(
                sessionId = activeSessionId,
                accessToken = activeToken,
                sessionExpiresAt = activeExpiresAt,
            ),
        )
        _sessionExpiresAt.value = activeExpiresAt

        if (isWithinRenewWindow(activeExpiresAt, renewThreshold, clock())) {
            val renewed = performRenewalLocked(creds.nodeId, activeToken, creds.claimToken)
            if (renewed != null) {
                activeToken = renewed.accessToken
                activeSessionId = renewed.sessionId
                activeExpiresAt = renewed.expiresAt
            } else if (_state.value == WorkerAuthState.SESSION_EXPIRED ||
                _state.value == WorkerAuthState.ACCESS_REVOKED
            ) {
                return _state.value
            }
        }

        // Emit AUTHENTICATED only after any needed renewal finishes so the
        // WebSocket manager never opens a socket with a dying session token.
        _state.value = WorkerAuthState.AUTHENTICATED
        _message.value = if (activeToken != initialToken) "Session renewed" else "Authenticated with coordinator"

        uploadProfileIfNeededLocked(creds.nodeId, activeSessionId, activeToken, creds.claimToken)
        if (_state.value == WorkerAuthState.SESSION_EXPIRED ||
            _state.value == WorkerAuthState.ACCESS_REVOKED
        ) {
            return _state.value
        }

        val heartbeatResult = client.sendHeartbeat(creds.nodeId, activeToken, "available")
        if (heartbeatResult is AuthApiResult.Failure && isTerminalAuthFailure(heartbeatResult.error.code)) {
            return handleSessionFailureLocked(heartbeatResult.error, listOf(activeToken, creds.claimToken))
        }

        return _state.value
    }

    private suspend fun syncPendingPairingLocked(creds: WorkerCredentials): WorkerAuthState {
        val requestId = creds.requestId ?: return WorkerAuthState.UNPAIRED
        val claimToken = creds.claimToken ?: return WorkerAuthState.UNPAIRED

        val statusResult = client.checkPairingStatus(requestId, creds.nodeId, claimToken)
        val statusInfo = when (statusResult) {
            is AuthApiResult.Success -> statusResult.value
            is AuthApiResult.Failure -> {
                val error = statusResult.error
                when {
                    error.code == "pairing_request_expired" ||
                        error.code == "pairing_credential_expired" ||
                        error.statusCode == 410 -> {
                        store.clearPairing()
                        _state.value = WorkerAuthState.UNPAIRED
                        _message.value = "Pairing request expired"
                    }
                    error.code == "pairing_request_not_found" ||
                        error.code == "invalid_pairing_credential" -> {
                        store.clearPairing()
                        _state.value = WorkerAuthState.UNPAIRED
                        _message.value = sanitizeAuthMessage(error.message, listOf(claimToken))
                    }
                    else -> {
                        _message.value = sanitizeAuthMessage(error.message, listOf(claimToken))
                    }
                }
                return _state.value
            }
        }

        when (statusInfo.status) {
            "pending" -> {
                store.save(creds.copy(pairingStatus = "pending"))
                _state.value = WorkerAuthState.PAIRING_PENDING
                _message.value = "Awaiting coordinator approval"
            }
            "approved" -> {
                store.save(creds.copy(pairingStatus = "approved"))
                _state.value = WorkerAuthState.PAIRED
                _message.value = "Pairing approved; claiming session"
                claimApprovedPairingLocked(creds.nodeId, requestId, claimToken)
            }
            "rejected" -> {
                store.clearPairing()
                _state.value = WorkerAuthState.PAIRING_REJECTED
                _message.value = "Pairing request was rejected by coordinator"
            }
            "expired" -> {
                store.clearPairing()
                _state.value = WorkerAuthState.UNPAIRED
                _message.value = "Pairing request expired"
            }
            "claimed" -> {
                store.clearPairing()
                _state.value = WorkerAuthState.UNPAIRED
                _message.value = "Pairing request was already claimed"
            }
            else -> {
                _message.value = "Unknown pairing status"
            }
        }
        return _state.value
    }

    private suspend fun claimApprovedPairingLocked(
        nodeId: String,
        requestId: String,
        claimToken: String,
    ) {
        val claimResult = client.claimPairing(requestId, nodeId, claimToken)
        when (claimResult) {
            is AuthApiResult.Success -> {
                val grant = claimResult.value
                // Delete claimToken and requestId immediately once the session token is issued.
                store.save(
                    WorkerCredentials(
                        nodeId = nodeId,
                        requestId = null,
                        claimToken = null,
                        sessionId = grant.sessionId,
                        accessToken = grant.accessToken,
                        sessionExpiresAt = grant.expiresAt,
                        pairingStatus = null,
                    ),
                )
                profileUploadedForSessionId = null
                _sessionExpiresAt.value = grant.expiresAt
                _state.value = WorkerAuthState.AUTHENTICATED
                _message.value = "Paired and authenticated"
                uploadProfileIfNeededLocked(nodeId, grant.sessionId, grant.accessToken, claimToken)
            }
            is AuthApiResult.Failure -> {
                val error = claimResult.error
                when {
                    error.code == "pairing_credential_expired" || error.statusCode == 410 -> {
                        store.clearPairing()
                        _state.value = WorkerAuthState.UNPAIRED
                        _message.value = "Pairing request expired"
                    }
                    error.code == "pairing_claim_replayed" -> {
                        store.clearPairing()
                        _state.value = WorkerAuthState.UNPAIRED
                        _message.value = "Pairing request was already claimed"
                    }
                    error.code == "invalid_pairing_credential" -> {
                        store.clearPairing()
                        _state.value = WorkerAuthState.UNPAIRED
                        _message.value = "Pairing credential is invalid"
                    }
                    else -> {
                        _message.value = sanitizeAuthMessage(error.message, listOf(claimToken))
                    }
                }
            }
        }
    }

    private suspend fun performRenewalLocked(
        nodeId: String,
        accessToken: String,
        claimToken: String?,
    ): SessionGrant? {
        val renewResult = client.renewSession(accessToken)
        return when (renewResult) {
            is AuthApiResult.Success -> {
                val grant = renewResult.value
                if (grant.nodeId != nodeId) {
                    clearSessionLocked("Session identity mismatch; pair again")
                    _state.value = WorkerAuthState.ACCESS_REVOKED
                    return null
                }
                store.save(
                    WorkerCredentials(
                        nodeId = nodeId,
                        requestId = null,
                        claimToken = null,
                        sessionId = grant.sessionId,
                        accessToken = grant.accessToken,
                        sessionExpiresAt = grant.expiresAt,
                        pairingStatus = null,
                    ),
                )
                _sessionExpiresAt.value = grant.expiresAt
                _state.value = WorkerAuthState.AUTHENTICATED
                _message.value = "Session renewed"
                grant
            }
            is AuthApiResult.Failure -> {
                val error = renewResult.error
                if (isTerminalAuthFailure(error.code)) {
                    handleSessionFailureLocked(error, listOf(accessToken, claimToken))
                } else {
                    _message.value = sanitizeAuthMessage(error.message, listOf(accessToken, claimToken))
                }
                null
            }
        }
    }

    private suspend fun uploadProfileIfNeededLocked(
        nodeId: String,
        sessionId: String,
        accessToken: String,
        claimToken: String?,
    ) {
        if (profileUploadedForSessionId == sessionId) return
        val profileJson = capabilityProfileProvider() ?: return
        val result = client.uploadProfile(nodeId, accessToken, profileJson)
        when (result) {
            is AuthApiResult.Success -> {
                profileUploadedForSessionId = sessionId
            }
            is AuthApiResult.Failure -> {
                if (isTerminalAuthFailure(result.error.code)) {
                    handleSessionFailureLocked(result.error, listOf(accessToken, claimToken))
                }
            }
        }
    }

    private fun handleSessionFailureLocked(
        error: AuthApiError,
        secrets: List<String?>,
    ): WorkerAuthState {
        return when (error.code) {
            "session_expired" -> {
                clearSessionLocked("Session expired; pair again")
                _state.value = WorkerAuthState.SESSION_EXPIRED
                _state.value
            }
            "session_revoked", "access_revoked", "invalid_authentication" -> {
                clearSessionLocked("Session access revoked; pair again")
                _state.value = WorkerAuthState.ACCESS_REVOKED
                _state.value
            }
            else -> {
                _state.value = WorkerAuthState.PAIRED
                _message.value = sanitizeAuthMessage(
                    error.message.ifBlank { "Unable to reach coordinator" },
                    secrets,
                )
                _state.value
            }
        }
    }

    private fun clearSessionLocked(reason: String) {
        store.clearSession()
        profileUploadedForSessionId = null
        _sessionExpiresAt.value = null
        _message.value = reason
    }

    private fun isTerminalAuthFailure(code: String): Boolean =
        code == "session_expired" ||
            code == "session_revoked" ||
            code == "access_revoked" ||
            code == "invalid_authentication"

    private fun isWithinRenewWindow(
        expiresAt: String,
        threshold: Duration,
        now: Instant,
    ): Boolean {
        val expiry = try {
            Instant.parse(expiresAt)
        } catch (_: DateTimeParseException) {
            return false
        }
        return !now.isBefore(expiry.minus(threshold))
    }
}
