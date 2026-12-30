package com.pocketcompute.androidworker.auth

import java.time.Duration
import java.time.Instant
import java.time.format.DateTimeParseException
import java.util.UUID
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONObject

data class AuthSyncOutcome(
    val state: WorkerAuthState,
    val activeAccessToken: String? = null,
    val tokenRotated: Boolean = false,
    val sessionExpiresAt: String? = null,
    val transientRenewalFailure: Boolean = false,
    val retryAfterSeconds: Long? = null,
)

sealed class CoordinatorVerifyResult {
    data object Ok : CoordinatorVerifyResult()
    data class IdentityMismatch(val message: String) : CoordinatorVerifyResult()
    data class TrustRequired(val message: String) : CoordinatorVerifyResult()
    data class TransientError(val message: String, val retryAfterSeconds: Long? = null) : CoordinatorVerifyResult()
}

class WorkerAuthCoordinator(
    private val store: CredentialStore,
    private val client: WorkerPairingClient,
    private val displayName: String,
    private val agentVersion: String,
    private val protocolVersion: String = DEFAULT_PROTOCOL_VERSION,
    private val capabilityProfileProvider: () -> JSONObject? = { null },
    private val renewThreshold: Duration = Duration.ofMinutes(5),
    private val clock: () -> Instant = { Instant.now() },
    private val expectedCoordinatorId: String = "windows-coordinator",
    private val challengeNonceGenerator: () -> String = ::generateChallengeNonce,
    private val idempotencyKeyGenerator: () -> String = { UUID.randomUUID().toString() },
    private val requireCoordinatorIdentityVerification: Boolean = true,
    internal val backoffController: OperationBackoffController = OperationBackoffController(),
) {
    private val mutex = Mutex()
    private val _state = MutableStateFlow(WorkerAuthState.UNPAIRED)
    private val _message = MutableStateFlow<String?>(null)
    private val _nodeId = MutableStateFlow(store.getOrCreateNodeId())
    private val _sessionExpiresAt = MutableStateFlow<String?>(null)
    private val _verificationCode = MutableStateFlow<String?>(null)
    private val _coordinatorTrustRequired = MutableStateFlow(false)
    private val _coordinatorIdentityMismatch = MutableStateFlow(false)
    private val _pendingCoordinatorFingerprint = MutableStateFlow<String?>(null)
    private var profileUploadedForSessionId: String? = null
    private var lastUploadedProfileDigest: String? = null
    private var pendingCoordinatorPin: CoordinatorPin? = null
    private var verifiedChallengePin: CoordinatorPin? = null

    val state: StateFlow<WorkerAuthState> = _state.asStateFlow()
    val message: StateFlow<String?> = _message.asStateFlow()
    val nodeId: StateFlow<String> = _nodeId.asStateFlow()
    val sessionExpiresAt: StateFlow<String?> = _sessionExpiresAt.asStateFlow()
    val verificationCode: StateFlow<String?> = _verificationCode.asStateFlow()
    val coordinatorTrustRequired: StateFlow<Boolean> = _coordinatorTrustRequired.asStateFlow()
    val coordinatorIdentityMismatch: StateFlow<Boolean> = _coordinatorIdentityMismatch.asStateFlow()
    val pendingCoordinatorFingerprint: StateFlow<String?> = _pendingCoordinatorFingerprint.asStateFlow()

    suspend fun initialize() = mutex.withLock {
        val currentNodeId = store.getOrCreateNodeId()
        val creds = store.load()
        _nodeId.value = currentNodeId
        _sessionExpiresAt.value = creds.sessionExpiresAt
        _coordinatorIdentityMismatch.value = false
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

    suspend fun requestPairing(shouldApply: () -> Boolean = { true }): WorkerAuthState = mutex.withLock {
        val currentNodeId = store.getOrCreateNodeId()
        _nodeId.value = currentNodeId
        val existingCreds = store.load()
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
                val candidatePin = extractValidatedPin(
                    info.coordinatorPublicKeySpkiB64,
                    info.coordinatorFingerprintSha256,
                )
                if (requireCoordinatorIdentityVerification && candidatePin == null) {
                    if (shouldApply()) {
                        _coordinatorIdentityMismatch.value = true
                        _message.value = "Coordinator did not provide a valid identity key; pairing refused"
                    }
                    return@withLock _state.value
                }
                if (existingCreds.coordinatorFingerprintSha256 != null &&
                    candidatePin != null &&
                    candidatePin.fingerprintSha256 != existingCreds.coordinatorFingerprintSha256
                ) {
                    if (shouldApply()) {
                        _coordinatorIdentityMismatch.value = true
                        _message.value = "Coordinator identity mismatch; clear pairing to pair with a different coordinator"
                    }
                    return@withLock _state.value
                }
                val savedPin = candidatePin ?: existingCreds.coordinatorPinOrNull()
                val localSas = savedPin?.let {
                    derivePairingVerificationCode(
                        requestId = info.requestId,
                        nodeId = currentNodeId,
                        coordinatorFingerprintSha256 = it.fingerprintSha256,
                        tokenHashHex = sha256Hex(info.claimToken),
                    )
                }
                if (localSas != null && info.verificationCode != null && info.verificationCode != localSas) {
                    if (shouldApply()) {
                        _coordinatorIdentityMismatch.value = true
                        _message.value = "Pairing verification code mismatch; aborting pairing"
                    }
                    return@withLock _state.value
                }
                val effectiveSas = localSas ?: info.verificationCode
                store.save(
                    WorkerCredentials(
                        nodeId = currentNodeId,
                        requestId = info.requestId,
                        claimToken = info.claimToken,
                        sessionId = null,
                        accessToken = null,
                        sessionExpiresAt = null,
                        pairingStatus = info.status,
                        coordinatorPublicKeySpkiB64 = savedPin?.publicKeySpkiB64,
                        coordinatorFingerprintSha256 = savedPin?.fingerprintSha256,
                    ),
                )
                profileUploadedForSessionId = null
                lastUploadedProfileDigest = null
                if (!shouldApply()) return@withLock _state.value
                _coordinatorIdentityMismatch.value = false
                _sessionExpiresAt.value = null
                _verificationCode.value = effectiveSas
                _coordinatorTrustRequired.value = false
                _pendingCoordinatorFingerprint.value = savedPin?.fingerprintSha256
                pendingCoordinatorPin = candidatePin
                _state.value = WorkerAuthState.PAIRING_PENDING
                _message.value = "Pairing requested; awaiting coordinator approval"
            }
            is AuthApiResult.Failure -> {
                if (shouldApply()) {
                    _message.value = sanitizeAuthMessage(result.error.message, emptyList())
                }
            }
        }
        _state.value
    }

    suspend fun syncWithCoordinator(shouldApply: () -> Boolean = { true }): WorkerAuthState =
        syncWithCoordinatorOutcome(shouldApply).state

    suspend fun syncWithCoordinatorOutcome(shouldApply: () -> Boolean = { true }): AuthSyncOutcome = mutex.withLock {
        val currentNodeId = store.getOrCreateNodeId()
        _nodeId.value = currentNodeId
        val creds = store.load()

        if (!creds.accessToken.isNullOrBlank()) {
            return@withLock syncAuthenticatedSessionLocked(creds, shouldApply)
        }
        if (!creds.requestId.isNullOrBlank() && !creds.claimToken.isNullOrBlank()) {
            val state = syncPendingPairingLocked(creds, shouldApply)
            return@withLock AuthSyncOutcome(state = state, sessionExpiresAt = _sessionExpiresAt.value)
        }
        if (shouldApply()) {
            _sessionExpiresAt.value = null
            _verificationCode.value = null
            _coordinatorTrustRequired.value = false
            _pendingCoordinatorFingerprint.value = null
            pendingCoordinatorPin = null
            _state.value = WorkerAuthState.UNPAIRED
            _message.value = "Not paired with coordinator"
        }
        AuthSyncOutcome(state = _state.value)
    }

    suspend fun trustAndPinCoordinator(shouldApply: () -> Boolean = { true }): AuthSyncOutcome = mutex.withLock {
        val creds = store.load()
        if (creds.accessToken.isNullOrBlank()) {
            if (shouldApply()) {
                _coordinatorTrustRequired.value = false
                _pendingCoordinatorFingerprint.value = null
                pendingCoordinatorPin = null
                _message.value = "No stored session available to pin"
            }
            return@withLock AuthSyncOutcome(state = _state.value)
        }
        val pin = pendingCoordinatorPin ?: when (val verified = verifyCoordinatorChallengeLocked(null, listOf(creds.accessToken, creds.claimToken))) {
            is ChallengeCheckResult.Verified -> verified.pin
            is ChallengeCheckResult.Failed -> {
                if (shouldApply()) {
                    _message.value = verified.message
                }
                return@withLock AuthSyncOutcome(state = _state.value, sessionExpiresAt = creds.sessionExpiresAt)
            }
        }
        val pinnedCreds = creds.copy(
            coordinatorPublicKeySpkiB64 = pin.publicKeySpkiB64,
            coordinatorFingerprintSha256 = pin.fingerprintSha256,
        )
        store.save(pinnedCreds)
        pendingCoordinatorPin = null
        verifiedChallengePin = pin
        if (shouldApply()) {
            _coordinatorIdentityMismatch.value = false
            _coordinatorTrustRequired.value = false
            _pendingCoordinatorFingerprint.value = null
        }
        syncAuthenticatedSessionLocked(pinnedCreds, shouldApply)
    }

    fun clearIdentityMismatchForRetry() {
        _coordinatorIdentityMismatch.value = false
    }

    suspend fun verifyCoordinatorIdentity(shouldApply: () -> Boolean = { true }): CoordinatorVerifyResult = mutex.withLock {
        if (!requireCoordinatorIdentityVerification) {
            return@withLock CoordinatorVerifyResult.Ok
        }
        val creds = store.load()
        val pinnedFingerprint = creds.coordinatorFingerprintSha256
        if (pinnedFingerprint == null) {
            return@withLock if (!creds.accessToken.isNullOrBlank()) {
                val outcome = handleLegacyUnpinnedSessionLocked(creds, shouldApply)
                if (outcome.transientRenewalFailure) {
                    CoordinatorVerifyResult.TransientError(_message.value ?: "Unable to verify coordinator identity")
                } else {
                    CoordinatorVerifyResult.TrustRequired(_message.value ?: "Verify coordinator fingerprint before connecting")
                }
            } else {
                CoordinatorVerifyResult.TrustRequired("Coordinator identity pin required")
            }
        }
        when (val check = verifyCoordinatorChallengeLocked(pinnedFingerprint, listOf(creds.accessToken, creds.claimToken))) {
            is ChallengeCheckResult.Verified -> {
                verifiedChallengePin = check.pin
                if (shouldApply()) {
                    _coordinatorIdentityMismatch.value = false
                }
                CoordinatorVerifyResult.Ok
            }
            is ChallengeCheckResult.Failed -> {
                if (check.transient) {
                    CoordinatorVerifyResult.TransientError(check.message, retryAfterSeconds = check.retryAfterSeconds)
                } else {
                    if (shouldApply()) {
                        _coordinatorIdentityMismatch.value = true
                        _state.value = WorkerAuthState.PAIRED
                        _message.value = check.message
                    }
                    CoordinatorVerifyResult.IdentityMismatch(check.message)
                }
            }
        }
    }

    suspend fun renewSessionNow(shouldApply: () -> Boolean = { true }): WorkerAuthState =
        renewSessionNowOutcome(shouldApply).state

    suspend fun renewSessionNowOutcome(shouldApply: () -> Boolean = { true }): AuthSyncOutcome = mutex.withLock {
        val creds = store.load()
        val accessToken = creds.accessToken
        if (accessToken.isNullOrBlank()) {
            if (shouldApply()) {
                if (_state.value != WorkerAuthState.SESSION_EXPIRED &&
                    _state.value != WorkerAuthState.ACCESS_REVOKED &&
                    _state.value != WorkerAuthState.PAIRING_REJECTED
                ) {
                    _state.value = WorkerAuthState.UNPAIRED
                }
                _sessionExpiresAt.value = null
                _message.value = "No active session to renew"
            }
            return@withLock AuthSyncOutcome(state = _state.value)
        }

        if (requireCoordinatorIdentityVerification) {
            val pinnedFingerprint = creds.coordinatorFingerprintSha256
            if (pinnedFingerprint == null) {
                return@withLock handleLegacyUnpinnedSessionLocked(creds, shouldApply)
            }
            when (val challenge = verifyCoordinatorChallengeLocked(pinnedFingerprint, listOf(accessToken, creds.claimToken))) {
                is ChallengeCheckResult.Verified -> verifiedChallengePin = challenge.pin
                is ChallengeCheckResult.Failed -> {
                    if (shouldApply()) {
                        _state.value = WorkerAuthState.PAIRED
                        _message.value = challenge.message
                    }
                    return@withLock AuthSyncOutcome(
                        state = _state.value,
                        sessionExpiresAt = creds.sessionExpiresAt,
                        transientRenewalFailure = challenge.transient,
                        retryAfterSeconds = challenge.retryAfterSeconds,
                    )
                }
            }
        }

        if (!shouldApply()) {
            return@withLock AuthSyncOutcome(state = _state.value, sessionExpiresAt = creds.sessionExpiresAt)
        }
        // Transition to AUTHENTICATING while rotation is in flight so WS never
        // tries to connect with the dying/revoked token mid-renewal.
        _state.value = WorkerAuthState.AUTHENTICATING
        _message.value = "Renewing session"

        val renewOutcome = performRenewalLocked(creds, accessToken, shouldApply)
        when {
            renewOutcome.grant != null -> {
                val grant = renewOutcome.grant
                AuthSyncOutcome(
                    state = if (shouldApply()) WorkerAuthState.AUTHENTICATED else _state.value,
                    activeAccessToken = grant.accessToken,
                    tokenRotated = true,
                    sessionExpiresAt = grant.expiresAt,
                )
            }
            renewOutcome.terminalFailure -> AuthSyncOutcome(
                state = _state.value,
                sessionExpiresAt = _sessionExpiresAt.value,
            )
            else -> {
                if (shouldApply()) {
                    _state.value = WorkerAuthState.PAIRED
                }
                AuthSyncOutcome(
                    state = _state.value,
                    activeAccessToken = accessToken,
                    sessionExpiresAt = creds.sessionExpiresAt,
                    transientRenewalFailure = true,
                    retryAfterSeconds = renewOutcome.retryAfterSeconds,
                )
            }
        }
    }

    suspend fun confirmSessionFromWebSocket() = mutex.withLock {
        val creds = store.load()
        if (creds.pendingRenewalKey != null || creds.pendingRenewalTokenHash != null) {
            store.save(
                creds.copy(
                    pendingRenewalKey = null,
                    pendingRenewalTokenHash = null,
                ),
            )
        }
    }

    suspend fun clearLocalPairing() = mutex.withLock {
        val currentNodeId = store.getOrCreateNodeId()
        store.clearPairing()
        store.clearSession()
        store.save(WorkerCredentials(nodeId = currentNodeId))
        profileUploadedForSessionId = null
        lastUploadedProfileDigest = null
        pendingCoordinatorPin = null
        verifiedChallengePin = null
        _nodeId.value = currentNodeId
        _sessionExpiresAt.value = null
        _verificationCode.value = null
        _coordinatorTrustRequired.value = false
        _coordinatorIdentityMismatch.value = false
        _pendingCoordinatorFingerprint.value = null
        backoffController.resetAll()
        _state.value = WorkerAuthState.UNPAIRED
        _message.value = "Local pairing cleared"
    }

    suspend fun onTransportDisconnected(shouldApply: () -> Boolean = { true }) = mutex.withLock {
        if (!shouldApply()) return@withLock
        verifiedChallengePin = null
        val creds = store.load()
        _nodeId.value = creds.nodeId
        when {
            !creds.accessToken.isNullOrBlank() -> {
                _state.value = WorkerAuthState.PAIRED
                _message.value = if (_coordinatorTrustRequired.value) {
                    "Disconnected; verify coordinator fingerprint after reconnect"
                } else {
                    "Disconnected; stored session preserved for reconnect"
                }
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

    private suspend fun handleLegacyUnpinnedSessionLocked(
        creds: WorkerCredentials,
        shouldApply: () -> Boolean,
    ): AuthSyncOutcome {
        when (val check = verifyCoordinatorChallengeLocked(null, listOf(creds.accessToken, creds.claimToken))) {
            is ChallengeCheckResult.Verified -> {
                pendingCoordinatorPin = check.pin
                if (shouldApply()) {
                    _pendingCoordinatorFingerprint.value = check.pin.fingerprintSha256
                    _coordinatorTrustRequired.value = true
                    _state.value = WorkerAuthState.PAIRED
                    _message.value = "Verify coordinator fingerprint and tap Trust & Pin Coordinator"
                }
                return AuthSyncOutcome(
                    state = _state.value,
                    sessionExpiresAt = creds.sessionExpiresAt,
                )
            }
            is ChallengeCheckResult.Failed -> {
                if (shouldApply()) {
                    _state.value = WorkerAuthState.PAIRED
                    _message.value = check.message
                }
                return AuthSyncOutcome(
                    state = _state.value,
                    sessionExpiresAt = creds.sessionExpiresAt,
                    transientRenewalFailure = check.transient,
                    retryAfterSeconds = check.retryAfterSeconds,
                )
            }
        }
    }

    private suspend fun syncAuthenticatedSessionLocked(
        creds: WorkerCredentials,
        shouldApply: () -> Boolean,
    ): AuthSyncOutcome {
        val initialToken = creds.accessToken ?: return AuthSyncOutcome(state = WorkerAuthState.UNPAIRED)
        if (!shouldApply()) {
            return AuthSyncOutcome(state = _state.value, sessionExpiresAt = creds.sessionExpiresAt)
        }

        if (requireCoordinatorIdentityVerification) {
            val pinnedFingerprint = creds.coordinatorFingerprintSha256
            if (pinnedFingerprint == null) {
                return handleLegacyUnpinnedSessionLocked(creds, shouldApply)
            }
            when (val check = verifyCoordinatorChallengeLocked(pinnedFingerprint, listOf(initialToken, creds.claimToken))) {
                is ChallengeCheckResult.Verified -> {
                    verifiedChallengePin = check.pin
                }
                is ChallengeCheckResult.Failed -> {
                    if (shouldApply()) {
                        _state.value = WorkerAuthState.PAIRED
                        _message.value = check.message
                    }
                    return AuthSyncOutcome(
                        state = _state.value,
                        sessionExpiresAt = creds.sessionExpiresAt,
                        transientRenewalFailure = check.transient,
                        retryAfterSeconds = check.retryAfterSeconds,
                    )
                }
            }
            if (!shouldApply()) {
                return AuthSyncOutcome(state = _state.value, sessionExpiresAt = creds.sessionExpiresAt)
            }
        }

        _state.value = WorkerAuthState.AUTHENTICATING
        _message.value = "Authenticating session"

        val verifyResult = client.verifySession(initialToken)
        val status = when (verifyResult) {
            is AuthApiResult.Success -> {
                backoffController.recordSuccess(AuthBackoffOps.SESSION_ME)
                verifyResult.value
            }
            is AuthApiResult.Failure -> {
                val transient = isTransientHttpStatus(verifyResult.error.statusCode)
                if (transient) {
                    backoffController.recordTransientFailure(
                        AuthBackoffOps.SESSION_ME,
                        retryAfterSeconds = verifyResult.error.retryAfterSeconds,
                    )
                }
                val state = handleSessionFailureLocked(
                    error = verifyResult.error,
                    secrets = listOf(initialToken, creds.claimToken),
                    shouldApply = shouldApply,
                )
                return AuthSyncOutcome(
                    state = state,
                    sessionExpiresAt = _sessionExpiresAt.value,
                    transientRenewalFailure = transient,
                    retryAfterSeconds = verifyResult.error.retryAfterSeconds,
                )
            }
        }

        if (status.nodeId != creds.nodeId) {
            clearSessionLocked("Session identity mismatch; pair again")
            if (shouldApply()) _state.value = WorkerAuthState.ACCESS_REVOKED
            return AuthSyncOutcome(state = _state.value)
        }

        var activeCreds = creds.copy(
            sessionId = status.sessionId,
            accessToken = initialToken,
            sessionExpiresAt = status.expiresAt,
            pendingRenewalKey = null,
            pendingRenewalTokenHash = null,
        )
        var activeToken = initialToken
        var activeSessionId = status.sessionId
        var activeExpiresAt = status.expiresAt

        store.save(activeCreds)
        if (!shouldApply()) {
            return AuthSyncOutcome(state = _state.value, activeAccessToken = activeToken, sessionExpiresAt = activeExpiresAt)
        }
        _sessionExpiresAt.value = activeExpiresAt

        if (isWithinRenewWindow(activeExpiresAt, renewThreshold, clock())) {
            val renewOutcome = performRenewalLocked(activeCreds, activeToken, shouldApply)
            when {
                renewOutcome.grant != null -> {
                    activeToken = renewOutcome.grant.accessToken
                    activeSessionId = renewOutcome.grant.sessionId
                    activeExpiresAt = renewOutcome.grant.expiresAt
                }
                renewOutcome.terminalFailure -> {
                    return AuthSyncOutcome(state = _state.value, sessionExpiresAt = _sessionExpiresAt.value)
                }
                else -> {
                    // Do NOT emit AUTHENTICATED with a dying token after a transient renewal failure.
                    if (shouldApply()) {
                        _state.value = WorkerAuthState.PAIRED
                    }
                    return AuthSyncOutcome(
                        state = _state.value,
                        activeAccessToken = activeToken,
                        sessionExpiresAt = activeExpiresAt,
                        transientRenewalFailure = true,
                        retryAfterSeconds = renewOutcome.retryAfterSeconds,
                    )
                }
            }
        }

        if (!shouldApply()) {
            return AuthSyncOutcome(
                state = _state.value,
                activeAccessToken = activeToken,
                tokenRotated = activeToken != initialToken,
                sessionExpiresAt = activeExpiresAt,
            )
        }

        // Emit AUTHENTICATED only after any needed renewal finishes so the
        // WebSocket manager never opens a socket with a dying session token.
        _state.value = WorkerAuthState.AUTHENTICATED
        _message.value = if (activeToken != initialToken) "Session renewed" else "Authenticated with coordinator"

        uploadProfileIfNeededLocked(creds.nodeId, activeSessionId, activeToken, creds.claimToken, shouldApply)
        if (_state.value == WorkerAuthState.SESSION_EXPIRED ||
            _state.value == WorkerAuthState.ACCESS_REVOKED
        ) {
            return AuthSyncOutcome(state = _state.value)
        }
        if (!shouldApply()) {
            return AuthSyncOutcome(
                state = _state.value,
                activeAccessToken = activeToken,
                tokenRotated = activeToken != initialToken,
                sessionExpiresAt = activeExpiresAt,
            )
        }

        val heartbeatResult = client.sendHeartbeat(creds.nodeId, activeToken, "available")
        when (heartbeatResult) {
            is AuthApiResult.Success -> backoffController.recordSuccess(AuthBackoffOps.HEARTBEAT)
            is AuthApiResult.Failure -> {
                if (isTerminalAuthFailure(heartbeatResult.error.code)) {
                    val state = handleSessionFailureLocked(heartbeatResult.error, listOf(activeToken, creds.claimToken), shouldApply)
                    return AuthSyncOutcome(state = state)
                }
                if (isTransientHttpStatus(heartbeatResult.error.statusCode)) {
                    backoffController.recordTransientFailure(
                        AuthBackoffOps.HEARTBEAT,
                        retryAfterSeconds = heartbeatResult.error.retryAfterSeconds,
                    )
                }
            }
        }

        return AuthSyncOutcome(
            state = _state.value,
            activeAccessToken = activeToken,
            tokenRotated = activeToken != initialToken,
            sessionExpiresAt = activeExpiresAt,
        )
    }

    private suspend fun syncPendingPairingLocked(
        creds: WorkerCredentials,
        shouldApply: () -> Boolean,
    ): WorkerAuthState {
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
                        if (shouldApply()) {
                            _verificationCode.value = null
                            _state.value = WorkerAuthState.UNPAIRED
                            _message.value = "Pairing request expired"
                        }
                    }
                    error.code == "pairing_request_not_found" ||
                        error.code == "invalid_pairing_credential" -> {
                        store.clearPairing()
                        if (shouldApply()) {
                            _verificationCode.value = null
                            _state.value = WorkerAuthState.UNPAIRED
                            _message.value = sanitizeAuthMessage(error.message, listOf(claimToken))
                        }
                    }
                    else -> {
                        if (shouldApply()) {
                            _message.value = sanitizeAuthMessage(error.message, listOf(claimToken))
                        }
                    }
                }
                return _state.value
            }
        }

        val statusPin = extractValidatedPin(
            statusInfo.coordinatorPublicKeySpkiB64,
            statusInfo.coordinatorFingerprintSha256,
        ) ?: pendingCoordinatorPin ?: creds.coordinatorPinOrNull()

        if (creds.coordinatorFingerprintSha256 != null &&
            statusPin != null &&
            statusPin.fingerprintSha256 != creds.coordinatorFingerprintSha256
        ) {
            if (shouldApply()) {
                _coordinatorIdentityMismatch.value = true
                _message.value = "Coordinator identity mismatch during pairing"
            }
            return _state.value
        }

        val localSas = statusPin?.let {
            derivePairingVerificationCode(
                requestId = requestId,
                nodeId = creds.nodeId,
                coordinatorFingerprintSha256 = it.fingerprintSha256,
                tokenHashHex = sha256Hex(claimToken),
            )
        }
        if (localSas != null && statusInfo.verificationCode != null && statusInfo.verificationCode != localSas) {
            if (shouldApply()) {
                _coordinatorIdentityMismatch.value = true
                _message.value = "Pairing verification code mismatch; aborting claim"
            }
            return _state.value
        }
        val effectiveSas = localSas ?: statusInfo.verificationCode
        if (shouldApply()) {
            if (effectiveSas != null) _verificationCode.value = effectiveSas
            _pendingCoordinatorFingerprint.value = statusPin?.fingerprintSha256
        }

        when (statusInfo.status) {
            "pending" -> {
                store.save(
                    creds.copy(
                        pairingStatus = "pending",
                        coordinatorPublicKeySpkiB64 = statusPin?.publicKeySpkiB64 ?: creds.coordinatorPublicKeySpkiB64,
                        coordinatorFingerprintSha256 = statusPin?.fingerprintSha256 ?: creds.coordinatorFingerprintSha256,
                    ),
                )
                if (shouldApply()) {
                    _state.value = WorkerAuthState.PAIRING_PENDING
                    _message.value = "Awaiting coordinator approval"
                }
            }
            "approved" -> {
                val updatedCreds = creds.copy(
                    pairingStatus = "approved",
                    coordinatorPublicKeySpkiB64 = statusPin?.publicKeySpkiB64 ?: creds.coordinatorPublicKeySpkiB64,
                    coordinatorFingerprintSha256 = statusPin?.fingerprintSha256 ?: creds.coordinatorFingerprintSha256,
                )
                store.save(updatedCreds)
                if (shouldApply()) {
                    _state.value = WorkerAuthState.PAIRED
                    _message.value = "Pairing approved; claiming session"
                }
                if (shouldApply()) {
                    claimApprovedPairingLocked(creds.nodeId, requestId, claimToken, statusPin, shouldApply)
                }
            }
            "rejected" -> {
                store.clearPairing()
                if (shouldApply()) {
                    _verificationCode.value = null
                    _state.value = WorkerAuthState.PAIRING_REJECTED
                    _message.value = "Pairing request was rejected by coordinator"
                }
            }
            "expired" -> {
                store.clearPairing()
                if (shouldApply()) {
                    _verificationCode.value = null
                    _state.value = WorkerAuthState.UNPAIRED
                    _message.value = "Pairing request expired"
                }
            }
            "claimed" -> {
                store.clearPairing()
                if (shouldApply()) {
                    _verificationCode.value = null
                    _state.value = WorkerAuthState.UNPAIRED
                    _message.value = "Pairing request was already claimed"
                }
            }
            else -> {
                if (shouldApply()) _message.value = "Unknown pairing status"
            }
        }
        return _state.value
    }

    private suspend fun claimApprovedPairingLocked(
        nodeId: String,
        requestId: String,
        claimToken: String,
        candidatePin: CoordinatorPin?,
        shouldApply: () -> Boolean,
    ) {
        var resolvedPin = candidatePin
        if (requireCoordinatorIdentityVerification) {
            when (val check = verifyCoordinatorChallengeLocked(candidatePin?.fingerprintSha256, listOf(claimToken))) {
                is ChallengeCheckResult.Verified -> {
                    resolvedPin = check.pin
                    verifiedChallengePin = check.pin
                }
                is ChallengeCheckResult.Failed -> {
                    if (shouldApply()) {
                        _state.value = WorkerAuthState.PAIRED
                        _message.value = check.message
                    }
                    return
                }
            }
        }

        val claimResult = client.claimPairing(requestId, nodeId, claimToken)
        when (claimResult) {
            is AuthApiResult.Success -> {
                val grant = claimResult.value
                // Delete claimToken and requestId immediately once the session token is issued.
                // Persist synchronously via .commit() and pin the verified coordinator key.
                store.save(
                    WorkerCredentials(
                        nodeId = nodeId,
                        requestId = null,
                        claimToken = null,
                        sessionId = grant.sessionId,
                        accessToken = grant.accessToken,
                        sessionExpiresAt = grant.expiresAt,
                        pairingStatus = null,
                        coordinatorPublicKeySpkiB64 = resolvedPin?.publicKeySpkiB64,
                        coordinatorFingerprintSha256 = resolvedPin?.fingerprintSha256,
                    ),
                )
                profileUploadedForSessionId = null
                lastUploadedProfileDigest = null
                pendingCoordinatorPin = null
                if (!shouldApply()) return
                _verificationCode.value = null
                _coordinatorTrustRequired.value = false
                _pendingCoordinatorFingerprint.value = null
                _sessionExpiresAt.value = grant.expiresAt
                _state.value = WorkerAuthState.AUTHENTICATED
                _message.value = "Paired and authenticated"
                uploadProfileIfNeededLocked(nodeId, grant.sessionId, grant.accessToken, claimToken, shouldApply)
            }
            is AuthApiResult.Failure -> {
                val error = claimResult.error
                when {
                    error.code == "pairing_credential_expired" || error.statusCode == 410 -> {
                        store.clearPairing()
                        if (shouldApply()) {
                            _verificationCode.value = null
                            _state.value = WorkerAuthState.UNPAIRED
                            _message.value = "Pairing request expired"
                        }
                    }
                    error.code == "pairing_claim_replayed" -> {
                        store.clearPairing()
                        if (shouldApply()) {
                            _verificationCode.value = null
                            _state.value = WorkerAuthState.UNPAIRED
                            _message.value = "Pairing request was already claimed"
                        }
                    }
                    error.code == "invalid_pairing_credential" -> {
                        store.clearPairing()
                        if (shouldApply()) {
                            _verificationCode.value = null
                            _state.value = WorkerAuthState.UNPAIRED
                            _message.value = "Pairing credential is invalid"
                        }
                    }
                    else -> {
                        if (shouldApply()) {
                            _message.value = sanitizeAuthMessage(error.message, listOf(claimToken))
                        }
                    }
                }
            }
        }
    }

    private data class RenewalOutcome(
        val grant: SessionGrant? = null,
        val terminalFailure: Boolean = false,
        val retryAfterSeconds: Long? = null,
    )

    private suspend fun performRenewalLocked(
        creds: WorkerCredentials,
        accessToken: String,
        shouldApply: () -> Boolean,
    ): RenewalOutcome {
        val currentTokenHash = sha256Hex(accessToken)
        val renewalKey = if (!creds.pendingRenewalKey.isNullOrBlank() &&
            creds.pendingRenewalTokenHash == currentTokenHash
        ) {
            creds.pendingRenewalKey
        } else {
            val freshKey = idempotencyKeyGenerator()
            store.save(
                creds.copy(
                    accessToken = accessToken,
                    pendingRenewalKey = freshKey,
                    pendingRenewalTokenHash = currentTokenHash,
                ),
            )
            freshKey
        }

        val renewResult = client.renewSession(accessToken, idempotencyKey = renewalKey)
        return when (renewResult) {
            is AuthApiResult.Success -> {
                backoffController.recordSuccess(AuthBackoffOps.RENEW)
                val grant = renewResult.value
                if (grant.nodeId != creds.nodeId) {
                    clearSessionLocked("Session identity mismatch; pair again")
                    if (shouldApply()) _state.value = WorkerAuthState.ACCESS_REVOKED
                    return RenewalOutcome(terminalFailure = true)
                }
                // Always persist the rotated session grant even if shouldApply() turned false
                // while the response was in flight, so the new token is never lost.
                val newTokenHash = sha256Hex(grant.accessToken)
                store.save(
                    WorkerCredentials(
                        nodeId = creds.nodeId,
                        requestId = null,
                        claimToken = null,
                        sessionId = grant.sessionId,
                        accessToken = grant.accessToken,
                        sessionExpiresAt = grant.expiresAt,
                        pairingStatus = null,
                        coordinatorPublicKeySpkiB64 = creds.coordinatorPublicKeySpkiB64,
                        coordinatorFingerprintSha256 = creds.coordinatorFingerprintSha256,
                        pendingRenewalKey = renewalKey,
                        pendingRenewalTokenHash = newTokenHash,
                    ),
                )
                if (shouldApply()) {
                    _sessionExpiresAt.value = grant.expiresAt
                    _state.value = WorkerAuthState.AUTHENTICATED
                    _message.value = "Session renewed"
                }
                RenewalOutcome(grant = grant)
            }
            is AuthApiResult.Failure -> {
                val error = renewResult.error
                if (isTerminalAuthFailure(error.code)) {
                    handleSessionFailureLocked(error, listOf(accessToken, creds.claimToken), shouldApply)
                    RenewalOutcome(terminalFailure = true)
                } else {
                    if (isTransientHttpStatus(error.statusCode)) {
                        backoffController.recordTransientFailure(
                            AuthBackoffOps.RENEW,
                            retryAfterSeconds = error.retryAfterSeconds,
                        )
                    }
                    if (shouldApply()) {
                        _message.value = sanitizeAuthMessage(error.message, listOf(accessToken, creds.claimToken))
                    }
                    // Preserve pendingRenewalKey + pendingRenewalTokenHash for idempotent retry.
                    RenewalOutcome(
                        grant = null,
                        terminalFailure = false,
                        retryAfterSeconds = error.retryAfterSeconds,
                    )
                }
            }
        }
    }

    private sealed class ChallengeCheckResult {
        data class Verified(val pin: CoordinatorPin) : ChallengeCheckResult()
        data class Failed(
            val message: String,
            val transient: Boolean,
            val retryAfterSeconds: Long? = null,
        ) : ChallengeCheckResult()
    }

    private suspend fun verifyCoordinatorChallengeLocked(
        pinnedFingerprintSha256: String?,
        secrets: List<String?>,
    ): ChallengeCheckResult {
        val nonce = challengeNonceGenerator()
        val result = client.requestAuthChallenge(nonce)
        val challenge = when (result) {
            is AuthApiResult.Success -> {
                backoffController.recordSuccess(AuthBackoffOps.CHALLENGE)
                result.value
            }
            is AuthApiResult.Failure -> {
                val err = result.error
                return if (err.statusCode == 404 || err.statusCode == 405) {
                    ChallengeCheckResult.Failed(
                        message = "Coordinator does not support identity verification",
                        transient = false,
                    )
                } else {
                    val transient = isTransientHttpStatus(err.statusCode)
                    if (transient) {
                        backoffController.recordTransientFailure(
                            AuthBackoffOps.CHALLENGE,
                            retryAfterSeconds = err.retryAfterSeconds,
                        )
                    }
                    ChallengeCheckResult.Failed(
                        message = sanitizeAuthMessage(
                            err.message.ifBlank { "Unable to verify coordinator identity" },
                            secrets,
                        ),
                        transient = transient,
                        retryAfterSeconds = err.retryAfterSeconds,
                    )
                }
            }
        }
        return when (
            val verification = CoordinatorIdentityVerifier.verifyChallengeResponse(
                challenge = challenge,
                expectedNonce = nonce,
                expectedCoordinatorId = expectedCoordinatorId,
                pinnedFingerprintSha256 = pinnedFingerprintSha256,
                now = clock(),
            )
        ) {
            is IdentityVerificationResult.Verified -> {
                _coordinatorIdentityMismatch.value = false
                ChallengeCheckResult.Verified(verification.pin)
            }
            is IdentityVerificationResult.Rejected -> {
                val isHardIdentityFailure = verification.code == "coordinator_identity_mismatch" ||
                    verification.code == "coordinator_fingerprint_mismatch" ||
                    verification.code == "invalid_challenge_signature" ||
                    verification.code == "invalid_coordinator_public_key" ||
                    verification.code == "invalid_coordinator_fingerprint"
                if (isHardIdentityFailure) {
                    _coordinatorIdentityMismatch.value = true
                }
                val msg = if (verification.code == "coordinator_identity_mismatch") {
                    "Coordinator identity mismatch; refusing to send credentials"
                } else {
                    verification.message
                }
                ChallengeCheckResult.Failed(message = msg, transient = false)
            }
        }
    }

    private suspend fun uploadProfileIfNeededLocked(
        nodeId: String,
        sessionId: String,
        accessToken: String,
        claimToken: String?,
        shouldApply: () -> Boolean,
    ) {
        if (profileUploadedForSessionId == sessionId) return
        val profileJson = capabilityProfileProvider() ?: return
        val digest = sha256Hex(profileJson.toString())
        if (lastUploadedProfileDigest == digest) {
            profileUploadedForSessionId = sessionId
            return
        }
        val result = client.uploadProfile(nodeId, accessToken, profileJson)
        when (result) {
            is AuthApiResult.Success -> {
                backoffController.recordSuccess(AuthBackoffOps.PROFILE)
                profileUploadedForSessionId = sessionId
                lastUploadedProfileDigest = digest
            }
            is AuthApiResult.Failure -> {
                if (isTerminalAuthFailure(result.error.code)) {
                    handleSessionFailureLocked(result.error, listOf(accessToken, claimToken), shouldApply)
                } else if (isTransientHttpStatus(result.error.statusCode)) {
                    backoffController.recordTransientFailure(
                        AuthBackoffOps.PROFILE,
                        retryAfterSeconds = result.error.retryAfterSeconds,
                    )
                }
            }
        }
    }

    private fun handleSessionFailureLocked(
        error: AuthApiError,
        secrets: List<String?>,
        shouldApply: () -> Boolean,
    ): WorkerAuthState {
        return when (error.code) {
            "session_expired" -> {
                clearSessionLocked("Session expired; pair again")
                if (shouldApply()) _state.value = WorkerAuthState.SESSION_EXPIRED
                _state.value
            }
            "session_revoked", "access_revoked", "invalid_authentication" -> {
                clearSessionLocked("Session access revoked; pair again")
                if (shouldApply()) _state.value = WorkerAuthState.ACCESS_REVOKED
                _state.value
            }
            else -> {
                if (shouldApply()) {
                    _state.value = WorkerAuthState.PAIRED
                    _message.value = sanitizeAuthMessage(
                        error.message.ifBlank { "Unable to reach coordinator" },
                        secrets,
                    )
                }
                _state.value
            }
        }
    }

    private fun clearSessionLocked(reason: String) {
        store.clearSession()
        profileUploadedForSessionId = null
        lastUploadedProfileDigest = null
        _sessionExpiresAt.value = null
        _message.value = reason
    }

    private fun extractValidatedPin(spkiB64: String?, fingerprint: String?): CoordinatorPin? {
        if (spkiB64.isNullOrBlank() || fingerprint.isNullOrBlank()) return null
        return validateSpkiPublicKeyAndFingerprint(spkiB64, fingerprint)
    }

    private fun WorkerCredentials.coordinatorPinOrNull(): CoordinatorPin? =
        extractValidatedPin(coordinatorPublicKeySpkiB64, coordinatorFingerprintSha256)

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
