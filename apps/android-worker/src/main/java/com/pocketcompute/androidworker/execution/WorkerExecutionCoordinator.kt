package com.pocketcompute.androidworker.execution

import com.pocketcompute.androidworker.auth.AuthBackoffOps
import com.pocketcompute.androidworker.auth.CoordinatorVerifyResult
import com.pocketcompute.androidworker.auth.OperationBackoffController
import com.pocketcompute.androidworker.auth.isTransientHttpStatus
import java.io.IOException
import java.util.concurrent.atomic.AtomicBoolean
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull

enum class WorkerExecutionState {
    IDLE,
    PAUSED,
    RUNNING,
    COMPLETED,
    FAILED,
    CANCELLED,
}

class WorkerExecutionCoordinator(
    private val client: WorkerWorkloadClient,
    private val registry: AndroidHandlerRegistry = AndroidHandlerRegistry.defaultRegistry(),
    private val nodeIdProvider: () -> String,
    private val accessTokenProvider: () -> String?,
    private val canExecute: () -> Boolean,
    private val verifyCoordinator: suspend () -> CoordinatorVerifyResult,
    private val pollIntervalMillis: Long = 3_000L,
    internal val clockMillis: () -> Long = { System.nanoTime() / 1_000_000L },
    private val backoffController: OperationBackoffController = OperationBackoffController(clockMillis = clockMillis),
    private val delayFn: suspend (Long) -> Unit = { delay(it) },
) {
    private val lock = Any()
    private var loopJob: Job? = null
    private var activeAttemptId: String? = null
    private val activeCancelled = AtomicBoolean(false)
    private var handlersRegisteredForNode: String? = null
    private var lastVerifiedAtMillis: Long? = null
    private val verifyCacheMillis: Long = 30_000L
    private val wakeChannel = Channel<Unit>(Channel.CONFLATED)
    @Volatile private var transientThrottleMessageActive: Boolean = false

    private val _executionEnabled = MutableStateFlow(true)
    private val _state = MutableStateFlow(WorkerExecutionState.IDLE)
    private val _activeTaskId = MutableStateFlow<String?>(null)
    private val _activeUnitId = MutableStateFlow<String?>(null)
    private val _progressPercent = MutableStateFlow(0)
    private val _completedUnits = MutableStateFlow(0)
    private val _failedUnits = MutableStateFlow(0)
    private val _lastResultSha256 = MutableStateFlow<String?>(null)
    private val _message = MutableStateFlow<String?>(READY_MESSAGE)

    val executionEnabled: StateFlow<Boolean> = _executionEnabled.asStateFlow()
    val state: StateFlow<WorkerExecutionState> = _state.asStateFlow()
    val activeTaskId: StateFlow<String?> = _activeTaskId.asStateFlow()
    val activeUnitId: StateFlow<String?> = _activeUnitId.asStateFlow()
    val progressPercent: StateFlow<Int> = _progressPercent.asStateFlow()
    val completedUnits: StateFlow<Int> = _completedUnits.asStateFlow()
    val failedUnits: StateFlow<Int> = _failedUnits.asStateFlow()
    val lastResultSha256: StateFlow<String?> = _lastResultSha256.asStateFlow()
    val message: StateFlow<String?> = _message.asStateFlow()

    val supportedHandlerLabel: String
        get() = registry.refs().joinToString(", ") { "${it.handlerId}@${it.handlerVersion}" }

    fun start(scope: CoroutineScope) {
        synchronized(lock) {
            if (loopJob?.isActive == true) {
                wakeChannel.trySend(Unit)
                return
            }
            if (!_executionEnabled.value) {
                _state.value = WorkerExecutionState.PAUSED
                return
            }
            loopJob = scope.launch(Dispatchers.IO) {
                runLoop()
            }
        }
    }

    fun stop() {
        val jobToCancel: Job?
        synchronized(lock) {
            jobToCancel = loopJob
            loopJob = null
            activeCancelled.set(true)
            activeAttemptId = null
            handlersRegisteredForNode = null
            lastVerifiedAtMillis = null
        }
        jobToCancel?.cancel()
        _activeTaskId.value = null
        _activeUnitId.value = null
        _progressPercent.value = 0
        if (!_executionEnabled.value) {
            _state.value = WorkerExecutionState.PAUSED
        } else {
            _state.value = WorkerExecutionState.IDLE
        }
    }

    fun setExecutionEnabled(enabled: Boolean, scope: CoroutineScope) {
        _executionEnabled.value = enabled
        if (!enabled) {
            setStatusMessage("Execution paused by user")
            activeCancelled.set(true)
            stop()
        } else {
            setStatusMessage(READY_MESSAGE)
            _state.value = WorkerExecutionState.IDLE
            if (canExecute()) {
                start(scope)
                wakeChannel.trySend(Unit)
            }
        }
    }

    fun onWorkAvailable() {
        if (_executionEnabled.value && canExecute()) {
            wakeChannel.trySend(Unit)
        }
    }

    fun onWorkCancelled(attemptId: String?) {
        synchronized(lock) {
            if (attemptId == null || activeAttemptId == attemptId) {
                activeCancelled.set(true)
                setStatusMessage("Work unit cancelled by coordinator")
            }
        }
    }

    fun cancelCurrentWork() {
        synchronized(lock) {
            if (activeAttemptId != null) {
                activeCancelled.set(true)
                setStatusMessage("Cancelling active work unit")
            }
        }
    }

    private suspend fun ensureCoordinatorVerified(force: Boolean = false): CoordinatorVerifyResult {
        val nowMs = clockMillis()
        val last = synchronized(lock) { lastVerifiedAtMillis }
        if (!force && last != null && nowMs - last in 0 until verifyCacheMillis) {
            return CoordinatorVerifyResult.Ok
        }
        val verify = verifyCoordinator()
        synchronized(lock) {
            lastVerifiedAtMillis = if (verify is CoordinatorVerifyResult.Ok) nowMs else null
        }
        if (verify is CoordinatorVerifyResult.Ok) {
            backoffController.recordSuccess(AuthBackoffOps.CHALLENGE)
        }
        return verify
    }

    private suspend fun runLoop() {
        while (currentCoroutineContext().isActive) {
            if (!_executionEnabled.value) {
                _state.value = WorkerExecutionState.PAUSED
                return
            }
            if (!canExecute()) {
                _state.value = WorkerExecutionState.IDLE
                return
            }
            val token = accessTokenProvider()
            if (token.isNullOrBlank()) {
                return
            }
            val nodeId = nodeIdProvider()

            val didWork = try {
                val challengeWait = backoffController.remainingDelayMillis(AuthBackoffOps.CHALLENGE, clockMillis())
                if (challengeWait > 0L) {
                    delayFn(challengeWait)
                    continue
                }
                val verify = ensureCoordinatorVerified()
                if (verify !is CoordinatorVerifyResult.Ok) {
                    if (verify is CoordinatorVerifyResult.IdentityMismatch ||
                        verify is CoordinatorVerifyResult.TrustRequired
                    ) {
                        setStatusMessage("Coordinator identity unverified; refusing workload requests")
                        return
                    }
                    val waitMs = backoffController
                        .remainingDelayMillis(AuthBackoffOps.CHALLENGE, clockMillis())
                        .takeIf { it > 0L }
                        ?: backoffController.recordTransientFailure(
                            AuthBackoffOps.CHALLENGE,
                            retryAfterSeconds = (verify as? CoordinatorVerifyResult.TransientError)?.retryAfterSeconds,
                            nowMillis = clockMillis(),
                        )
                    delayFn(waitMs)
                    continue
                }
                if (handlersRegisteredForNode != nodeId) {
                    val handlersWait = backoffController.remainingDelayMillis(OP_HANDLERS, clockMillis())
                    if (handlersWait > 0L) {
                        delayFn(handlersWait)
                        continue
                    }
                    try {
                        client.registerHandlers(nodeId, token, registry.refs())
                        backoffController.recordSuccess(OP_HANDLERS)
                        handlersRegisteredForNode = nodeId
                    } catch (exc: WorkloadApiException) {
                        synchronized(lock) { lastVerifiedAtMillis = null }
                        if (exc.httpStatus == 401 || exc.httpStatus == 403) {
                            setStatusMessage("Workload auth rejected (HTTP ${exc.httpStatus})")
                            return
                        }
                        if (isTransientHttpStatus(exc.httpStatus)) {
                            val waitMs = backoffController.recordTransientFailure(
                                OP_HANDLERS,
                                retryAfterSeconds = exc.retryAfterSeconds,
                                nowMillis = clockMillis(),
                            )
                            setTransientMessage(exc.message?.take(160) ?: "Handler registration throttled")
                            delayFn(waitMs)
                            continue
                        }
                        throw exc
                    }
                }
                val claimWait = backoffController.remainingDelayMillis(OP_CLAIM, clockMillis())
                if (claimWait > 0L) {
                    delayFn(claimWait)
                    continue
                }
                executeOneTurn(token)
            } catch (exc: CancellationException) {
                throw exc
            } catch (exc: WorkloadApiException) {
                synchronized(lock) { lastVerifiedAtMillis = null }
                if (exc.httpStatus == 401 || exc.httpStatus == 403) {
                    setStatusMessage("Workload auth rejected (HTTP ${exc.httpStatus})")
                    return
                }
                if (isTransientHttpStatus(exc.httpStatus)) {
                    val waitMs = backoffController.recordTransientFailure(
                        OP_CLAIM,
                        retryAfterSeconds = exc.retryAfterSeconds,
                        nowMillis = clockMillis(),
                    )
                    setTransientMessage(exc.message?.take(160) ?: "Workload request throttled")
                    delayFn(waitMs)
                    continue
                }
                setStatusMessage(exc.message?.take(160) ?: "Workload request failed")
                false
            } catch (exc: Exception) {
                synchronized(lock) { lastVerifiedAtMillis = null }
                setStatusMessage(exc.message?.take(160) ?: "Workload error")
                false
            }

            if (!didWork) {
                withTimeoutOrNull(pollIntervalMillis) {
                    wakeChannel.receive()
                }
            }
        }
    }

    private suspend fun executeOneTurn(token: String): Boolean {
        val assignment = client.claimNextWork(token, registry.refs(), workerRoleTag = "android")
        backoffController.recordSuccess(OP_CLAIM)
        clearStaleTransientMessage()
        if (assignment == null) return false

        synchronized(lock) {
            activeAttemptId = assignment.attemptId
            activeCancelled.set(false)
        }
        _activeTaskId.value = assignment.taskId
        _activeUnitId.value = assignment.workUnitId
        _progressPercent.value = 0
        _state.value = WorkerExecutionState.RUNNING
        setStatusMessage("Running ${assignment.handlerId} (tile #${assignment.payload.optInt("tile_index", 0)})")

        val startMs = clockMillis()
        val cancelByTimeout = AtomicBoolean(false)
        val timeoutMillis = (assignment.timeoutSeconds.coerceAtLeast(1) * 1000L)
        var lastSentPct = -1

        try {
            if (!registry.supports(assignment.handlerId, assignment.handlerVersion)) {
                reportFailure(
                    token = token,
                    assignment = assignment,
                    errorCode = "unknown_handler",
                    errorMessage = "Unsupported handler ${assignment.handlerId}@${assignment.handlerVersion}",
                    durationMs = clockMillis() - startMs,
                )
                return true
            }
            val handler = registry.get(assignment.handlerId, assignment.handlerVersion)
            val result = withContext(Dispatchers.Default) {
                withTimeoutOrNull(timeoutMillis) {
                    handler.execute(
                        payload = assignment.payload,
                        isCancelled = { activeCancelled.get() || !_executionEnabled.value },
                        onProgress = { pct ->
                            _progressPercent.value = pct
                            if (pct == 100 || pct - lastSentPct >= 25) {
                                lastSentPct = pct
                            }
                        },
                    )
                }
            }
            if (result == null) {
                cancelByTimeout.set(true)
                reportFailure(
                    token = token,
                    assignment = assignment,
                    errorCode = "execution_timeout",
                    errorMessage = "Work unit exceeded timeout of ${assignment.timeoutSeconds}s",
                    durationMs = clockMillis() - startMs,
                )
                return true
            }
            // Check coordinator cancellation state before submitting completed result.
            val progressCheck = try {
                val prog = client.reportProgress(token, assignment.taskId, assignment.workUnitId, assignment.attemptId, 100)
                backoffController.recordSuccess(OP_PROGRESS)
                prog
            } catch (exc: CancellationException) {
                throw exc
            } catch (exc: WorkloadApiException) {
                synchronized(lock) { lastVerifiedAtMillis = null }
                if (isTransientHttpStatus(exc.httpStatus)) {
                    backoffController.recordTransientFailure(
                        OP_PROGRESS,
                        retryAfterSeconds = exc.retryAfterSeconds,
                        nowMillis = clockMillis(),
                    )
                }
                null
            } catch (_: Exception) {
                synchronized(lock) { lastVerifiedAtMillis = null }
                null
            }
            if (activeCancelled.get() || progressCheck?.cancelled == true) {
                _state.value = WorkerExecutionState.CANCELLED
                setStatusMessage("Work unit cancelled")
                return true
            }

            val durationMs = (clockMillis() - startMs).coerceAtLeast(0L)
            val resultDeadlineMs = assignment.resultRetryDeadlineMillis(
                fallbackDeadlineMillis = startMs + timeoutMillis,
                claimedAtLocalMillis = startMs,
            )
            val submit = submitCompletedResultWithRetry(
                token = token,
                assignment = assignment,
                output = result.outputJson,
                outputSha256 = result.outputSha256,
                durationMs = durationMs,
                deadlineMs = resultDeadlineMs,
            ) ?: return false
            if (submit.accepted || (submit.message == "duplicate_result" && submit.unitStatus == "COMPLETED")) {
                _completedUnits.value = _completedUnits.value + 1
                _lastResultSha256.value = submit.resultSha256 ?: result.outputSha256
                _progressPercent.value = 100
                _state.value = WorkerExecutionState.COMPLETED
                setStatusMessage(
                    if (submit.accepted) {
                        "Completed tile (${durationMs}ms)"
                    } else {
                        "Completed tile (already delivered)"
                    },
                )
            } else {
                setStatusMessage("Result rejected: ${submit.message}")
                _state.value = WorkerExecutionState.IDLE
            }
            return true
        } catch (exc: CancellationException) {
            if (activeCancelled.get() && currentCoroutineContext().isActive && !cancelByTimeout.get()) {
                _state.value = WorkerExecutionState.CANCELLED
                setStatusMessage("Work unit cancelled")
                runCatching {
                    reportFailure(
                        token = token,
                        assignment = assignment,
                        errorCode = "task_cancelled",
                        errorMessage = "Execution cancelled on Android worker",
                        durationMs = clockMillis() - startMs,
                    )
                }
                return true
            }
            throw exc
        } catch (exc: HandlerValidationException) {
            reportFailure(
                token = token,
                assignment = assignment,
                errorCode = "invalid_payload",
                errorMessage = exc.message ?: "Invalid tile payload",
                durationMs = clockMillis() - startMs,
            )
            return true
        } catch (exc: WorkloadApiException) {
            throw exc
        } catch (exc: Exception) {
            reportFailure(
                token = token,
                assignment = assignment,
                errorCode = "execution_failed",
                errorMessage = exc.message?.take(200) ?: "Android execution failed",
                durationMs = clockMillis() - startMs,
            )
            return true
        } finally {
            var isCurrentOwner = false
            synchronized(lock) {
                if (activeAttemptId == assignment.attemptId) {
                    activeAttemptId = null
                    isCurrentOwner = true
                }
            }
            if (isCurrentOwner) {
                _activeTaskId.value = null
                _activeUnitId.value = null
            }
        }
    }

    private suspend fun submitCompletedResultWithRetry(
        token: String,
        assignment: WorkAssignmentDto,
        output: org.json.JSONObject,
        outputSha256: String,
        durationMs: Long,
        deadlineMs: Long,
    ): WorkResultDto? {
        while (currentCoroutineContext().isActive &&
            !activeCancelled.get() &&
            _executionEnabled.value &&
            canExecute()
        ) {
            val nowMs = clockMillis()
            if (nowMs >= deadlineMs) {
                setStatusMessage("Result retry window expired")
                return null
            }
            val challengeWait = backoffController.remainingDelayMillis(AuthBackoffOps.CHALLENGE, nowMs)
            if (challengeWait > 0L) {
                if (nowMs + challengeWait >= deadlineMs) {
                    setStatusMessage("Result retry window expired before verification")
                    return null
                }
                delayFn(challengeWait)
                if (clockMillis() >= deadlineMs) {
                    setStatusMessage("Result retry window expired after wait")
                    return null
                }
                continue
            }
            val verifyBeforeSubmit = ensureCoordinatorVerified()
            if (verifyBeforeSubmit !is CoordinatorVerifyResult.Ok) {
                if (verifyBeforeSubmit is CoordinatorVerifyResult.IdentityMismatch ||
                    verifyBeforeSubmit is CoordinatorVerifyResult.TrustRequired
                ) {
                    setStatusMessage("Coordinator unverified before result submit")
                    return null
                }
                val retryAfter = (verifyBeforeSubmit as? CoordinatorVerifyResult.TransientError)?.retryAfterSeconds
                val waitNow = clockMillis()
                val waitMs = backoffController
                    .remainingDelayMillis(AuthBackoffOps.CHALLENGE, waitNow)
                    .takeIf { it > 0L }
                    ?: backoffController.recordTransientFailure(AuthBackoffOps.CHALLENGE, retryAfter, waitNow)
                if (waitNow + waitMs >= deadlineMs) {
                    setStatusMessage("Result retry window expired during verification")
                    return null
                }
                setTransientMessage("Coordinator verification throttled; retrying result submit")
                delayFn(waitMs)
                if (clockMillis() >= deadlineMs) {
                    setStatusMessage("Result retry window expired after verification wait")
                    return null
                }
                continue
            }

            val resultWaitNow = clockMillis()
            if (resultWaitNow >= deadlineMs) {
                setStatusMessage("Result retry window expired before submit")
                return null
            }
            val resultWait = backoffController.remainingDelayMillis(OP_RESULT, resultWaitNow)
            if (resultWait > 0L) {
                if (resultWaitNow + resultWait >= deadlineMs) {
                    setStatusMessage("Result retry window expired while throttled")
                    return null
                }
                delayFn(resultWait)
                if (clockMillis() >= deadlineMs) {
                    setStatusMessage("Result retry window expired after throttle wait")
                    return null
                }
                continue
            }

            try {
                val submit = client.submitResult(
                    accessToken = token,
                    taskId = assignment.taskId,
                    workUnitId = assignment.workUnitId,
                    attemptId = assignment.attemptId,
                    handlerId = assignment.handlerId,
                    handlerVersion = assignment.handlerVersion,
                    succeeded = true,
                    output = output,
                    outputSha256 = outputSha256,
                    errorCode = null,
                    errorMessage = null,
                    durationMs = durationMs,
                )
                backoffController.recordSuccess(OP_RESULT)
                return submit
            } catch (exc: CancellationException) {
                throw exc
            } catch (exc: WorkloadApiException) {
                synchronized(lock) { lastVerifiedAtMillis = null }
                if (exc.httpStatus == 401 || exc.httpStatus == 403) {
                    setStatusMessage("Workload auth rejected during result submit (HTTP ${exc.httpStatus})")
                    throw exc
                }
                if (!isTransientHttpStatus(exc.httpStatus)) {
                    setStatusMessage(exc.message?.take(160) ?: "Result submission rejected")
                    return null
                }
                val failNow = clockMillis()
                val waitMs = backoffController.recordTransientFailure(
                    OP_RESULT,
                    retryAfterSeconds = exc.retryAfterSeconds,
                    nowMillis = failNow,
                )
                if (failNow + waitMs >= deadlineMs) {
                    setStatusMessage("Result retry window expired after HTTP ${exc.httpStatus}")
                    return null
                }
                setTransientMessage("Result submit throttled (HTTP ${exc.httpStatus}); retrying")
                delayFn(waitMs)
                if (clockMillis() >= deadlineMs) {
                    setStatusMessage("Result retry window expired after HTTP ${exc.httpStatus} wait")
                    return null
                }
            } catch (exc: IOException) {
                synchronized(lock) { lastVerifiedAtMillis = null }
                val failNow = clockMillis()
                val waitMs = backoffController.recordTransientFailure(OP_RESULT, null, failNow)
                if (failNow + waitMs >= deadlineMs) {
                    setStatusMessage("Result retry window expired after transport error")
                    return null
                }
                setTransientMessage("Result submit transport error; retrying")
                delayFn(waitMs)
                if (clockMillis() >= deadlineMs) {
                    setStatusMessage("Result retry window expired after transport wait")
                    return null
                }
            }
        }
        return null
    }

    private fun setTransientMessage(msg: String) {
        transientThrottleMessageActive = true
        _message.value = msg
    }

    private fun setStatusMessage(msg: String) {
        transientThrottleMessageActive = false
        _message.value = msg
    }

    private fun clearStaleTransientMessage() {
        if (transientThrottleMessageActive) {
            transientThrottleMessageActive = false
            _message.value = READY_MESSAGE
        }
    }

    private companion object {
        const val READY_MESSAGE = "Ready for registered CPU workloads"
        const val OP_HANDLERS = "handlers"
        const val OP_CLAIM = "claim"
        const val OP_PROGRESS = "progress"
        const val OP_RESULT = "result"
    }

    private suspend fun reportFailure(
        token: String,
        assignment: WorkAssignmentDto,
        errorCode: String,
        errorMessage: String,
        durationMs: Long,
    ) {
        if (ensureCoordinatorVerified() !is CoordinatorVerifyResult.Ok) return
        if (errorCode != "task_cancelled") {
            _failedUnits.value = _failedUnits.value + 1
        }
        _state.value = if (errorCode == "task_cancelled") WorkerExecutionState.CANCELLED else WorkerExecutionState.FAILED
        setStatusMessage(errorMessage.take(160))
        runCatching {
            client.submitResult(
                accessToken = token,
                taskId = assignment.taskId,
                workUnitId = assignment.workUnitId,
                attemptId = assignment.attemptId,
                handlerId = assignment.handlerId,
                handlerVersion = assignment.handlerVersion,
                succeeded = false,
                output = null,
                outputSha256 = null,
                errorCode = errorCode,
                errorMessage = errorMessage,
                durationMs = durationMs,
            )
        }
    }
}
