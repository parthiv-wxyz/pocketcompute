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
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.activity.viewModels
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.pocketcompute.androidworker.auth.WorkerAuthState
import com.pocketcompute.androidworker.connectivity.ConnectivityState
import com.pocketcompute.androidworker.connectivity.CoordinatorConnectivityViewModel
import com.pocketcompute.androidworker.execution.WorkerExecutionState
import com.pocketcompute.androidworker.ws.WorkerWebSocketState
import com.pocketcompute.androidworker.profile.AndroidCapabilityProfile

class MainActivity : ComponentActivity() {
    private val connectivityViewModel: CoordinatorConnectivityViewModel by viewModels()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            val profile by connectivityViewModel.capabilityProfile.collectAsState()
            PocketComputeWorkerApp(profile, connectivityViewModel)
        }
    }

    override fun onStart() {
        super.onStart()
        connectivityViewModel.onForeground()
    }

    override fun onStop() {
        if (!isChangingConfigurations) {
            connectivityViewModel.onBackground()
        }
        super.onStop()
    }
}

@Composable
private fun PocketComputeWorkerApp(profile: AndroidCapabilityProfile?, connectivityViewModel: CoordinatorConnectivityViewModel) {
    val connectionState by connectivityViewModel.state.collectAsState()
    val connectionError by connectivityViewModel.error.collectAsState()
    val monitoringEnabled by connectivityViewModel.monitoringEnabled.collectAsState()
    val authState by connectivityViewModel.authState.collectAsState()
    val authMessage by connectivityViewModel.authMessage.collectAsState()
    val workerNodeId by connectivityViewModel.workerNodeId.collectAsState()
    val sessionExpiresAt by connectivityViewModel.sessionExpiresAt.collectAsState()
    val verificationCode by connectivityViewModel.verificationCode.collectAsState()
    val coordinatorTrustRequired by connectivityViewModel.coordinatorTrustRequired.collectAsState()
    val pendingCoordinatorFingerprint by connectivityViewModel.pendingCoordinatorFingerprint.collectAsState()
    val wsState by connectivityViewModel.wsState.collectAsState()
    val wsMessage by connectivityViewModel.wsMessage.collectAsState()
    val wsLastHeartbeatAckAt by connectivityViewModel.wsLastHeartbeatAckAt.collectAsState()
    val coordinatorEndpoint by connectivityViewModel.coordinatorEndpoint.collectAsState()
    val executionEnabled by connectivityViewModel.executionEnabled.collectAsState()
    val executionState by connectivityViewModel.executionState.collectAsState()
    val executionProgress by connectivityViewModel.executionProgressPercent.collectAsState()
    val executionCompleted by connectivityViewModel.executionCompletedUnits.collectAsState()
    val executionFailed by connectivityViewModel.executionFailedUnits.collectAsState()
    val executionLastSha by connectivityViewModel.executionLastResultSha256.collectAsState()
    val executionMessage by connectivityViewModel.executionMessage.collectAsState()
    val statusSuffix = if (connectionState == ConnectivityState.DISCONNECTED && !monitoringEnabled) " (paused)" else ""
    MaterialTheme {
        Surface(modifier = Modifier.fillMaxSize()) {
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .verticalScroll(rememberScrollState())
                    .padding(20.dp),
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
                Text(
                    text = "Coordinator: $coordinatorEndpoint",
                    style = MaterialTheme.typography.bodySmall,
                )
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
                HorizontalDivider()
                Spacer(modifier = Modifier.height(12.dp))
                AuthTrustSection(
                    authState = authState,
                    workerNodeId = workerNodeId,
                    sessionExpiresAt = sessionExpiresAt,
                    verificationCode = verificationCode,
                    coordinatorTrustRequired = coordinatorTrustRequired,
                    pendingCoordinatorFingerprint = pendingCoordinatorFingerprint,
                    authMessage = authMessage,
                    wsState = wsState,
                    wsMessage = wsMessage,
                    wsLastHeartbeatAckAt = wsLastHeartbeatAckAt,
                    isConnected = connectionState == ConnectivityState.CONNECTED,
                    onRequestPairing = connectivityViewModel::requestPairing,
                    onCheckStatus = connectivityViewModel::checkPairingStatus,
                    onTrustCoordinator = connectivityViewModel::trustAndPinCoordinator,
                    onRenewSession = connectivityViewModel::renewSession,
                    onClearPairing = connectivityViewModel::clearLocalPairing,
                )
                Spacer(modifier = Modifier.height(16.dp))
                HorizontalDivider()
                Spacer(modifier = Modifier.height(12.dp))
                WorkloadExecutionSection(
                    handlerLabel = connectivityViewModel.executionHandlerLabel,
                    executionEnabled = executionEnabled,
                    executionState = executionState,
                    progressPercent = executionProgress,
                    completedUnits = executionCompleted,
                    failedUnits = executionFailed,
                    lastResultSha256 = executionLastSha,
                    message = executionMessage,
                    onToggleEnabled = { connectivityViewModel.setExecutionEnabled(!executionEnabled) },
                    onCancelWork = connectivityViewModel::cancelCurrentWork,
                )
                Spacer(modifier = Modifier.height(16.dp))
                HorizontalDivider()
                Spacer(modifier = Modifier.height(12.dp))
                if (profile != null) {
                    ProfileRow("Android", "${profile.osVersion} (API ${profile.apiLevel})")
                    ProfileRow("CPU architecture", profile.cpuArchitecture ?: "Unavailable")
                    ProfileRow("Logical processors", profile.logicalCores?.toString() ?: "Unavailable")
                    ProfileRow("CPU topology", profile.cpuTopology ?: "Unavailable")
                    ProfileRow("Memory", memoryText(profile))
                    ProfileRow("Storage available", bytesText(profile.storageFreeBytes))
                    ProfileRow("Battery", batteryText(profile))
                    ProfileRow("Thermal status", profile.thermalState ?: "Unavailable")
                    ProfileRow("GPU renderer", profile.gpuRenderer ?: "Unavailable (metadata only)")
                } else {
                    Text(text = "Loading capability profile...", style = MaterialTheme.typography.bodySmall)
                }
            }
        }
    }
}

@Composable
private fun WorkloadExecutionSection(
    handlerLabel: String,
    executionEnabled: Boolean,
    executionState: WorkerExecutionState,
    progressPercent: Int,
    completedUnits: Int,
    failedUnits: Int,
    lastResultSha256: String?,
    message: String?,
    onToggleEnabled: () -> Unit,
    onCancelWork: () -> Unit,
) {
    Text(text = "Workload Execution (CPU)", style = MaterialTheme.typography.titleMedium)
    Spacer(modifier = Modifier.height(4.dp))
    ProfileRow("Handler", handlerLabel)
    ProfileRow("Execution state", executionState.name)
    ProfileRow("Tile progress", "$progressPercent%")
    ProfileRow("Completed / Failed", "$completedUnits / $failedUnits")
    if (lastResultSha256 != null) {
        ProfileRow("Last result hash", lastResultSha256.take(27) + "...")
    }
    if (message != null) {
        Spacer(modifier = Modifier.height(2.dp))
        Text(text = message, style = MaterialTheme.typography.bodySmall)
    }
    Spacer(modifier = Modifier.height(8.dp))
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
        OutlinedButton(onClick = onToggleEnabled) {
            Text(text = if (executionEnabled) "Pause Work" else "Resume Work")
        }
        if (executionState == WorkerExecutionState.RUNNING) {
            OutlinedButton(onClick = onCancelWork) {
                Text(text = "Cancel Tile")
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
private fun AuthTrustSection(
    authState: WorkerAuthState,
    workerNodeId: String,
    sessionExpiresAt: String?,
    verificationCode: String?,
    coordinatorTrustRequired: Boolean,
    pendingCoordinatorFingerprint: String?,
    authMessage: String?,
    wsState: WorkerWebSocketState,
    wsMessage: String?,
    wsLastHeartbeatAckAt: String?,
    isConnected: Boolean,
    onRequestPairing: () -> Unit,
    onCheckStatus: () -> Unit,
    onTrustCoordinator: () -> Unit,
    onRenewSession: () -> Unit,
    onClearPairing: () -> Unit,
) {
    Text(text = "Application Trust & Auth", style = MaterialTheme.typography.titleMedium)
    Spacer(modifier = Modifier.height(4.dp))
    ProfileRow("Auth state", authState.name)
    ProfileRow("Worker ID", workerNodeId.take(16))
    if (authState == WorkerAuthState.AUTHENTICATED && sessionExpiresAt != null) {
        ProfileRow("Session expires", sessionExpiresAt)
    }
    if (authState == WorkerAuthState.PAIRING_PENDING && verificationCode != null) {
        Spacer(modifier = Modifier.height(6.dp))
        Text(
            text = "Verification code: $verificationCode",
            style = MaterialTheme.typography.titleLarge,
        )
        if (pendingCoordinatorFingerprint != null) {
            Text(
                text = "Coordinator fingerprint: ${pendingCoordinatorFingerprint.take(27)}...",
                style = MaterialTheme.typography.bodySmall,
            )
        }
        Text(
            text = "Confirm this code matches the Windows coordinator admin console before approving.",
            style = MaterialTheme.typography.bodySmall,
        )
    }
    if (coordinatorTrustRequired) {
        Spacer(modifier = Modifier.height(6.dp))
        Text(
            text = "Existing paired credentials preserved. Verify coordinator fingerprint before pinning:",
            style = MaterialTheme.typography.bodySmall,
        )
        if (pendingCoordinatorFingerprint != null) {
            Text(
                text = pendingCoordinatorFingerprint,
                style = MaterialTheme.typography.bodySmall,
            )
        }
        Spacer(modifier = Modifier.height(6.dp))
        Button(onClick = onTrustCoordinator, enabled = isConnected) {
            Text(text = "Trust & Pin Coordinator")
        }
    }
    if (authMessage != null) {
        Spacer(modifier = Modifier.height(2.dp))
        Text(text = authMessage, style = MaterialTheme.typography.bodySmall)
    }
    Spacer(modifier = Modifier.height(6.dp))
    Text(text = "WebSocket Control Channel", style = MaterialTheme.typography.titleSmall)
    ProfileRow("Control channel", formatWebSocketDisplayState(wsState))
    if (wsLastHeartbeatAckAt != null) {
        ProfileRow("Last heartbeat ack", wsLastHeartbeatAckAt)
    }
    if (wsMessage != null) {
        Text(text = wsMessage, style = MaterialTheme.typography.bodySmall)
    }
    Spacer(modifier = Modifier.height(8.dp))
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
        when (authState) {
            WorkerAuthState.UNPAIRED,
            WorkerAuthState.PAIRING_REJECTED,
            WorkerAuthState.SESSION_EXPIRED,
            WorkerAuthState.ACCESS_REVOKED,
            -> {
                Button(onClick = onRequestPairing, enabled = isConnected) {
                    Text(text = "Request Pairing")
                }
            }
            WorkerAuthState.PAIRING_PENDING -> {
                Button(onClick = onCheckStatus, enabled = isConnected) {
                    Text(text = "Check Status")
                }
            }
            WorkerAuthState.AUTHENTICATED -> {
                Button(onClick = onRenewSession, enabled = isConnected) {
                    Text(text = "Renew Session")
                }
            }
            WorkerAuthState.PAIRED,
            WorkerAuthState.AUTHENTICATING,
            -> Unit
        }
        if (authState == WorkerAuthState.PAIRING_PENDING ||
            authState == WorkerAuthState.PAIRED ||
            authState == WorkerAuthState.AUTHENTICATED ||
            authState == WorkerAuthState.SESSION_EXPIRED ||
            authState == WorkerAuthState.ACCESS_REVOKED
        ) {
            OutlinedButton(onClick = onClearPairing) {
                Text(text = "Clear Pairing")
            }
        }
    }
    Spacer(modifier = Modifier.height(6.dp))
    Text(
        text = "USB loopback HTTP (no TLS). Application trust requires explicit approval on the Windows coordinator.",
        style = MaterialTheme.typography.bodySmall,
    )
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

private fun formatWebSocketDisplayState(state: WorkerWebSocketState): String = when (state) {
    WorkerWebSocketState.CONNECTING -> "CONNECTING"
    WorkerWebSocketState.CONNECTED -> "CONNECTED"
    WorkerWebSocketState.RECONNECTING -> "RECONNECTING"
    WorkerWebSocketState.DISCONNECTED -> "DISCONNECTED"
    WorkerWebSocketState.AUTHENTICATION_REQUIRED,
    WorkerWebSocketState.AUTH_FAILED,
    WorkerWebSocketState.EXPIRED,
    WorkerWebSocketState.REVOKED,
    -> "AUTHENTICATION_REQUIRED (${state.name})"
}

private fun bytesText(bytes: Long?): String = bytes?.let { "${it / (1024 * 1024)} MiB" } ?: "Unavailable"
