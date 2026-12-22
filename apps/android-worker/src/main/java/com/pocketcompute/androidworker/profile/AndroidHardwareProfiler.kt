package com.pocketcompute.androidworker.profile

import android.app.ActivityManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.opengl.EGL14
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLSurface
import android.opengl.GLES20
import android.os.Build
import android.os.PowerManager
import android.os.StatFs
import java.io.File

class AndroidHardwareProfiler(
    private val context: Context,
    private val gpuMetadataProvider: GpuMetadataProvider = EglGpuMetadataProvider(),
) : HardwareProfiler {
    override fun profile(): AndroidCapabilityProfile {
        val memoryInfo = ActivityManager.MemoryInfo()
        (context.getSystemService(Context.ACTIVITY_SERVICE) as? ActivityManager)?.getMemoryInfo(memoryInfo)
        val battery = readBattery()
        val gpu = runCatching { gpuMetadataProvider.read() }.getOrNull()
        val topology = readFirstNonBlank("/sys/devices/system/cpu/possible", "/sys/devices/system/cpu/present")

        return AndroidCapabilityProfile(
            osName = "Android",
            osVersion = Build.VERSION.RELEASE ?: "unknown",
            apiLevel = Build.VERSION.SDK_INT,
            cpuArchitecture = Build.SUPPORTED_ABIS.firstOrNull() ?: System.getProperty("os.arch"),
            cpuModel = readCpuModel(),
            logicalCores = Runtime.getRuntime().availableProcessors().takeIf { it > 0 },
            physicalCores = null,
            cpuTopology = topology,
            totalMemoryBytes = memoryInfo.totalMem.takeIf { it > 0 },
            availableMemoryBytes = memoryInfo.availMem.takeIf { it >= 0 },
            storageFreeBytes = runCatching { StatFs(context.filesDir.path).availableBytes }.getOrNull(),
            batteryPercent = BatteryStateMapper.percentage(battery.level, battery.scale),
            charging = BatteryStateMapper.charging(battery.status),
            thermalState = readThermalState(),
            gpuVendor = gpu?.vendor,
            gpuRenderer = gpu?.renderer,
            gpuComputeSupported = false,
        )
    }

    private fun readBattery(): BatterySnapshot {
        val intent = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            ?: return BatterySnapshot(null, null, null)
        return BatterySnapshot(
            level = intent.getIntExtra("level", -1).takeIf { it >= 0 },
            scale = intent.getIntExtra("scale", -1).takeIf { it > 0 },
            status = intent.getIntExtra("status", -1).takeIf { it >= 0 },
        )
    }

    private fun readThermalState(): String? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return null
        val powerManager = context.getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return null
        return ThermalStatusMapper.status(powerManager.currentThermalStatus)
    }

    private fun readCpuModel(): String? {
        return runCatching {
            File("/proc/cpuinfo").useLines { lines ->
                lines.firstNotNullOfOrNull { line ->
                    val separator = line.indexOf(':')
                    if (separator <= 0) return@firstNotNullOfOrNull null
                    val key = line.substring(0, separator).trim().lowercase()
                    if (key == "hardware" || key == "model name") line.substring(separator + 1).trim()
                    else null
                }?.takeIf { it.isNotBlank() }
            }
        }.getOrNull()
    }

    private fun readFirstNonBlank(vararg paths: String): String? = paths.firstNotNullOfOrNull { path ->
        runCatching { File(path).readText().trim().takeIf { it.isNotBlank() } }.getOrNull()
    }
}

/** Uses a temporary OpenGL ES 2 context only to read renderer metadata. */
class EglGpuMetadataProvider : GpuMetadataProvider {
    override fun read(): GpuMetadata? {
        var display: EGLDisplay? = null
        var context: EGLContext? = null
        var surface: EGLSurface? = null
        try {
            display = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
            if (display == null || display == EGL14.EGL_NO_DISPLAY) return null
            val version = IntArray(2)
            if (!EGL14.eglInitialize(display, version, 0, version, 1)) return null
            val configAttributes = intArrayOf(
                EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
                EGL14.EGL_SURFACE_TYPE, EGL14.EGL_PBUFFER_BIT,
                EGL14.EGL_RED_SIZE, 8, EGL14.EGL_GREEN_SIZE, 8,
                EGL14.EGL_BLUE_SIZE, 8, EGL14.EGL_NONE,
            )
            val configs = arrayOfNulls<EGLConfig>(1)
            val count = IntArray(1)
            if (!EGL14.eglChooseConfig(display, configAttributes, 0, configs, 0, 1, count, 0)) return null
            val config = configs[0] ?: return null
            val contextAttributes = intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE)
            context = EGL14.eglCreateContext(display, config, EGL14.EGL_NO_CONTEXT, contextAttributes, 0)
            if (context == null || context == EGL14.EGL_NO_CONTEXT) return null
            val surfaceAttributes = intArrayOf(EGL14.EGL_WIDTH, 1, EGL14.EGL_HEIGHT, 1, EGL14.EGL_NONE)
            surface = EGL14.eglCreatePbufferSurface(display, config, surfaceAttributes, 0)
            if (surface == null || surface == EGL14.EGL_NO_SURFACE) return null
            if (!EGL14.eglMakeCurrent(display, surface, surface, context)) return null
            return GpuMetadata(
                vendor = GLES20.glGetString(GLES20.GL_VENDOR),
                renderer = GLES20.glGetString(GLES20.GL_RENDERER),
            )
        } catch (_: RuntimeException) {
            return null
        } finally {
            if (display != null && display != EGL14.EGL_NO_DISPLAY) {
                EGL14.eglMakeCurrent(display, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
                if (surface != null && surface != EGL14.EGL_NO_SURFACE) EGL14.eglDestroySurface(display, surface)
                if (context != null && context != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(display, context)
                EGL14.eglTerminate(display)
            }
        }
    }
}
