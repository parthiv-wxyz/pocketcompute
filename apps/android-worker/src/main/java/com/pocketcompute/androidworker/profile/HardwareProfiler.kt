package com.pocketcompute.androidworker.profile

interface HardwareProfiler {
    fun profile(): AndroidCapabilityProfile
}

interface GpuMetadataProvider {
    fun read(): GpuMetadata?
}

class UnavailableGpuMetadataProvider : GpuMetadataProvider {
    override fun read(): GpuMetadata? = null
}
