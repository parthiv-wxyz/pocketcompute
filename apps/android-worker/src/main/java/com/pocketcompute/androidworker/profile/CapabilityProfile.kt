package com.pocketcompute.androidworker.profile

/** A read-only snapshot of measured Android device capabilities. */
data class AndroidCapabilityProfile(
    val osName: String,
    val osVersion: String,
    val apiLevel: Int,
    val cpuArchitecture: String?,
    val cpuModel: String?,
    val logicalCores: Int?,
    val physicalCores: Int?,
    val cpuTopology: String?,
    val totalMemoryBytes: Long?,
    val availableMemoryBytes: Long?,
    val storageFreeBytes: Long?,
    val batteryPercent: Double?,
    val charging: Boolean?,
    val thermalState: String?,
    val gpuVendor: String?,
    val gpuRenderer: String?,
    val gpuComputeSupported: Boolean = false,
) {
    /** Ensures the snapshot can be represented by the shared protocol profile. */
    fun requireProtocolCompatible(): AndroidCapabilityProfile {
        require(osName.isNotBlank()) { "osName is required" }
        require(osVersion.isNotBlank()) { "osVersion is required" }
        require(!cpuArchitecture.isNullOrBlank()) { "cpuArchitecture is required" }
        require(logicalCores != null && logicalCores >= 1) { "logicalCores must be positive" }
        require(totalMemoryBytes != null && totalMemoryBytes > 0) { "totalMemoryBytes must be positive" }
        require(availableMemoryBytes != null && availableMemoryBytes >= 0) {
            "availableMemoryBytes must be non-negative"
        }
        require(availableMemoryBytes <= totalMemoryBytes) {
            "availableMemoryBytes cannot exceed totalMemoryBytes"
        }
        require(batteryPercent == null || batteryPercent in 0.0..100.0) {
            "batteryPercent must be between 0 and 100"
        }
        require(!gpuComputeSupported) { "Android GPU compute is not supported in the initial release" }
        return this
    }
}

data class GpuMetadata(val vendor: String?, val renderer: String?)

data class BatterySnapshot(val level: Int?, val scale: Int?, val status: Int?)

object BatteryStateMapper {
    fun percentage(level: Int?, scale: Int?): Double? {
        if (level == null || scale == null || level < 0 || scale <= 0) return null
        return (level.toDouble() / scale.toDouble() * 100.0).coerceIn(0.0, 100.0)
    }

    // Android BatteryManager status values are stable public API constants.
    fun charging(status: Int?): Boolean? = when (status) {
        2, 5 -> true // BATTERY_STATUS_CHARGING, BATTERY_STATUS_FULL
        3, 4 -> false // BATTERY_STATUS_DISCHARGING, BATTERY_STATUS_NOT_CHARGING
        else -> null
    }
}

object ThermalStatusMapper {
    // Android PowerManager thermal status values are stable public API constants.
    fun status(code: Int?): String? = when (code) {
        0 -> "none"
        1 -> "light"
        2 -> "moderate"
        3 -> "severe"
        4 -> "critical"
        5 -> "emergency"
        6 -> "shutdown"
        else -> null
    }
}
