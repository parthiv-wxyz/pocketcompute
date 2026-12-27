package com.pocketcompute.androidworker.execution

import java.security.MessageDigest
import java.util.Base64
import kotlinx.coroutines.CancellationException
import org.json.JSONObject

const val WORKLOAD_PROTOCOL_VERSION = "1.0.0"
const val MANDELBROT_HANDLER_ID = "pocketcompute.mandelbrot.fixed_point"
const val MANDELBROT_HANDLER_VERSION = "1.0.0"
const val Q28_SCALE = 1L shl 28 // 268,435,456
const val MAX_Q28_COORD = 2L * Q28_SCALE
const val MAX_Q28_SAFE_AXIS = 4L * Q28_SCALE
const val ESCAPE_RADIUS_SQ_Q56 = 1L shl 58
const val MAX_IMAGE_DIM = 1024
const val MAX_TILE_DIM = 64
const val MAX_TILE_PIXELS = 4096
const val MAX_TILES_PER_TASK = 256
const val MAX_ITERATIONS = 1000

class HandlerValidationException(message: String) : IllegalArgumentException(message)
class UnknownHandlerException(message: String) : IllegalArgumentException(message)

data class HandlerRef(
    val handlerId: String,
    val handlerVersion: String,
) {
    fun toJson(): JSONObject = JSONObject()
        .put("handler_id", handlerId)
        .put("handler_version", handlerVersion)
}

data class MandelbrotTileInput(
    val tileIndex: Int,
    val offsetX: Int,
    val offsetY: Int,
    val tileWidth: Int,
    val tileHeight: Int,
    val imageWidth: Int,
    val imageHeight: Int,
    val centerXQ28: Long,
    val centerYQ28: Long,
    val pixelStepQ28: Long,
    val maxIterations: Int,
) {
    init {
        if (tileIndex !in 0 until MAX_TILES_PER_TASK) {
            throw HandlerValidationException("tile_index out of bounds")
        }
        if (imageWidth !in 1..MAX_IMAGE_DIM || imageHeight !in 1..MAX_IMAGE_DIM) {
            throw HandlerValidationException("image dimensions out of bounds")
        }
        if (tileWidth !in 1..MAX_TILE_DIM || tileHeight !in 1..MAX_TILE_DIM) {
            throw HandlerValidationException("tile dimensions out of bounds")
        }
        if (tileWidth * tileHeight > MAX_TILE_PIXELS) {
            throw HandlerValidationException("tile pixel count exceeds $MAX_TILE_PIXELS")
        }
        if (offsetX < 0 || offsetY < 0 || offsetX + tileWidth > imageWidth || offsetY + tileHeight > imageHeight) {
            throw HandlerValidationException("tile exceeds image bounds")
        }
        if (centerXQ28 !in -MAX_Q28_COORD..MAX_Q28_COORD || centerYQ28 !in -MAX_Q28_COORD..MAX_Q28_COORD) {
            throw HandlerValidationException("center coordinates exceed Q28 safe range")
        }
        if (pixelStepQ28 !in 1L..Q28_SCALE) {
            throw HandlerValidationException("pixel_step_q28 out of bounds")
        }
        if (maxIterations !in 1..MAX_ITERATIONS) {
            throw HandlerValidationException("max_iterations out of bounds")
        }
        val halfW = imageWidth / 2
        val halfH = imageHeight / 2
        for (px in listOf(offsetX, offsetX + tileWidth - 1)) {
            val cRe = centerXQ28 + (px - halfW).toLong() * pixelStepQ28
            if (cRe < -MAX_Q28_SAFE_AXIS || cRe > MAX_Q28_SAFE_AXIS) {
                throw HandlerValidationException("tile c_re exceeds Q28 safe range [-4, 4]")
            }
        }
        for (py in listOf(offsetY, offsetY + tileHeight - 1)) {
            val cIm = centerYQ28 + (py - halfH).toLong() * pixelStepQ28
            if (cIm < -MAX_Q28_SAFE_AXIS || cIm > MAX_Q28_SAFE_AXIS) {
                throw HandlerValidationException("tile c_im exceeds Q28 safe range [-4, 4]")
            }
        }
    }

    companion object {
        fun fromJson(json: JSONObject): MandelbrotTileInput {
            return try {
                MandelbrotTileInput(
                    tileIndex = requireStrictInt(json, "tile_index"),
                    offsetX = requireStrictInt(json, "offset_x"),
                    offsetY = requireStrictInt(json, "offset_y"),
                    tileWidth = requireStrictInt(json, "tile_width"),
                    tileHeight = requireStrictInt(json, "tile_height"),
                    imageWidth = requireStrictInt(json, "image_width"),
                    imageHeight = requireStrictInt(json, "image_height"),
                    centerXQ28 = requireStrictLong(json, "center_x_q28"),
                    centerYQ28 = requireStrictLong(json, "center_y_q28"),
                    pixelStepQ28 = requireStrictLong(json, "pixel_step_q28"),
                    maxIterations = requireStrictInt(json, "max_iterations"),
                )
            } catch (exc: HandlerValidationException) {
                throw exc
            } catch (exc: Exception) {
                throw HandlerValidationException("Malformed Mandelbrot tile payload: ${exc.message}")
            }
        }

        private fun requireStrictInt(json: JSONObject, key: String): Int {
            val v = json.opt(key)
            val l = when (v) {
                is Byte -> v.toLong()
                is Short -> v.toLong()
                is Int -> v.toLong()
                is Long -> v
                is java.math.BigInteger -> {
                    if (v < java.math.BigInteger.valueOf(Int.MIN_VALUE.toLong()) ||
                        v > java.math.BigInteger.valueOf(Int.MAX_VALUE.toLong())
                    ) {
                        throw HandlerValidationException("Field '$key' overflows Int")
                    }
                    v.toLong()
                }
                else -> throw HandlerValidationException("Field '$key' must be an integer")
            }
            if (l < Int.MIN_VALUE || l > Int.MAX_VALUE) {
                throw HandlerValidationException("Field '$key' overflows Int")
            }
            return l.toInt()
        }

        private fun requireStrictLong(json: JSONObject, key: String): Long {
            val v = json.opt(key)
            return when (v) {
                is Byte -> v.toLong()
                is Short -> v.toLong()
                is Int -> v.toLong()
                is Long -> v
                is java.math.BigInteger -> {
                    if (v < java.math.BigInteger.valueOf(Long.MIN_VALUE) ||
                        v > java.math.BigInteger.valueOf(Long.MAX_VALUE)
                    ) {
                        throw HandlerValidationException("Field '$key' overflows Long")
                    }
                    v.toLong()
                }
                else -> throw HandlerValidationException("Field '$key' must be an integer")
            }
        }
    }
}

data class MandelbrotTileOutput(
    val tileIndex: Int,
    val offsetX: Int,
    val offsetY: Int,
    val tileWidth: Int,
    val tileHeight: Int,
    val maxIterations: Int,
    val encoding: String,
    val pixelCount: Int,
    val iterationsU16BeB64: String,
    val outputSha256: String,
) {
    fun toJson(): JSONObject = JSONObject()
        .put("tile_index", tileIndex)
        .put("offset_x", offsetX)
        .put("offset_y", offsetY)
        .put("tile_width", tileWidth)
        .put("tile_height", tileHeight)
        .put("max_iterations", maxIterations)
        .put("encoding", encoding)
        .put("pixel_count", pixelCount)
        .put("iterations_u16be_b64", iterationsU16BeB64)
        .put("output_sha256", outputSha256)
}

/**
 * Deterministic Q28 signed 64-bit integer Mandelbrot escape count.
 * Matches Python `services.execution.handlers.mandelbrot_escape_q28` bit-for-bit.
 */
fun mandelbrotEscapeQ28(cRe: Long, cIm: Long, maxIterations: Int): Int {
    var x = 0L
    var y = 0L
    for (iteration in 0 until maxIterations) {
        val xx = x * x
        val yy = y * y
        if (xx + yy > ESCAPE_RADIUS_SQ_Q56) {
            return iteration
        }
        val xy = x * y
        val xNext = ((xx - yy) shr 28) + cRe
        val yNext = (xy shr 27) + cIm
        x = xNext
        y = yNext
    }
    return maxIterations
}

fun sha256Prefixed(bytes: ByteArray): String {
    val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
    val hex = StringBuilder(digest.size * 2)
    for (b in digest) {
        val v = b.toInt() and 0xFF
        hex.append("0123456789abcdef"[v ushr 4])
        hex.append("0123456789abcdef"[v and 0x0F])
    }
    return "sha256:$hex"
}

fun computeMandelbrotTile(
    tile: MandelbrotTileInput,
    isCancelled: () -> Boolean = { false },
    onProgress: (Int) -> Unit = {},
): MandelbrotTileOutput {
    val pixelCount = tile.tileWidth * tile.tileHeight
    val raw = ByteArray(pixelCount * 2)
    val halfW = tile.imageWidth / 2
    val halfH = tile.imageHeight / 2
    var writePos = 0
    var lastReported = -1

    for (ly in 0 until tile.tileHeight) {
        if (isCancelled()) {
            throw CancellationException("Mandelbrot tile cancelled")
        }
        val py = tile.offsetY + ly
        val cIm = tile.centerYQ28 + (py - halfH).toLong() * tile.pixelStepQ28
        for (lx in 0 until tile.tileWidth) {
            val px = tile.offsetX + lx
            val cRe = tile.centerXQ28 + (px - halfW).toLong() * tile.pixelStepQ28
            val iters = mandelbrotEscapeQ28(cRe, cIm, tile.maxIterations)
            raw[writePos] = ((iters ushr 8) and 0xFF).toByte()
            raw[writePos + 1] = (iters and 0xFF).toByte()
            writePos += 2
        }
        val pct = ((ly + 1) * 100) / tile.tileHeight
        if (pct != lastReported) {
            lastReported = pct
            onProgress(pct)
        }
    }

    val digest = sha256Prefixed(raw)
    val encoded = Base64.getEncoder().encodeToString(raw)
    return MandelbrotTileOutput(
        tileIndex = tile.tileIndex,
        offsetX = tile.offsetX,
        offsetY = tile.offsetY,
        tileWidth = tile.tileWidth,
        tileHeight = tile.tileHeight,
        maxIterations = tile.maxIterations,
        encoding = "u16be_b64",
        pixelCount = pixelCount,
        iterationsU16BeB64 = encoded,
        outputSha256 = digest,
    )
}

data class HandlerExecutionResult(
    val outputJson: JSONObject,
    val outputSha256: String,
)

interface AndroidWorkloadHandler {
    val ref: HandlerRef
    fun execute(
        payload: JSONObject,
        isCancelled: () -> Boolean,
        onProgress: (Int) -> Unit,
    ): HandlerExecutionResult
}

class MandelbrotFixedPointHandler : AndroidWorkloadHandler {
    override val ref: HandlerRef = HandlerRef(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION)

    override fun execute(
        payload: JSONObject,
        isCancelled: () -> Boolean,
        onProgress: (Int) -> Unit,
    ): HandlerExecutionResult {
        val tile = MandelbrotTileInput.fromJson(payload)
        val out = computeMandelbrotTile(tile, isCancelled = isCancelled, onProgress = onProgress)
        return HandlerExecutionResult(out.toJson(), out.outputSha256)
    }
}

class AndroidHandlerRegistry {
    private val handlers = linkedMapOf<Pair<String, String>, AndroidWorkloadHandler>()

    fun register(handler: AndroidWorkloadHandler) {
        val key = handler.ref.handlerId to handler.ref.handlerVersion
        require(key !in handlers) { "Handler already registered: ${key.first}@${key.second}" }
        handlers[key] = handler
    }

    fun get(handlerId: String, handlerVersion: String): AndroidWorkloadHandler {
        return handlers[handlerId to handlerVersion]
            ?: throw UnknownHandlerException("Unsupported handler $handlerId@$handlerVersion")
    }

    fun supports(handlerId: String, handlerVersion: String): Boolean =
        (handlerId to handlerVersion) in handlers

    fun refs(): List<HandlerRef> = handlers.values.map { it.ref }

    companion object {
        fun defaultRegistry(): AndroidHandlerRegistry = AndroidHandlerRegistry().apply {
            register(MandelbrotFixedPointHandler())
        }
    }
}
