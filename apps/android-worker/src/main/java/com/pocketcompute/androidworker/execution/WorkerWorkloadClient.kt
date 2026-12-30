package com.pocketcompute.androidworker.execution

import com.pocketcompute.androidworker.auth.AuthorizedHttpTransport
import com.pocketcompute.androidworker.auth.MAX_RETRY_AFTER_SECONDS
import com.pocketcompute.androidworker.auth.WorkerPairingClient
import com.pocketcompute.androidworker.auth.validateHeaderSafeToken
import com.pocketcompute.androidworker.auth.validateNodeId
import java.io.IOException
import java.time.Instant
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.time.format.DateTimeParseException
import kotlinx.coroutines.CancellationException
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject

data class WorkAssignmentDto(
    val taskId: String,
    val workUnitId: String,
    val attemptId: String,
    val attemptNumber: Int,
    val handlerId: String,
    val handlerVersion: String,
    val inputSha256: String,
    val payload: JSONObject,
    val timeoutSeconds: Int,
    val leaseExpiresAt: String? = null,
    val deadlineAt: String? = null,
    val serverDateHeader: String? = null,
) {
    /**
     * Computes a local deadline anchored to the server's HTTP Date header so device clock skew
     * cannot expire the retry window early or extend it beyond the lease/timeout.
     * Falls back to [fallbackDeadlineMillis] when server Date is absent or unparseable.
     */
    fun resultRetryDeadlineMillis(
        fallbackDeadlineMillis: Long,
        claimedAtLocalMillis: Long? = null,
    ): Long {
        val maxTimeoutMs = timeoutSeconds.coerceAtLeast(1) * 1_000L
        val serverNowMs = serverDateHeader?.let { parseHttpDateMillisOrNull(it) }
            ?: return fallbackDeadlineMillis
        val anchorLocalMs = claimedAtLocalMillis ?: (fallbackDeadlineMillis - maxTimeoutMs)
        val leaseMs = leaseExpiresAt?.let { parseIsoMillisOrNull(it) }
        val taskDeadlineMs = deadlineAt?.let { parseIsoMillisOrNull(it) }
        val serverTargetMs = when {
            leaseMs != null && taskDeadlineMs != null -> minOf(leaseMs, taskDeadlineMs)
            leaseMs != null -> leaseMs
            taskDeadlineMs != null -> taskDeadlineMs
            else -> return fallbackDeadlineMillis
        }
        val remainingMs = (serverTargetMs - serverNowMs).coerceIn(0L, maxTimeoutMs)
        return anchorLocalMs + remainingMs
    }
}

private fun parseIsoMillisOrNull(raw: String): Long? = try {
    Instant.parse(raw).toEpochMilli()
} catch (_: DateTimeParseException) {
    null
}

private fun parseHttpDateMillisOrNull(raw: String): Long? = try {
    ZonedDateTime.parse(raw.trim(), DateTimeFormatter.RFC_1123_DATE_TIME).toInstant().toEpochMilli()
} catch (_: DateTimeParseException) {
    null
}

data class WorkProgressDto(
    val accepted: Boolean,
    val status: String,
    val cancelled: Boolean,
)

data class WorkResultDto(
    val accepted: Boolean,
    val taskStatus: String,
    val unitStatus: String,
    val attemptStatus: String,
    val resultSha256: String?,
    val message: String,
)

class WorkloadApiException(
    val httpStatus: Int,
    val errorCode: String,
    message: String,
    val retryAfterSeconds: Long? = null,
) : IOException(message)

class WorkerWorkloadClient(
    baseUrl: String,
    private val transport: AuthorizedHttpTransport,
) {
    private val normalizedBaseUrl = WorkerPairingClient.validateLoopbackBaseUrl(baseUrl)

    suspend fun registerHandlers(
        nodeId: String,
        accessToken: String,
        handlers: List<HandlerRef>,
    ): List<HandlerRef> {
        val validNodeId = validateNodeId(nodeId)
        val validToken = validateHeaderSafeToken(accessToken, "accessToken")
        val arr = JSONArray()
        handlers.forEach { arr.put(it.toJson()) }
        val body = JSONObject()
            .put("protocol_version", WORKLOAD_PROTOCOL_VERSION)
            .put("handlers", arr)
        val resp = requestJson(
            method = "PUT",
            path = "/api/v1/nodes/$validNodeId/handlers",
            body = body.toString(),
            bearerToken = validToken,
        )
        val acceptedArr = resp.optJSONArray("accepted_handlers") ?: JSONArray()
        return buildList {
            for (i in 0 until acceptedArr.length()) {
                val item = acceptedArr.optJSONObject(i) ?: continue
                add(HandlerRef(item.getString("handler_id"), item.getString("handler_version")))
            }
        }
    }

    suspend fun claimNextWork(
        accessToken: String,
        handlers: List<HandlerRef>,
        workerRoleTag: String = "android",
    ): WorkAssignmentDto? {
        val validToken = validateHeaderSafeToken(accessToken, "accessToken")
        val arr = JSONArray()
        handlers.forEach { arr.put(it.toJson()) }
        val body = JSONObject()
            .put("protocol_version", WORKLOAD_PROTOCOL_VERSION)
            .put("supported_handlers", arr)
            .put("worker_role_tag", workerRoleTag)
        val (resp, serverDateHeader) = requestJsonWithDate(
            method = "POST",
            path = "/api/v1/work/claim",
            body = body.toString(),
            bearerToken = validToken,
        )
        val assignment = resp.optJSONObject("assignment") ?: return null
        return try {
            WorkAssignmentDto(
                taskId = assignment.getString("task_id"),
                workUnitId = assignment.getString("work_unit_id"),
                attemptId = assignment.getString("attempt_id"),
                attemptNumber = assignment.getInt("attempt_number"),
                handlerId = assignment.getString("handler_id"),
                handlerVersion = assignment.getString("handler_version"),
                inputSha256 = assignment.getString("input_sha256"),
                payload = assignment.getJSONObject("payload"),
                timeoutSeconds = assignment.optInt("timeout_seconds", 60),
                leaseExpiresAt = (assignment.opt("lease_expires_at") as? String)?.takeIf { it.isNotBlank() },
                deadlineAt = (assignment.opt("deadline_at") as? String)?.takeIf { it.isNotBlank() },
                serverDateHeader = serverDateHeader,
            )
        } catch (exc: JSONException) {
            throw IOException("Invalid work assignment response")
        }
    }

    suspend fun reportProgress(
        accessToken: String,
        taskId: String,
        workUnitId: String,
        attemptId: String,
        progressPercent: Int,
    ): WorkProgressDto {
        val validToken = validateHeaderSafeToken(accessToken, "accessToken")
        val body = JSONObject()
            .put("protocol_version", WORKLOAD_PROTOCOL_VERSION)
            .put("task_id", taskId)
            .put("work_unit_id", workUnitId)
            .put("attempt_id", attemptId)
            .put("progress_percent", progressPercent.coerceIn(0, 100))
        val resp = requestJson(
            method = "POST",
            path = "/api/v1/work/progress",
            body = body.toString(),
            bearerToken = validToken,
        )
        return WorkProgressDto(
            accepted = resp.optBoolean("accepted", false),
            status = resp.optString("status", "FAILED"),
            cancelled = resp.optBoolean("cancelled", false),
        )
    }

    suspend fun submitResult(
        accessToken: String,
        taskId: String,
        workUnitId: String,
        attemptId: String,
        handlerId: String,
        handlerVersion: String,
        succeeded: Boolean,
        output: JSONObject?,
        outputSha256: String?,
        errorCode: String?,
        errorMessage: String?,
        durationMs: Long,
    ): WorkResultDto {
        val validToken = validateHeaderSafeToken(accessToken, "accessToken")
        val body = JSONObject()
            .put("protocol_version", WORKLOAD_PROTOCOL_VERSION)
            .put("task_id", taskId)
            .put("work_unit_id", workUnitId)
            .put("attempt_id", attemptId)
            .put("handler_id", handlerId)
            .put("handler_version", handlerVersion)
            .put("status", if (succeeded) "completed" else "failed")
            .put("duration_ms", durationMs.coerceAtLeast(0L))
        if (succeeded && output != null && outputSha256 != null) {
            body.put("output", output)
            body.put("output_sha256", outputSha256)
        } else {
            body.put(
                "error",
                JSONObject()
                    .put("code", errorCode ?: "execution_failed")
                    .put("message", (errorMessage ?: "Execution failed").take(512)),
            )
        }
        val resp = requestJson(
            method = "POST",
            path = "/api/v1/work/result",
            body = body.toString(),
            bearerToken = validToken,
        )
        return WorkResultDto(
            accepted = resp.optBoolean("accepted", false),
            taskStatus = resp.optString("task_status", "FAILED"),
            unitStatus = resp.optString("unit_status", "FAILED"),
            attemptStatus = resp.optString("attempt_status", "FAILED"),
            resultSha256 = resp.opt("result_sha256") as? String,
            message = resp.optString("message", ""),
        )
    }

    private suspend fun requestJson(
        method: String,
        path: String,
        body: String?,
        bearerToken: String,
    ): JSONObject = requestJsonWithDate(method, path, body, bearerToken).first

    private suspend fun requestJsonWithDate(
        method: String,
        path: String,
        body: String?,
        bearerToken: String,
    ): Pair<JSONObject, String?> {
        val headers = linkedMapOf(
            "Accept" to "application/json",
            "Authorization" to "Bearer $bearerToken",
        )
        if (body != null) {
            headers["Content-Type"] = "application/json"
        }
        val response = try {
            transport.request(
                method = method,
                url = "$normalizedBaseUrl$path",
                body = body,
                connectTimeoutMillis = 5_000,
                readTimeoutMillis = 10_000,
                headers = headers,
            )
        } catch (exc: CancellationException) {
            throw exc
        }
        val json = try {
            if (response.body.isBlank()) JSONObject() else JSONObject(response.body)
        } catch (_: JSONException) {
            JSONObject()
        }
        if (response.statusCode !in 200..299) {
            val errObj = json.optJSONObject("error")
            val code = errObj?.optString("code") ?: "http_${response.statusCode}"
            val msg = errObj?.optString("message") ?: "Workload API request failed (HTTP ${response.statusCode})"
            val safeRetryAfter = response.retryAfterSeconds?.coerceIn(0L, MAX_RETRY_AFTER_SECONDS)
            throw WorkloadApiException(response.statusCode, code, msg, retryAfterSeconds = safeRetryAfter)
        }
        return json to response.dateHeader
    }
}
