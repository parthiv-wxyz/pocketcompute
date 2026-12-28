package com.pocketcompute.androidworker.execution

import com.pocketcompute.androidworker.auth.AuthHttpResponse
import com.pocketcompute.androidworker.auth.AuthorizedHttpTransport
import com.pocketcompute.androidworker.auth.CoordinatorVerifyResult
import java.io.File
import java.util.Base64
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertTrue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.json.JSONArray
import org.json.JSONObject

class WorkloadExecutionTest {
    private fun loadGoldenFixture(): JSONObject {
        val candidates = listOf(
            File("shared/protocol/fixtures/mandelbrot_golden_v1.json"),
            File("../../shared/protocol/fixtures/mandelbrot_golden_v1.json"),
            File("../../../shared/protocol/fixtures/mandelbrot_golden_v1.json"),
        )
        val file = candidates.firstOrNull { it.isFile }
            ?: error("Could not locate mandelbrot_golden_v1.json from cwd=${File(".").absolutePath}")
        return JSONObject(file.readText(Charsets.UTF_8))
    }

    @Test
    fun goldenFixtureSpotPointsAndTilesMatchByteForByte() {
        val fixture = loadGoldenFixture()
        val handler = MandelbrotFixedPointHandler()

        val spotPoints = fixture.getJSONArray("spot_points")
        for (i in 0 until spotPoints.length()) {
            val pt = spotPoints.getJSONObject(i)
            val actual = mandelbrotEscapeQ28(
                cRe = pt.getLong("c_re"),
                cIm = pt.getLong("c_im"),
                maxIterations = pt.getInt("max_iterations"),
            )
            assertEquals(actual, pt.getInt("expected"), "spot point $i mismatch")
        }

        val cases = fixture.getJSONArray("cases")
        for (ci in 0 until cases.length()) {
            val caseObj = cases.getJSONObject(ci)
            val params = caseObj.getJSONObject("parameters")
            val width = params.getInt("width")
            val height = params.getInt("height")
            val fullBuf = ByteArray(width * height * 2)
            val tiles = caseObj.getJSONArray("tiles")
            var minIter = Int.MAX_VALUE
            var maxIterObs = 0
            var sumU64 = 0L

            for (ti in 0 until tiles.length()) {
                val tileObj = tiles.getJSONObject(ti)
                val payload = tileObj.getJSONObject("payload")
                val expectedOut = tileObj.getJSONObject("output")
                val result = handler.execute(payload, isCancelled = { false }, onProgress = {})

                assertEquals(
                    result.outputJson.getString("iterations_u16be_b64"),
                    expectedOut.getString("iterations_u16be_b64"),
                    "case=${caseObj.getString("name")} tile=$ti b64 mismatch",
                )
                assertEquals(
                    result.outputSha256,
                    expectedOut.getString("output_sha256"),
                    "case=${caseObj.getString("name")} tile=$ti sha256 mismatch",
                )

                val tileBytes = Base64.getDecoder().decode(result.outputJson.getString("iterations_u16be_b64"))
                val offsetX = payload.getInt("offset_x")
                val offsetY = payload.getInt("offset_y")
                val tileW = payload.getInt("tile_width")
                val tileH = payload.getInt("tile_height")
                var src = 0
                for (ly in 0 until tileH) {
                    val dstStart = ((offsetY + ly) * width + offsetX) * 2
                    System.arraycopy(tileBytes, src, fullBuf, dstStart, tileW * 2)
                    for (lx in 0 until tileW) {
                        val v = ((tileBytes[src + lx * 2].toInt() and 0xFF) shl 8) or
                            (tileBytes[src + lx * 2 + 1].toInt() and 0xFF)
                        if (v < minIter) minIter = v
                        if (v > maxIterObs) maxIterObs = v
                        sumU64 += v.toLong()
                    }
                    src += tileW * 2
                }
            }

            assertEquals(caseObj.getString("expected_result_sha256"), sha256Prefixed(fullBuf))
            assertEquals(caseObj.getLong("expected_checksum_sum_u64"), sumU64)
            assertEquals(caseObj.getInt("expected_min_iterations"), minIter)
            assertEquals(caseObj.getInt("expected_max_iterations_observed"), maxIterObs)
        }
    }

    @Test
    fun handlerRegistryAllowsOnlyRegisteredHandlers() {
        val registry = AndroidHandlerRegistry.defaultRegistry()
        assertTrue(registry.supports(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION))
        assertFalse(registry.supports("arbitrary.shell", "1.0.0"))
        assertFalse(registry.supports(MANDELBROT_HANDLER_ID, "9.9.9"))
        var threw = false
        try {
            registry.get("evil.eval", "1.0.0")
        } catch (_: UnknownHandlerException) {
            threw = true
        }
        assertTrue(threw)
    }

    @Test
    fun invalidTilePayloadsAreRejected() {
        val badPayloads = listOf(
            // Non-integer float
            JSONObject("""{"tile_index":0,"offset_x":0.5,"offset_y":0,"tile_width":4,"tile_height":4,"image_width":8,"image_height":8,"center_x_q28":0,"center_y_q28":0,"pixel_step_q28":1024,"max_iterations":10}"""),
            // Tile outside image
            JSONObject("""{"tile_index":0,"offset_x":6,"offset_y":0,"tile_width":4,"tile_height":4,"image_width":8,"image_height":8,"center_x_q28":0,"center_y_q28":0,"pixel_step_q28":1024,"max_iterations":10}"""),
            // Exceeds Q28 safe range [-4, 4]
            JSONObject("""{"tile_index":0,"offset_x":0,"offset_y":0,"tile_width":4,"tile_height":4,"image_width":16,"image_height":16,"center_x_q28":268435456,"center_y_q28":0,"pixel_step_q28":268435456,"max_iterations":10}"""),
            // max_iterations = 0
            JSONObject("""{"tile_index":0,"offset_x":0,"offset_y":0,"tile_width":4,"tile_height":4,"image_width":8,"image_height":8,"center_x_q28":0,"center_y_q28":0,"pixel_step_q28":1024,"max_iterations":0}"""),
        )
        for ((idx, payload) in badPayloads.withIndex()) {
            var threw = false
            try {
                MandelbrotTileInput.fromJson(payload)
            } catch (_: HandlerValidationException) {
                threw = true
            }
            assertTrue(threw, "Expected HandlerValidationException for case $idx")
        }
    }

    @Test
    fun cooperativeCancellationThrowsCancellationException() {
        val payload = JSONObject(
            """{"tile_index":0,"offset_x":0,"offset_y":0,"tile_width":8,"tile_height":8,"image_width":8,"image_height":8,"center_x_q28":0,"center_y_q28":0,"pixel_step_q28":33554432,"max_iterations":32}"""
        )
        var cancelled = false
        try {
            MandelbrotFixedPointHandler().execute(payload, isCancelled = { true }, onProgress = {})
        } catch (_: CancellationException) {
            cancelled = true
        }
        assertTrue(cancelled)
    }

    @Test
    fun executionCoordinatorRefusesUnverifiedCoordinatorAndNeverSendsToken() = runBlocking {
        var httpCalls = 0
        val client = WorkerWorkloadClient(
            baseUrl = "http://127.0.0.1:8000",
            transport = AuthorizedHttpTransport { _, _, _, _, _, _ ->
                httpCalls += 1
                AuthHttpResponse(200, "{}")
            },
        )
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val coordinator = WorkerExecutionCoordinator(
            client = client,
            nodeIdProvider = { "android-test" },
            accessTokenProvider = { "secret-token-value" },
            canExecute = { true },
            verifyCoordinator = { CoordinatorVerifyResult.IdentityMismatch("fingerprint mismatch") },
            pollIntervalMillis = 50L,
        )
        try {
            coordinator.start(scope)
            delay(150L)
            assertEquals(0, httpCalls)
            assertNotNull(coordinator.message.value)
        } finally {
            coordinator.stop()
            scope.cancel()
        }
    }

    @Test
    fun executionCoordinatorCompletesClaimedTileAndReportsVerifiedHash() = runBlocking {
        val fixture = loadGoldenFixture()
        val tileObj = fixture.getJSONArray("cases").getJSONObject(0).getJSONArray("tiles").getJSONObject(0)
        val tilePayload = tileObj.getJSONObject("payload")
        val expectedSha = tileObj.getJSONObject("output").getString("output_sha256")

        var claimedOnce = false
        var submittedBody: JSONObject? = null
        var registered = false

        val client = WorkerWorkloadClient(
            baseUrl = "http://127.0.0.1:8000",
            transport = AuthorizedHttpTransport { _, url, body, _, _, _ ->
                when {
                    url.endsWith("/handlers") -> {
                        registered = true
                        AuthHttpResponse(
                            200,
                            JSONObject()
                                .put("node_id", "android-test")
                                .put("accepted_handlers", JSONArray().put(HandlerRef(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION).toJson()))
                                .toString(),
                        )
                    }
                    url.endsWith("/work/claim") -> {
                        if (!claimedOnce) {
                            claimedOnce = true
                            AuthHttpResponse(
                                200,
                                JSONObject().put(
                                    "assignment",
                                    JSONObject()
                                        .put("protocol_version", "1.0.0")
                                        .put("task_id", "task-1")
                                        .put("work_unit_id", "task-1-u0000")
                                        .put("attempt_id", "att-1")
                                        .put("attempt_number", 1)
                                        .put("handler_id", MANDELBROT_HANDLER_ID)
                                        .put("handler_version", MANDELBROT_HANDLER_VERSION)
                                        .put("input_sha256", tileObj.getString("input_sha256"))
                                        .put("payload", tilePayload)
                                        .put("timeout_seconds", 30),
                                ).toString(),
                            )
                        } else {
                            AuthHttpResponse(200, """{"assignment":null}""")
                        }
                    }
                    url.endsWith("/work/progress") -> {
                        AuthHttpResponse(200, """{"accepted":true,"status":"RUNNING","cancelled":false}""")
                    }
                    url.endsWith("/work/result") -> {
                        submittedBody = JSONObject(body ?: "{}")
                        AuthHttpResponse(
                            200,
                            JSONObject()
                                .put("accepted", true)
                                .put("task_status", "COMPLETED")
                                .put("unit_status", "COMPLETED")
                                .put("attempt_status", "COMPLETED")
                                .put("result_sha256", expectedSha)
                                .put("message", "accepted")
                                .toString(),
                        )
                    }
                    else -> AuthHttpResponse(404, "{}")
                }
            },
        )
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val coordinator = WorkerExecutionCoordinator(
            client = client,
            nodeIdProvider = { "android-test" },
            accessTokenProvider = { "secret-token-value" },
            canExecute = { true },
            verifyCoordinator = { CoordinatorVerifyResult.Ok },
            pollIntervalMillis = 50L,
        )
        try {
            coordinator.start(scope)
            withTimeout(5_000L) {
                while (submittedBody == null) {
                    delay(25L)
                }
            }
            assertTrue(registered)
            assertEquals("completed", submittedBody!!.getString("status"))
            assertEquals(expectedSha, submittedBody!!.getString("output_sha256"))
            assertEquals(1, coordinator.completedUnits.value)
            assertEquals(expectedSha, coordinator.lastResultSha256.value)
        } finally {
            coordinator.stop()
            scope.cancel()
        }
    }

    @Test
    fun strictIntValidationRejectsBooleansStringsAndFloats() {
        val base = JSONObject(
            """{"tile_index":0,"offset_x":0,"offset_y":0,"tile_width":4,"tile_height":4,"image_width":8,"image_height":8,"center_x_q28":0,"center_y_q28":0,"pixel_step_q28":1024,"max_iterations":10}"""
        )
        val badValues: List<Any> = listOf(true, false, "4", 4.5, 4.0)
        for (bad in badValues) {
            val mutated = JSONObject(base.toString()).put("tile_width", bad)
            var threw = false
            try {
                MandelbrotTileInput.fromJson(mutated)
            } catch (_: HandlerValidationException) {
                threw = true
            }
            assertTrue(threw, "Expected HandlerValidationException for tile_width=$bad")
        }
    }

    @Test
    fun challengeCacheInvalidatesOnHttpFailure() = runBlocking {
        var verifyCalls = 0
        var shouldFailClaim = true
        val client = WorkerWorkloadClient(
            baseUrl = "http://127.0.0.1:8000",
            transport = AuthorizedHttpTransport { _, url, _, _, _, _ ->
                when {
                    url.endsWith("/handlers") -> AuthHttpResponse(
                        200,
                        JSONObject()
                            .put("node_id", "android-test")
                            .put("accepted_handlers", JSONArray().put(HandlerRef(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION).toJson()))
                            .toString(),
                    )
                    url.endsWith("/work/claim") -> {
                        if (shouldFailClaim) {
                            shouldFailClaim = false
                            AuthHttpResponse(503, """{"error":{"code":"unavailable","message":"down"}}""")
                        } else {
                            AuthHttpResponse(200, """{"assignment":null}""")
                        }
                    }
                    else -> AuthHttpResponse(404, "{}")
                }
            },
        )
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val coordinator = WorkerExecutionCoordinator(
            client = client,
            nodeIdProvider = { "android-test" },
            accessTokenProvider = { "secret-token-value" },
            canExecute = { true },
            verifyCoordinator = {
                verifyCalls += 1
                CoordinatorVerifyResult.Ok
            },
            pollIntervalMillis = 40L,
        )
        try {
            coordinator.start(scope)
            withTimeout(5_000L) {
                while (verifyCalls < 2) {
                    delay(20L)
                }
            }
            assertTrue(verifyCalls >= 2, "Expected challenge re-verification after HTTP 503 failure")
        } finally {
            coordinator.stop()
            scope.cancel()
        }
    }

    @Test
    fun coordinatorCancelEventStopsActiveExecutionWithoutIncrementingFailedUnits() = runBlocking {
        val fixture = loadGoldenFixture()
        val bigPayload = JSONObject(
            """{"tile_index":0,"offset_x":0,"offset_y":0,"tile_width":64,"tile_height":64,"image_width":64,"image_height":64,"center_x_q28":0,"center_y_q28":0,"pixel_step_q28":1024,"max_iterations":1000}"""
        )
        var claimed = false
        val client = WorkerWorkloadClient(
            baseUrl = "http://127.0.0.1:8000",
            transport = AuthorizedHttpTransport { _, url, _, _, _, _ ->
                when {
                    url.endsWith("/handlers") -> AuthHttpResponse(
                        200,
                        JSONObject()
                            .put("node_id", "android-test")
                            .put("accepted_handlers", JSONArray().put(HandlerRef(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION).toJson()))
                            .toString(),
                    )
                    url.endsWith("/work/claim") -> {
                        if (!claimed) {
                            claimed = true
                            AuthHttpResponse(
                                200,
                                JSONObject().put(
                                    "assignment",
                                    JSONObject()
                                        .put("protocol_version", "1.0.0")
                                        .put("task_id", "task-cancel")
                                        .put("work_unit_id", "task-cancel-u0000")
                                        .put("attempt_id", "att-cancel-1")
                                        .put("attempt_number", 1)
                                        .put("handler_id", MANDELBROT_HANDLER_ID)
                                        .put("handler_version", MANDELBROT_HANDLER_VERSION)
                                        .put("input_sha256", fixture.getJSONArray("cases").getJSONObject(0).getJSONArray("tiles").getJSONObject(0).getString("input_sha256"))
                                        .put("payload", bigPayload)
                                        .put("timeout_seconds", 60),
                                ).toString(),
                            )
                        } else {
                            AuthHttpResponse(200, """{"assignment":null}""")
                        }
                    }
                    url.endsWith("/work/progress") -> AuthHttpResponse(200, """{"accepted":false,"status":"CANCELLED","cancelled":true}""")
                    url.endsWith("/work/result") -> AuthHttpResponse(
                        200,
                        """{"accepted":false,"task_status":"CANCELLED","unit_status":"CANCELLED","attempt_status":"CANCELLED","message":"stale"}""",
                    )
                    else -> AuthHttpResponse(404, "{}")
                }
            },
        )
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val coordinator = WorkerExecutionCoordinator(
            client = client,
            nodeIdProvider = { "android-test" },
            accessTokenProvider = { "secret-token-value" },
            canExecute = { true },
            verifyCoordinator = { CoordinatorVerifyResult.Ok },
            pollIntervalMillis = 50L,
        )
        try {
            coordinator.start(scope)
            withTimeout(5_000L) {
                while (coordinator.state.value != WorkerExecutionState.RUNNING) {
                    delay(10L)
                }
            }
            coordinator.onWorkCancelled("att-cancel-1")
            withTimeout(5_000L) {
                while (coordinator.state.value == WorkerExecutionState.RUNNING) {
                    delay(15L)
                }
            }
            assertEquals(WorkerExecutionState.CANCELLED, coordinator.state.value)
            assertEquals(0, coordinator.failedUnits.value)
        } finally {
            coordinator.stop()
            scope.cancel()
        }
    }

    @Test
    fun textWordCountGoldenFixtureMatchesPythonBitForBit() {
        val candidates = listOf(
            File("shared/protocol/fixtures/text_wordcount_golden_v1.json"),
            File("../../shared/protocol/fixtures/text_wordcount_golden_v1.json"),
            File("../../../shared/protocol/fixtures/text_wordcount_golden_v1.json"),
        )
        val file = candidates.firstOrNull { it.isFile }
            ?: error("Could not locate text_wordcount_golden_v1.json from cwd=${File(".").absolutePath}")
        val fixture = JSONObject(file.readText(Charsets.UTF_8))
        val registry = AndroidHandlerRegistry.defaultRegistry()
        assertTrue(registry.supports(TEXT_WORDCOUNT_HANDLER_ID, TEXT_WORDCOUNT_HANDLER_VERSION))
        val handler = registry.get(TEXT_WORDCOUNT_HANDLER_ID, TEXT_WORDCOUNT_HANDLER_VERSION)

        val cases = fixture.getJSONArray("cases")
        for (ci in 0 until cases.length()) {
            val caseObj = cases.getJSONObject(ci)
            val chunks = caseObj.getJSONArray("chunks")
            val merged = java.util.TreeMap<String, Int>()
            var totalBytes = 0
            var totalLines = 0
            var totalTokens = 0
            var totalSumLen = 0
            val reconstructed = StringBuilder()

            for (ti in 0 until chunks.length()) {
                val chunkObj = chunks.getJSONObject(ti)
                val payload = chunkObj.getJSONObject("payload")
                val expectedOut = chunkObj.getJSONObject("output")
                reconstructed.append(payload.getString("text"))

                val result = handler.execute(payload, isCancelled = { false }, onProgress = {})
                assertEquals(
                    expectedOut.getString("output_sha256"),
                    result.outputSha256,
                    "case=${caseObj.getString("name")} chunk=$ti sha256 mismatch",
                )
                assertEquals(expectedOut.getInt("byte_count"), result.outputJson.getInt("byte_count"))
                assertEquals(expectedOut.getInt("line_count"), result.outputJson.getInt("line_count"))
                assertEquals(expectedOut.getInt("token_count"), result.outputJson.getInt("token_count"))
                assertEquals(expectedOut.getInt("unique_token_count"), result.outputJson.getInt("unique_token_count"))
                assertEquals(expectedOut.getInt("token_sum_lengths"), result.outputJson.getInt("token_sum_lengths"))

                totalBytes += result.outputJson.getInt("byte_count")
                totalLines += result.outputJson.getInt("line_count")
                totalTokens += result.outputJson.getInt("token_count")
                totalSumLen += result.outputJson.getInt("token_sum_lengths")
                val countsObj = result.outputJson.getJSONObject("counts")
                val keys = countsObj.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    merged[k] = (merged[k] ?: 0) + countsObj.getInt(k)
                }
            }

            assertEquals(caseObj.getInt("expected_byte_count"), totalBytes)
            assertEquals(caseObj.getInt("expected_line_count"), totalLines)
            assertEquals(caseObj.getInt("expected_token_count"), totalTokens)
            assertEquals(caseObj.getInt("expected_unique_token_count"), merged.size)
            assertEquals(caseObj.getInt("expected_token_sum_lengths"), totalSumLen)

            val countsCanon = StringBuilder("{")
            var first = true
            for ((k, v) in merged) {
                if (!first) countsCanon.append(',')
                first = false
                countsCanon.append('"').append(k).append("\":").append(v)
            }
            countsCanon.append('}')
            val datasetSha = caseObj.getJSONObject("parameters").getString("dataset_sha256")
            assertEquals(datasetSha, sha256Prefixed(reconstructed.toString().toByteArray(Charsets.UTF_8)))
            val resultBody = "{\"byte_count\":$totalBytes,\"counts\":$countsCanon,\"dataset_sha256\":\"$datasetSha\",\"line_count\":$totalLines,\"token_count\":$totalTokens,\"token_sum_lengths\":$totalSumLen,\"unique_token_count\":${merged.size}}"
            assertEquals(
                caseObj.getString("expected_result_sha256"),
                sha256Prefixed(resultBody.toByteArray(Charsets.UTF_8)),
            )
        }
    }
}
