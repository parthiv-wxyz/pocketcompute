package com.pocketcompute.androidworker.execution

import com.pocketcompute.androidworker.auth.AuthHttpResponse
import com.pocketcompute.androidworker.auth.AuthorizedHttpTransport
import com.pocketcompute.androidworker.auth.CoordinatorVerifyResult
import com.pocketcompute.androidworker.auth.OperationBackoffController
import java.time.Instant
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import org.json.JSONObject

class ExecutionBackoff429Test {
    private fun wordCountAssignmentJson(
        taskId: String = "task-wc-1",
        unitId: String = "unit-0",
        attemptId: String = "att-1",
        leaseExpiresAt: String? = null,
        timeoutSeconds: Int = 60,
    ): String {
        val text = "hello world hello pocketcompute"
        val datasetSha = sha256Prefixed(text.toByteArray(Charsets.UTF_8))
        val payload = JSONObject()
            .put("chunk_index", 0)
            .put("line_start", 0)
            .put("line_end", 1)
            .put("byte_offset", 0)
            .put("byte_length", text.toByteArray(Charsets.UTF_8).size)
            .put("text", text)
            .put("chunk_sha256", datasetSha)
        val assignment = JSONObject()
            .put("protocol_version", WORKLOAD_PROTOCOL_VERSION)
            .put("task_id", taskId)
            .put("work_unit_id", unitId)
            .put("attempt_id", attemptId)
            .put("attempt_number", 1)
            .put("handler_id", TEXT_WORDCOUNT_HANDLER_ID)
            .put("handler_version", TEXT_WORDCOUNT_HANDLER_VERSION)
            .put("input_sha256", datasetSha)
            .put("payload", payload)
            .put("timeout_seconds", timeoutSeconds)
        if (leaseExpiresAt != null) {
            assignment.put("lease_expires_at", leaseExpiresAt)
        }
        return JSONObject().put("assignment", assignment).toString()
    }

    private fun error429(): String = JSONObject()
        .put("error", JSONObject().put("code", "rate_limit_exceeded").put("message", "Too many requests; retry later"))
        .toString()

    @Test
    fun submitResult429RetriesSamePayloadAndNeverReportsExecutionFailed() = runBlocking {
        var nowMs = 1_000_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        val verifyCalls = AtomicInteger(0)
        val submitBodies = mutableListOf<String>()
        val submitCalls = AtomicInteger(0)
        var claimed = false

        val transport = AuthorizedHttpTransport { _, url, body, _, _, _ ->
            when {
                url.endsWith("/handlers") -> AuthHttpResponse(
                    200,
                    JSONObject().put("accepted_handlers", org.json.JSONArray()).toString(),
                )
                url.endsWith("/api/v1/work/claim") -> {
                    if (!claimed) {
                        claimed = true
                        AuthHttpResponse(200, wordCountAssignmentJson(timeoutSeconds = 60))
                    } else {
                        AuthHttpResponse(200, JSONObject().put("assignment", JSONObject.NULL).toString())
                    }
                }
                url.endsWith("/api/v1/work/progress") -> AuthHttpResponse(
                    429,
                    error429(),
                    retryAfterSeconds = 0L,
                )
                url.endsWith("/api/v1/work/result") -> {
                    submitBodies += body!!
                    val n = submitCalls.incrementAndGet()
                    if (n == 1) {
                        AuthHttpResponse(429, error429(), retryAfterSeconds = 0L)
                    } else {
                        AuthHttpResponse(
                            200,
                            JSONObject()
                                .put("accepted", true)
                                .put("task_status", "COMPLETED")
                                .put("unit_status", "COMPLETED")
                                .put("attempt_status", "COMPLETED")
                                .put("result_sha256", "sha256:abc")
                                .put("message", "accepted")
                                .toString(),
                        )
                    }
                }
                else -> error("Unexpected url=$url")
            }
        }

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val exec = WorkerExecutionCoordinator(
                client = WorkerWorkloadClient("http://127.0.0.1:8000", transport),
                nodeIdProvider = { "android-node-1" },
                accessTokenProvider = { "tok-1" },
                canExecute = { true },
                verifyCoordinator = {
                    verifyCalls.incrementAndGet()
                    CoordinatorVerifyResult.Ok
                },
                pollIntervalMillis = 50L,
                clockMillis = { nowMs },
                backoffController = backoff,
                delayFn = { ms -> nowMs += ms },
            )
            exec.start(scope)
            val deadline = System.currentTimeMillis() + 5_000L
            while (exec.completedUnits.value < 1 && System.currentTimeMillis() < deadline) {
                delay(20L)
            }
            assertEquals(1, exec.completedUnits.value)
            assertEquals(0, exec.failedUnits.value)
            assertEquals(2, submitCalls.get())
            // Exact same payload sent on retry (never turned into execution_failed).
            assertEquals(submitBodies[0], submitBodies[1])
            assertEquals("completed", JSONObject(submitBodies[1]).getString("status"))
            // Failed submitResult must have invalidated verification cache and re-verified before retry.
            assertTrue(verifyCalls.get() >= 2)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun verifyBeforeSubmit429RetriesWithinLeaseAndStillSubmitsCompletedOutput() = runBlocking {
        var nowMs = 2_000_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        val verifyCalls = AtomicInteger(0)
        val submitStatuses = mutableListOf<String>()
        var claimed = false

        val transport = AuthorizedHttpTransport { _, url, body, _, _, _ ->
            when {
                url.endsWith("/handlers") -> AuthHttpResponse(200, JSONObject().put("accepted_handlers", org.json.JSONArray()).toString())
                url.endsWith("/api/v1/work/claim") -> {
                    if (!claimed) {
                        claimed = true
                        AuthHttpResponse(200, wordCountAssignmentJson(timeoutSeconds = 60))
                    } else {
                        AuthHttpResponse(200, JSONObject().put("assignment", JSONObject.NULL).toString())
                    }
                }
                url.endsWith("/api/v1/work/progress") -> AuthHttpResponse(
                    429,
                    error429(),
                    retryAfterSeconds = 0L,
                )
                url.endsWith("/api/v1/work/result") -> {
                    submitStatuses += JSONObject(body!!).getString("status")
                    AuthHttpResponse(
                        200,
                        JSONObject()
                            .put("accepted", true)
                            .put("task_status", "COMPLETED")
                            .put("unit_status", "COMPLETED")
                            .put("attempt_status", "COMPLETED")
                            .put("message", "accepted")
                            .toString(),
                    )
                }
                else -> error("Unexpected url=$url")
            }
        }

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val exec = WorkerExecutionCoordinator(
                client = WorkerWorkloadClient("http://127.0.0.1:8000", transport),
                nodeIdProvider = { "android-node-1" },
                accessTokenProvider = { "tok-1" },
                canExecute = { true },
                verifyCoordinator = {
                    val n = verifyCalls.incrementAndGet()
                    if (n == 2) CoordinatorVerifyResult.TransientError("Too many requests; retry later", retryAfterSeconds = 0L)
                    else CoordinatorVerifyResult.Ok
                },
                pollIntervalMillis = 50L,
                clockMillis = { nowMs },
                backoffController = backoff,
                delayFn = { ms -> nowMs += ms },
            )
            exec.start(scope)
            val deadline = System.currentTimeMillis() + 5_000L
            while (exec.completedUnits.value < 1 && System.currentTimeMillis() < deadline) {
                delay(20L)
            }
            assertEquals(1, exec.completedUnits.value)
            assertEquals(0, exec.failedUnits.value)
            assertEquals(listOf("completed"), submitStatuses)
            assertTrue(verifyCalls.get() >= 3)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun duplicateResultIsNotReportedAsExecutionFailed() = runBlocking {
        var nowMs = 3_000_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        var claimed = false
        val submitStatuses = mutableListOf<String>()

        val transport = AuthorizedHttpTransport { _, url, body, _, _, _ ->
            when {
                url.endsWith("/handlers") -> AuthHttpResponse(200, JSONObject().put("accepted_handlers", org.json.JSONArray()).toString())
                url.endsWith("/api/v1/work/claim") -> {
                    if (!claimed) {
                        claimed = true
                        AuthHttpResponse(200, wordCountAssignmentJson(timeoutSeconds = 60))
                    } else {
                        AuthHttpResponse(200, JSONObject().put("assignment", JSONObject.NULL).toString())
                    }
                }
                url.endsWith("/api/v1/work/progress") -> AuthHttpResponse(
                    429,
                    error429(),
                    retryAfterSeconds = 0L,
                )
                url.endsWith("/api/v1/work/result") -> {
                    submitStatuses += JSONObject(body!!).getString("status")
                    AuthHttpResponse(
                        200,
                        JSONObject()
                            .put("accepted", false)
                            .put("task_status", "COMPLETED")
                            .put("unit_status", "COMPLETED")
                            .put("attempt_status", "COMPLETED")
                            .put("message", "duplicate_result")
                            .toString(),
                    )
                }
                else -> error("Unexpected url=$url")
            }
        }

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val exec = WorkerExecutionCoordinator(
                client = WorkerWorkloadClient("http://127.0.0.1:8000", transport),
                nodeIdProvider = { "android-node-1" },
                accessTokenProvider = { "tok-1" },
                canExecute = { true },
                verifyCoordinator = { CoordinatorVerifyResult.Ok },
                pollIntervalMillis = 50L,
                clockMillis = { nowMs },
                backoffController = backoff,
                delayFn = { ms -> nowMs += ms },
            )
            exec.start(scope)
            kotlinx.coroutines.withTimeout(5_000L) {
                while (submitStatuses.isEmpty() || exec.completedUnits.value < 1) {
                    delay(10L)
                }
            }
            assertEquals(listOf("completed"), submitStatuses)
            assertEquals(1, exec.completedUnits.value)
            assertEquals(0, exec.failedUnits.value)
            assertEquals(WorkerExecutionState.COMPLETED, exec.state.value)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun challengeSuccessDoesNotResetClaimBackoffAndHandlerProgress429BackOff() = runBlocking {
        var nowMs = 4_000_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        val verifyCalls = AtomicInteger(0)
        val claimCalls = AtomicInteger(0)
        val handlerCalls = AtomicInteger(0)
        val recordedWaits = mutableListOf<Long>()

        val transport = AuthorizedHttpTransport { _, url, _, _, _, _ ->
            when {
                url.endsWith("/handlers") -> {
                    if (handlerCalls.incrementAndGet() == 1) {
                        AuthHttpResponse(429, error429(), retryAfterSeconds = 5L)
                    } else {
                        AuthHttpResponse(200, JSONObject().put("accepted_handlers", org.json.JSONArray()).toString())
                    }
                }
                url.endsWith("/api/v1/work/claim") -> {
                    val n = claimCalls.incrementAndGet()
                    if (n <= 2) {
                        AuthHttpResponse(429, error429(), retryAfterSeconds = 0L)
                    } else {
                        AuthHttpResponse(200, JSONObject().put("assignment", JSONObject.NULL).toString())
                    }
                }
                else -> error("Unexpected url=$url")
            }
        }

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val exec = WorkerExecutionCoordinator(
                client = WorkerWorkloadClient("http://127.0.0.1:8000", transport),
                nodeIdProvider = { "android-node-1" },
                accessTokenProvider = { "tok-1" },
                canExecute = { true },
                verifyCoordinator = {
                    verifyCalls.incrementAndGet()
                    CoordinatorVerifyResult.Ok
                },
                pollIntervalMillis = 50L,
                clockMillis = { nowMs },
                backoffController = backoff,
                delayFn = { ms ->
                    recordedWaits += ms
                    nowMs += ms
                },
            )
            exec.start(scope)
            val deadline = System.currentTimeMillis() + 5_000L
            while (claimCalls.get() < 3 && System.currentTimeMillis() < deadline) {
                delay(20L)
            }
            assertTrue(handlerCalls.get() >= 2)
            assertTrue(claimCalls.get() >= 3)
            // First handler 429 waited >= 5s (Retry-After).
            assertTrue(recordedWaits.any { it >= 5_000L }, "waits=$recordedWaits")
            // Second claim 429 must grow to 4s (NOT reset to 2s by intervening verifyCoordinator Ok!).
            assertTrue(recordedWaits.contains(2_000L), "waits=$recordedWaits")
            assertTrue(recordedWaits.contains(4_000L), "waits=$recordedWaits")
            assertFalse(backoff.remainingDelayMillis("claim", nowMs) > 0L) // reset after 200 OK empty claim
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun parseLeaseDeadlineRespectsLeaseExpiresAtAndIsImmuneToDeviceClockSkew() {
        val serverNow = Instant.parse("2026-12-28T14:00:00Z")
        val lease = serverNow.plusSeconds(30).toString()
        val serverDateRfc1123 = java.time.format.DateTimeFormatter.RFC_1123_DATE_TIME
            .format(serverNow.atZone(java.time.ZoneOffset.UTC))
        val assignment = WorkAssignmentDto(
            taskId = "t",
            workUnitId = "u",
            attemptId = "a",
            attemptNumber = 1,
            handlerId = TEXT_WORDCOUNT_HANDLER_ID,
            handlerVersion = TEXT_WORDCOUNT_HANDLER_VERSION,
            inputSha256 = "sha256:" + "0".repeat(64),
            payload = JSONObject(),
            timeoutSeconds = 120,
            leaseExpiresAt = lease,
            serverDateHeader = serverDateRfc1123,
        )
        // Device clock 10 minutes AHEAD must NOT expire retry window early.
        val skewedAheadLocal = serverNow.plusSeconds(600).toEpochMilli()
        assertEquals(
            skewedAheadLocal + 30_000L,
            assignment.resultRetryDeadlineMillis(
                fallbackDeadlineMillis = skewedAheadLocal + 120_000L,
                claimedAtLocalMillis = skewedAheadLocal,
            ),
        )
        // Device clock 10 minutes BEHIND must NOT extend retry window by 10 minutes.
        val skewedBehindLocal = serverNow.minusSeconds(600).toEpochMilli()
        assertEquals(
            skewedBehindLocal + 30_000L,
            assignment.resultRetryDeadlineMillis(
                fallbackDeadlineMillis = skewedBehindLocal + 120_000L,
                claimedAtLocalMillis = skewedBehindLocal,
            ),
        )
        // Without server Date header, fall back cleanly to local timeout deadline.
        val noDateAssignment = assignment.copy(serverDateHeader = null)
        assertEquals(
            skewedAheadLocal + 120_000L,
            noDateAssignment.resultRetryDeadlineMillis(
                fallbackDeadlineMillis = skewedAheadLocal + 120_000L,
                claimedAtLocalMillis = skewedAheadLocal,
            ),
        )
    }

    @Test
    fun staleTransient429MessageClearsAfterVerifyAndEmpty200ClaimButKeepsCompletionAndRealErrors() = runBlocking {
        var nowMs = 5_000_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        val claimStep = AtomicInteger(0)
        val allowWorkAssignment = AtomicBoolean(false)
        val sendRealErrorOnNextClaim = AtomicBoolean(false)

        val transport = AuthorizedHttpTransport { _, url, _, _, _, _ ->
            when {
                url.endsWith("/handlers") -> AuthHttpResponse(200, JSONObject().put("accepted_handlers", org.json.JSONArray()).toString())
                url.endsWith("/api/v1/work/claim") -> {
                    val step = claimStep.incrementAndGet()
                    when {
                        step == 1 -> AuthHttpResponse(429, error429(), retryAfterSeconds = 0L)
                        allowWorkAssignment.compareAndSet(true, false) -> {
                            AuthHttpResponse(200, wordCountAssignmentJson(timeoutSeconds = 60))
                        }
                        sendRealErrorOnNextClaim.compareAndSet(true, false) -> {
                            AuthHttpResponse(
                                400,
                                JSONObject().put("error", JSONObject().put("code", "bad_request").put("message", "Bad claim request")).toString(),
                            )
                        }
                        else -> AuthHttpResponse(200, JSONObject().put("assignment", JSONObject.NULL).toString())
                    }
                }
                url.endsWith("/api/v1/work/progress") -> AuthHttpResponse(
                    200,
                    JSONObject().put("accepted", true).put("status", "RUNNING").put("cancelled", false).toString(),
                )
                url.endsWith("/api/v1/work/result") -> AuthHttpResponse(
                    200,
                    JSONObject()
                        .put("accepted", true)
                        .put("task_status", "COMPLETED")
                        .put("unit_status", "COMPLETED")
                        .put("attempt_status", "COMPLETED")
                        .put("message", "accepted")
                        .toString(),
                )
                else -> error("Unexpected url=$url")
            }
        }

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val exec = WorkerExecutionCoordinator(
                client = WorkerWorkloadClient("http://127.0.0.1:8000", transport),
                nodeIdProvider = { "android-node-1" },
                accessTokenProvider = { "tok-1" },
                canExecute = { true },
                verifyCoordinator = { CoordinatorVerifyResult.Ok },
                pollIntervalMillis = 50L,
                clockMillis = { nowMs },
                backoffController = backoff,
                delayFn = { ms -> nowMs += ms },
            )
            exec.start(scope)
            kotlinx.coroutines.withTimeout(5_000L) {
                while (claimStep.get() < 2 || exec.message.value != "Ready for registered CPU workloads") {
                    delay(10L)
                }
            }
            // After 429 followed by successful verify + empty 200 claim, stale 429 message MUST be cleared.
            assertEquals("Ready for registered CPU workloads", exec.message.value)

            // Deliver a tile and wait for completion + subsequent empty 200 claim -> completion message preserved!
            allowWorkAssignment.set(true)
            val deadline2 = System.currentTimeMillis() + 5_000L
            while (exec.completedUnits.value < 1 && System.currentTimeMillis() < deadline2) {
                delay(20L)
            }
            assertEquals(1, exec.completedUnits.value)
            val completedMsg = exec.message.value
            assertTrue(completedMsg != null && completedMsg.startsWith("Completed tile"), "msg=$completedMsg")
            val claimsAfterComplete = claimStep.get()
            val deadline3 = System.currentTimeMillis() + 5_000L
            while (claimStep.get() < claimsAfterComplete + 1 && System.currentTimeMillis() < deadline3) {
                delay(20L)
            }
            assertEquals(completedMsg, exec.message.value)

            // Real non-429 error message (HTTP 400) MUST NOT be cleared by a subsequent empty 200 claim!
            sendRealErrorOnNextClaim.set(true)
            val deadline4 = System.currentTimeMillis() + 5_000L
            while (exec.message.value != "Bad claim request" && System.currentTimeMillis() < deadline4) {
                delay(20L)
            }
            assertEquals("Bad claim request", exec.message.value)
            val claimsAfterErr = claimStep.get()
            val deadline5 = System.currentTimeMillis() + 5_000L
            while (claimStep.get() < claimsAfterErr + 1 && System.currentTimeMillis() < deadline5) {
                delay(20L)
            }
            assertEquals("Bad claim request", exec.message.value)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun defaultBackoffAndExecutionClocksAreMonotonicNotWallClock() {
        val wallMs = System.currentTimeMillis()
        val monoBefore = System.nanoTime() / 1_000_000L
        val backoff = OperationBackoffController()
        val exec = WorkerExecutionCoordinator(
            client = WorkerWorkloadClient("http://127.0.0.1:8000", AuthorizedHttpTransport { _, _, _, _, _, _ -> AuthHttpResponse(200, "{}") }),
            nodeIdProvider = { "android-node-1" },
            accessTokenProvider = { "tok-1" },
            canExecute = { false },
            verifyCoordinator = { CoordinatorVerifyResult.Ok },
        )
        val boReading = backoff.clockMillis()
        val execReading = exec.clockMillis()
        val monoAfter = System.nanoTime() / 1_000_000L
        assertTrue(boReading in monoBefore..monoAfter, "backoff clock=$boReading not in monotonic range $monoBefore..$monoAfter")
        assertTrue(execReading in monoBefore..monoAfter, "exec clock=$execReading not in monotonic range $monoBefore..$monoAfter")
        // Sanity check: monotonic uptime millis differs from epoch wall millis (since year 1970).
        assertTrue(kotlin.math.abs(wallMs - execReading) > 1_000_000_000L)
    }

    @Test
    fun deepSleepDuringBackoffStopsResultRetryPastLeaseAndExpiresVerificationCache() = runBlocking {
        var bootMs = 1_000_000L
        val backoff = OperationBackoffController(clockMillis = { bootMs }, jitterMillis = { 0L })
        val verifyCalls = AtomicInteger(0)
        val submitCalls = AtomicInteger(0)
        val completedOrStopped = kotlinx.coroutines.CompletableDeferred<Unit>()
        var claimed = false

        val transport = AuthorizedHttpTransport { _, url, _, _, _, _ ->
            when {
                url.endsWith("/handlers") -> AuthHttpResponse(200, JSONObject().put("accepted_handlers", org.json.JSONArray()).toString())
                url.endsWith("/api/v1/work/claim") -> {
                    if (!claimed) {
                        claimed = true
                        AuthHttpResponse(200, wordCountAssignmentJson(timeoutSeconds = 60))
                    } else {
                        AuthHttpResponse(200, JSONObject().put("assignment", JSONObject.NULL).toString())
                    }
                }
                url.endsWith("/api/v1/work/progress") -> AuthHttpResponse(
                    200,
                    JSONObject().put("accepted", true).put("status", "RUNNING").put("cancelled", false).toString(),
                )
                url.endsWith("/api/v1/work/result") -> {
                    submitCalls.incrementAndGet()
                    AuthHttpResponse(429, error429(), retryAfterSeconds = 0L)
                }
                else -> error("Unexpected url=$url")
            }
        }

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val exec = WorkerExecutionCoordinator(
                client = WorkerWorkloadClient("http://127.0.0.1:8000", transport),
                nodeIdProvider = { "android-node-1" },
                accessTokenProvider = { "tok-1" },
                canExecute = { true },
                verifyCoordinator = {
                    verifyCalls.incrementAndGet()
                    CoordinatorVerifyResult.Ok
                },
                pollIntervalMillis = 50L,
                clockMillis = { bootMs },
                backoffController = backoff,
                delayFn = {
                    // Simulate device deep sleep of 120s during the 2s backoff wait (past 60s lease!).
                    bootMs += 120_000L
                    completedOrStopped.complete(Unit)
                },
            )
            exec.start(scope)
            kotlinx.coroutines.withTimeout(5_000L) { completedOrStopped.await() }
            // Wait until post-sleep loop records expiry message (zero fixed sleep).
            kotlinx.coroutines.withTimeout(5_000L) {
                while (exec.message.value?.contains("expired") != true) {
                    delay(10L)
                }
            }
            // Must NOT retry submitResult after waking past the lease deadline, and must NOT report execution_failed!
            assertEquals(1, submitCalls.get())
            assertEquals(0, exec.failedUnits.value)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun cancellingRealExecutionCoordinatorDuringBackoffStopsWithoutExtraRequests() = runBlocking {
        var nowMs = 9_000_000L
        val backoff = OperationBackoffController(clockMillis = { nowMs }, jitterMillis = { 0L })
        val claimCalls = AtomicInteger(0)
        val enteredBackoff = kotlinx.coroutines.CompletableDeferred<Unit>()
        val neverComplete = kotlinx.coroutines.CompletableDeferred<Unit>()

        val transport = AuthorizedHttpTransport { _, url, _, _, _, _ ->
            when {
                url.endsWith("/handlers") -> AuthHttpResponse(200, JSONObject().put("accepted_handlers", org.json.JSONArray()).toString())
                url.endsWith("/api/v1/work/claim") -> {
                    claimCalls.incrementAndGet()
                    AuthHttpResponse(429, error429(), retryAfterSeconds = 60L)
                }
                else -> error("Unexpected url=$url")
            }
        }

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val exec = WorkerExecutionCoordinator(
                client = WorkerWorkloadClient("http://127.0.0.1:8000", transport),
                nodeIdProvider = { "android-node-1" },
                accessTokenProvider = { "tok-1" },
                canExecute = { true },
                verifyCoordinator = { CoordinatorVerifyResult.Ok },
                pollIntervalMillis = 50L,
                clockMillis = { nowMs },
                backoffController = backoff,
                delayFn = {
                    enteredBackoff.complete(Unit)
                    neverComplete.await() // cancellable suspend point!
                },
            )
            exec.start(scope)
            kotlinx.coroutines.withTimeout(5_000L) { enteredBackoff.await() }
            assertEquals(1, claimCalls.get())
            exec.stop()
            assertEquals(1, claimCalls.get())
            assertEquals(WorkerExecutionState.IDLE, exec.state.value)
        } finally {
            scope.cancel()
        }
    }

    @Test
    fun deepSleepExpiresVerificationCacheAfterDelayBeforeNextSubmit() = runBlocking {
        var bootMs = 2_000_000L
        val backoff = OperationBackoffController(clockMillis = { bootMs }, jitterMillis = { 0L })
        val verifyCalls = AtomicInteger(0)
        val submitCalls = AtomicInteger(0)
        val wokeFromDelay = kotlinx.coroutines.CompletableDeferred<Unit>()
        val doneSubmitting = kotlinx.coroutines.CompletableDeferred<Unit>()
        var claimed = false

        val transport = AuthorizedHttpTransport { _, url, _, _, _, _ ->
            when {
                url.endsWith("/handlers") -> AuthHttpResponse(200, JSONObject().put("accepted_handlers", org.json.JSONArray()).toString())
                url.endsWith("/api/v1/work/claim") -> {
                    if (!claimed) {
                        claimed = true
                        AuthHttpResponse(200, wordCountAssignmentJson(timeoutSeconds = 120))
                    } else {
                        AuthHttpResponse(200, JSONObject().put("assignment", JSONObject.NULL).toString())
                    }
                }
                url.endsWith("/api/v1/work/progress") -> AuthHttpResponse(
                    200,
                    JSONObject().put("accepted", true).put("status", "RUNNING").put("cancelled", false).toString(),
                )
                url.endsWith("/api/v1/work/result") -> {
                    val n = submitCalls.incrementAndGet()
                    if (n == 1) {
                        AuthHttpResponse(429, error429(), retryAfterSeconds = 0L)
                    } else {
                        doneSubmitting.complete(Unit)
                        AuthHttpResponse(
                            200,
                            JSONObject()
                                .put("accepted", true)
                                .put("task_status", "COMPLETED")
                                .put("unit_status", "COMPLETED")
                                .put("attempt_status", "COMPLETED")
                                .put("message", "accepted")
                                .toString(),
                        )
                    }
                }
                else -> error("Unexpected url=$url")
            }
        }

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        try {
            val exec = WorkerExecutionCoordinator(
                client = WorkerWorkloadClient("http://127.0.0.1:8000", transport),
                nodeIdProvider = { "android-node-1" },
                accessTokenProvider = { "tok-1" },
                canExecute = { true },
                verifyCoordinator = {
                    verifyCalls.incrementAndGet()
                    CoordinatorVerifyResult.Ok
                },
                pollIntervalMillis = 50L,
                clockMillis = { bootMs },
                backoffController = backoff,
                delayFn = {
                    // Simulate 35s deep sleep (>30s verifyCacheMillis, <120s lease).
                    bootMs += 35_000L
                    wokeFromDelay.complete(Unit)
                },
            )
            exec.start(scope)
            kotlinx.coroutines.withTimeout(5_000L) { doneSubmitting.await() }
            assertEquals(2, submitCalls.get())
            assertTrue(verifyCalls.get() >= 2, "expected re-verification after deep sleep, got ${verifyCalls.get()}")
        } finally {
            scope.cancel()
        }
    }
}
