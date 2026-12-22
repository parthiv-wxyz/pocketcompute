package com.pocketcompute.androidworker.profile

/** Maps the Android snapshot to the field names of shared/protocol/models.py. */
object ProtocolCapabilityMapper {
    fun toSharedProtocolFields(profile: AndroidCapabilityProfile): Map<String, Any?> {
        profile.requireProtocolCompatible()
        return linkedMapOf(
            "os_name" to profile.osName,
            "os_version" to profile.osVersion,
            "cpu_architecture" to profile.cpuArchitecture,
            "cpu_model" to profile.cpuModel,
            "logical_cores" to profile.logicalCores,
            "physical_cores" to profile.physicalCores,
            "total_memory_bytes" to profile.totalMemoryBytes,
            "available_memory_bytes" to profile.availableMemoryBytes,
            "storage_free_bytes" to profile.storageFreeBytes,
            "gpu_vendor" to profile.gpuVendor,
            "gpu_model" to profile.gpuRenderer,
            "runtimes" to listOf("android-cpu"),
            "battery_percent" to profile.batteryPercent,
            "charging" to profile.charging,
            "thermal_state" to profile.thermalState,
            "transports" to emptyList<String>(),
        )
    }
}
