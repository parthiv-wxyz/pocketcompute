package com.pocketcompute.androidworker.auth

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlin.random.Random

const val MAX_RETRY_AFTER_SECONDS: Long = 120L

private val BACKOFF_DELAYS_MILLIS: LongArray = longArrayOf(
    2_000L,
    4_000L,
    8_000L,
    16_000L,
    32_000L,
    60_000L,
)

object AuthBackoffOps {
    const val CHALLENGE = "challenge"
    const val SESSION_ME = "session_me"
    const val RENEW = "renew"
    const val PROFILE = "profile"
    const val HEARTBEAT = "heartbeat"
    const val PAIR_STATUS = "pair_status"
    const val PAIR_CLAIM = "pair_claim"
    val AUTH_SYNC_OPS: Set<String> = setOf(
        CHALLENGE,
        SESSION_ME,
        RENEW,
    )
}

/**
 * Strictly parses HTTP Retry-After headers containing non-negative integer seconds only.
 * Rejects negative values, floats, HTTP-dates, units, blank values, and control characters.
 * Caps valid values at [MAX_RETRY_AFTER_SECONDS] (120 seconds).
 */
fun parseRetryAfterSeconds(raw: String?): Long? {
    if (raw == null) return null
    if (raw.any { it == '\r' || it == '\n' || it == '\u0000' || it.code < 0x20 || it.code == 0x7F }) {
        return null
    }
    val trimmed = raw.trim()
    if (trimmed.isEmpty()) return null
    if (!trimmed.all { it in '0'..'9' }) return null
    val digits = trimmed.trimStart('0').ifEmpty { "0" }
    if (digits.length > 12) return MAX_RETRY_AFTER_SECONDS
    return digits.toLong().coerceAtMost(MAX_RETRY_AFTER_SECONDS)
}

fun isTransientHttpStatus(statusCode: Int): Boolean =
    statusCode == 0 ||
        statusCode == 408 ||
        statusCode == 425 ||
        statusCode == 429 ||
        statusCode >= 500

/**
 * Thread-safe per-operation exponential backoff state (2, 4, 8, 16, 32, 60 s + jitter).
 *
 * State is intentionally held outside watcher/loop coroutines so lifecycle transitions
 * (such as PAIRED -> AUTHENTICATING -> PAIRED) never reset an active backoff.
 * A successful call resets ONLY the operation that succeeded.
 */
class OperationBackoffController(
    internal val clockMillis: () -> Long = { System.nanoTime() / 1_000_000L },
    private val jitterMillis: (baseMillis: Long) -> Long = { base ->
        val maxJitter = minOf(1_000L, base / 4L).coerceAtLeast(1L)
        Random.nextLong(0L, maxJitter + 1L)
    },
) {
    private data class OpState(
        val consecutiveFailures: Int,
        val nextAllowedAtMillis: Long,
    )

    private val lock = Any()
    private val states = mutableMapOf<String, OpState>()

    fun recordTransientFailure(
        operation: String,
        retryAfterSeconds: Long? = null,
        nowMillis: Long = clockMillis(),
    ): Long = synchronized(lock) {
        val current = states[operation]
        val failures = current?.consecutiveFailures ?: 0
        val baseMillis = BACKOFF_DELAYS_MILLIS[failures.coerceAtMost(BACKOFF_DELAYS_MILLIS.lastIndex)]
        val jitter = jitterMillis(baseMillis).coerceAtLeast(0L)
        var delayMillis = baseMillis + jitter
        if (retryAfterSeconds != null) {
            val clampedSeconds = retryAfterSeconds.coerceIn(0L, MAX_RETRY_AFTER_SECONDS)
            delayMillis = maxOf(delayMillis, clampedSeconds * 1_000L)
        }
        states[operation] = OpState(
            consecutiveFailures = (failures + 1).coerceAtMost(1_000),
            nextAllowedAtMillis = nowMillis + delayMillis,
        )
        delayMillis
    }

    fun recordSuccess(operation: String) = synchronized(lock) {
        states.remove(operation)
        Unit
    }

    fun remainingDelayMillis(
        operation: String,
        nowMillis: Long = clockMillis(),
    ): Long = synchronized(lock) {
        val nextAt = states[operation]?.nextAllowedAtMillis ?: return@synchronized 0L
        (nextAt - nowMillis).coerceAtLeast(0L)
    }

    fun maxRemainingDelayMillis(
        operations: Collection<String>,
        nowMillis: Long = clockMillis(),
    ): Long = synchronized(lock) {
        var maxWait = 0L
        for (op in operations) {
            val nextAt = states[op]?.nextAllowedAtMillis ?: continue
            val wait = (nextAt - nowMillis).coerceAtLeast(0L)
            if (wait > maxWait) maxWait = wait
        }
        maxWait
    }

    fun resetAll() = synchronized(lock) {
        states.clear()
    }
}

/**
 * Schedules at most one delayed, cancellable auth-sync retry when a non-revocation signal
 * arrives while backoff is active (e.g., WS session_renewed while AUTHENTICATED).
 */
class DelayedAuthSyncScheduler(
    private val delayFn: suspend (Long) -> Unit = { delay(it) },
) {
    private val lock = Any()
    private var pendingJob: Job? = null

    fun schedule(
        scope: CoroutineScope,
        delayMillis: Long,
        action: suspend () -> Unit,
    ): Boolean {
        val waitMs = delayMillis.coerceAtLeast(0L)
        synchronized(lock) {
            if (pendingJob?.isActive == true) return false
            lateinit var job: Job
            job = scope.launch(Dispatchers.IO) {
                if (waitMs > 0L) {
                    delayFn(waitMs)
                }
                synchronized(lock) {
                    if (pendingJob === job) pendingJob = null
                }
                action()
            }
            pendingJob = job
            job.invokeOnCompletion {
                synchronized(lock) {
                    if (pendingJob === job) pendingJob = null
                }
            }
            return true
        }
    }

    fun cancel() {
        val toCancel = synchronized(lock) {
            val existing = pendingJob
            pendingJob = null
            existing
        }
        toCancel?.cancel()
    }

    suspend fun awaitCurrent() {
        val job = synchronized(lock) { pendingJob }
        job?.join()
    }
}
