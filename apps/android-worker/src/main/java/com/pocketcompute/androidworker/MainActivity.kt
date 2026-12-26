package com.pocketcompute.androidworker

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.activity.viewModels
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.pocketcompute.androidworker.connectivity.ConnectivityState
import com.pocketcompute.androidworker.connectivity.CoordinatorConnectivityViewModel
import com.pocketcompute.androidworker.profile.AndroidCapabilityProfile
import com.pocketcompute.androidworker.profile.AndroidHardwareProfiler

class MainActivity : ComponentActivity() {
    private val connectivityViewModel: CoordinatorConnectivityViewModel by viewModels()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            val profile = remember { AndroidHardwareProfiler(applicationContext).profile() }
            PocketComputeWorkerApp(profile, connectivityViewModel)
        }
    }

    override fun onStart() {
        super.onStart()
        connectivityViewModel.onForeground()
    }

    override fun onStop() {
        connectivityViewModel.onBackground()
        super.onStop()
    }
}

@Composable
private fun PocketComputeWorkerApp(profile: AndroidCapabilityProfile, connectivityViewModel: CoordinatorConnectivityViewModel) {
    val connectionState by connectivityViewModel.state.collectAsState()
    val connectionError by connectivityViewModel.error.collectAsState()
    val monitoringEnabled by connectivityViewModel.monitoringEnabled.collectAsState()
    val statusSuffix = if (connectionState == ConnectivityState.DISCONNECTED && !monitoringEnabled) " (paused)" else ""
    MaterialTheme {
        Surface(modifier = Modifier.fillMaxSize()) {
            Column(
                modifier = Modifier.fillMaxSize().padding(20.dp),
                horizontalAlignment = Alignment.Start,
                verticalArrangement = Arrangement.Top,
            ) {
                Text(text = "PocketCompute Worker")
                Text(text = "CPU-only capability profile", style = MaterialTheme.typography.titleMedium)
                Spacer(modifier = Modifier.height(8.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(text = "USB coordinator: ${connectionState.name}$statusSuffix")
                    if (connectionState == ConnectivityState.CONNECTING || connectionState == ConnectivityState.RETRYING) {
                        Spacer(modifier = Modifier.width(8.dp))
                        CircularProgressIndicator(modifier = Modifier.size(16.dp), strokeWidth = 2.dp)
                    }
                }
                if (connectionError != null) {
                    Spacer(modifier = Modifier.height(4.dp))
                    Text(
                        text = "Error: $connectionError",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.error,
                    )
                }
                Spacer(modifier = Modifier.height(8.dp))
                ConnectionControls(
                    state = connectionState,
                    onConnect = connectivityViewModel::connect,
                    onDisconnect = connectivityViewModel::disconnect,
                )
                Spacer(modifier = Modifier.height(16.dp))
                ProfileRow("Android", "${profile.osVersion} (API ${profile.apiLevel})")
                ProfileRow("CPU architecture", profile.cpuArchitecture ?: "Unavailable")
                ProfileRow("Logical processors", profile.logicalCores?.toString() ?: "Unavailable")
                ProfileRow("CPU topology", profile.cpuTopology ?: "Unavailable")
                ProfileRow("Memory", memoryText(profile))
                ProfileRow("Storage available", bytesText(profile.storageFreeBytes))
                ProfileRow("Battery", batteryText(profile))
                ProfileRow("Thermal status", profile.thermalState ?: "Unavailable")
                ProfileRow("GPU renderer", profile.gpuRenderer ?: "Unavailable (metadata only)")
            }
        }
    }
}

@Composable
private fun ConnectionControls(
    state: ConnectivityState,
    onConnect: () -> Unit,
    onDisconnect: () -> Unit,
) {
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
        when (state) {
            ConnectivityState.CONNECTED -> {
                OutlinedButton(onClick = onDisconnect) {
                    Text(text = "Disconnect")
                }
            }
            ConnectivityState.DISCONNECTED -> {
                Button(onClick = onConnect) {
                    Text(text = "Connect")
                }
            }
            ConnectivityState.CONNECTING -> {
                Button(onClick = {}, enabled = false) {
                    Text(text = "Connecting...")
                }
                OutlinedButton(onClick = onDisconnect) {
                    Text(text = "Disconnect")
                }
            }
            ConnectivityState.RETRYING -> {
                Button(onClick = {}, enabled = false) {
                    Text(text = "Retrying...")
                }
                OutlinedButton(onClick = onDisconnect) {
                    Text(text = "Disconnect")
                }
            }
            ConnectivityState.FAILED -> {
                Button(onClick = onConnect) {
                    Text(text = "Retry")
                }
                OutlinedButton(onClick = onDisconnect) {
                    Text(text = "Disconnect")
                }
            }
        }
    }
}

@Composable
private fun ProfileRow(label: String, value: String) {
    Row(modifier = Modifier.fillMaxWidth().padding(vertical = 3.dp)) {
        Text(text = "$label: ", style = MaterialTheme.typography.bodyMedium)
        Text(text = value, style = MaterialTheme.typography.bodyMedium)
    }
}

private fun memoryText(profile: AndroidCapabilityProfile): String = when {
    profile.totalMemoryBytes == null || profile.availableMemoryBytes == null -> "Unavailable"
    else -> "${bytesText(profile.availableMemoryBytes)} available / ${bytesText(profile.totalMemoryBytes)} total"
}

private fun batteryText(profile: AndroidCapabilityProfile): String {
    val percent = profile.batteryPercent?.let { "${it.toInt()}%" } ?: "Unavailable"
    val charging = when (profile.charging) {
        true -> "charging"
        false -> "not charging"
        null -> "charging state unavailable"
    }
    return "$percent, $charging"
}

private fun bytesText(bytes: Long?): String = bytes?.let { "${it / (1024 * 1024)} MiB" } ?: "Unavailable"
