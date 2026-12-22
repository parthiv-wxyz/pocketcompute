package com.pocketcompute.androidworker.profile

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse

class ProtocolCapabilityMapperTest {
    @Test
    fun mapsToSharedProtocolFieldNamesAndPreservesUnavailableOptionals() {
        val profile = AndroidCapabilityProfile(
            osName = "Android",
            osVersion = "12",
            apiLevel = 31,
            cpuArchitecture = "arm64-v8a",
            cpuModel = null,
            logicalCores = 8,
            physicalCores = null,
            cpuTopology = "0-7",
            totalMemoryBytes = 8_000,
            availableMemoryBytes = 3_000,
            storageFreeBytes = null,
            batteryPercent = null,
            charging = null,
            thermalState = null,
            gpuVendor = null,
            gpuRenderer = "Measured Renderer",
        )

        val fields = ProtocolCapabilityMapper.toSharedProtocolFields(profile)

        assertEquals("Android", fields["os_name"])
        assertEquals("arm64-v8a", fields["cpu_architecture"])
        assertEquals(8, fields["logical_cores"])
        assertEquals(3_000L, fields["available_memory_bytes"])
        assertEquals("Measured Renderer", fields["gpu_model"])
        assertEquals(null, fields["battery_percent"])
        assertEquals(listOf("android-cpu"), fields["runtimes"])
        assertFalse(fields.containsKey("gpu_compute_supported"))
        assertFalse(fields.containsKey("api_level"))
    }
}
