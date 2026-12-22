package com.pocketcompute.androidworker.profile

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNull

class CapabilityProfileTest {
    @Test
    fun batteryMappingHandlesValidAndUnavailableValues() {
        assertEquals(50.0, BatteryStateMapper.percentage(50, 100))
        assertEquals(100.0, BatteryStateMapper.percentage(120, 100))
        assertNull(BatteryStateMapper.percentage(null, 100))
        assertNull(BatteryStateMapper.percentage(50, 0))
        assertEquals(true, BatteryStateMapper.charging(2))
        assertEquals(true, BatteryStateMapper.charging(5))
        assertEquals(false, BatteryStateMapper.charging(3))
        assertNull(BatteryStateMapper.charging(1))
    }

    @Test
    fun thermalMappingCoversSupportedStatusesAndUnknownValues() {
        assertEquals("none", ThermalStatusMapper.status(0))
        assertEquals("moderate", ThermalStatusMapper.status(2))
        assertEquals("shutdown", ThermalStatusMapper.status(6))
        assertNull(ThermalStatusMapper.status(null))
        assertNull(ThermalStatusMapper.status(99))
    }

    @Test
    fun incompleteProfileIsRejectedInsteadOfInventingValues() {
        assertFailsWith<IllegalArgumentException> {
            validProfile(logicalCores = null).requireProtocolCompatible()
        }
        assertFailsWith<IllegalArgumentException> {
            validProfile(availableMemoryBytes = 2_001).requireProtocolCompatible()
        }
        assertFailsWith<IllegalArgumentException> {
            validProfile(batteryPercent = 101.0).requireProtocolCompatible()
        }
    }

    private fun validProfile(
        logicalCores: Int? = 8,
        availableMemoryBytes: Long? = 1_000,
        batteryPercent: Double? = 75.0,
    ) = AndroidCapabilityProfile(
        osName = "Android",
        osVersion = "14",
        apiLevel = 34,
        cpuArchitecture = "arm64-v8a",
        cpuModel = "Test CPU",
        logicalCores = logicalCores,
        physicalCores = null,
        cpuTopology = null,
        totalMemoryBytes = 2_000,
        availableMemoryBytes = availableMemoryBytes,
        storageFreeBytes = 3_000,
        batteryPercent = batteryPercent,
        charging = false,
        thermalState = "none",
        gpuVendor = "Test Vendor",
        gpuRenderer = "Test Renderer",
    )
}
