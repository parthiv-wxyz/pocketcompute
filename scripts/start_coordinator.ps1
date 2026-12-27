<#
.SYNOPSIS
    Starts the PocketCompute Windows coordinator safely with USB ADB readiness checks.

.DESCRIPTION
    Resolves the project Python virtual environment (.venv\Scripts\python.exe preferred),
    checks coordinator port occupancy without terminating existing processes, reuses
    services.coordinator.adb.discover_adb_config(), displays ADB device states, optionally
    ensures USB reverse forwarding for the configured port, generates an in-memory 256-bit
    CSPRNG admin token passed only via POCKETCOMPUTE_ADMIN_TOKEN, launches
    `python -m services.coordinator`, waits for HTTP 200 on /health, and cleans up
    environment variables and the child process on exit.

    Compatible with Windows PowerShell 5.1+. Dot-sourcing loads helper functions only
    without starting the coordinator or changing the working directory.

.PARAMETER HostAddress
    Bind address for the coordinator (default: 127.0.0.1).

.PARAMETER Port
    TCP port for the worker-facing coordinator listener (default: 8000).

.PARAMETER AdminPort
    TCP port for the loopback-only admin listener (default: 8001). Never exposed via ADB reverse.

.PARAMETER Serial
    Optional explicit Android device serial (overrides POCKETCOMPUTE_ADB_SERIAL).

.PARAMETER SkipReverse
    Skip configuring `adb reverse` before launch.

.PARAMETER SkipAppLaunch
    Skip automatically launching the Android worker app after the coordinator is healthy.

.PARAMETER DryRun
    Run discovery and validation checks without modifying PATH, starting the ADB daemon,
    configuring reverse mappings, launching the Android app, or starting the coordinator.

.PARAMETER NoStart
    Run preflight checks (and optional reverse forwarding) without starting the coordinator.

.PARAMETER HealthTimeoutSeconds
    Seconds to wait for GET /health to return HTTP 200 (default: 20).
#>
[CmdletBinding()]
param(
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 8000,
    [int]$AdminPort = 8001,
    [string]$Serial = "",
    [switch]$SkipReverse,
    [switch]$SkipAppLaunch,
    [switch]$DryRun,
    [switch]$NoStart,
    [int]$HealthTimeoutSeconds = 20
)

$ErrorActionPreference = "Stop"

function New-PocketComputeAdminToken {
    [CmdletBinding()]
    param()

    $randomBytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($randomBytes)
    }
    finally {
        $rng.Dispose()
    }
    return [Convert]::ToBase64String($randomBytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

function Resolve-PocketComputePython {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$ProjectRoot
    )

    $venvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    $pythonExe = $null
    $source = $null

    if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
        $pythonExe = $venvPython
        $source = "venv"
    }
    else {
        $pathCmd = Get-Command python -ErrorAction SilentlyContinue
        if ($pathCmd -and $pathCmd.Source) {
            $pythonExe = $pathCmd.Source
            $source = "PATH"
        }
    }

    if (-not $pythonExe) {
        throw "Python executable not found. Create .venv or install Python 3.15.2 on PATH."
    }

    $versionOutput = & $pythonExe --version 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to execute Python at '$pythonExe'."
    }
    $versionText = ($versionOutput | Out-String).Trim()
    $isExpectedMajorMinor = $versionText -match '\b3\.15\.'

    $pushed = $false
    try {
        Push-Location -LiteralPath $ProjectRoot
        $pushed = $true
        $depCheck = & $pythonExe -c "import fastapi, uvicorn, pydantic, services.coordinator" 2>&1
        if ($LASTEXITCODE -ne 0) {
            $depError = ($depCheck | Out-String).Trim()
            throw "Required coordinator dependencies are missing in '$pythonExe' ($versionText). $depError"
        }
    }
    finally {
        if ($pushed) {
            Pop-Location
        }
    }

    return [PSCustomObject]@{
        Executable           = $pythonExe
        Version              = $versionText
        Source               = $source
        IsExpectedMajorMinor = [bool]$isExpectedMajorMinor
    }
}

function Get-PocketComputePortOwner {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [int]$Port
    )

    $ownerPid = $null
    $source = $null

    try {
        $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop)
        if ($listeners.Count -gt 0) {
            $ownerPid = [int]$listeners[0].OwningProcess
            $source = "Get-NetTCPConnection"
        }
    }
    catch {
        # Fallback to netstat when Get-NetTCPConnection is unavailable or throws.
        $netstatLines = & netstat -ano -p TCP 2>$null
        $portPattern = ":{0}\s+.*\s+LISTENING\s+(\d+)\s*$" -f $Port
        foreach ($line in $netstatLines) {
            if ($line -match $portPattern) {
                $ownerPid = [int]$Matches[1]
                $source = "netstat"
                break
            }
        }
    }

    if ($null -eq $ownerPid) {
        return $null
    }

    $processName = "unknown"
    try {
        $proc = Get-Process -Id $ownerPid -ErrorAction Stop
        if ($proc -and $proc.ProcessName) {
            $processName = $proc.ProcessName
        }
    }
    catch {
        $processName = "unknown"
    }

    return [PSCustomObject]@{
        Port        = $Port
        Pid         = $ownerPid
        ProcessName = $processName
        Source      = $source
    }
}

function Resolve-PocketComputeAdb {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$ProjectRoot,
        [Parameter(Mandatory = $true)]
        [string]$PythonExe
    )

    $pyScript = @'
import json
import sys

project_root = sys.argv[1]
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from services.coordinator.adb import AdbConfigurationError, AdbError, discover_adb_config

try:
    _cfg, discovery = discover_adb_config()
except (AdbConfigurationError, ValueError) as exc:
    print(json.dumps({"ok": False, "configuration_error": True, "error": str(exc)}))
except AdbError as exc:
    print(json.dumps({"ok": False, "configuration_error": False, "error": str(exc)}))
else:
    print(json.dumps({
        "ok": True,
        "executable": discovery.executable,
        "source": discovery.source,
        "version": discovery.version,
    }))
'@

    $prevEap = $ErrorActionPreference
    $rawOutput = @()
    $pyExitCode = 1
    try {
        $ErrorActionPreference = "Continue"
        $rawOutput = @($pyScript | & $PythonExe - $ProjectRoot 2>&1)
        $pyExitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $prevEap
    }
    if ($pyExitCode -ne 0) {
        $detail = ($rawOutput | ForEach-Object { $_.ToString() } | Out-String).Trim()
        throw "ADB discovery invocation failed: $detail"
    }

    $stdoutLines = @($rawOutput | Where-Object { -not ($_ -is [System.Management.Automation.ErrorRecord]) })
    $jsonLine = ($stdoutLines | Select-Object -Last 1)
    if (-not $jsonLine) {
        throw "ADB discovery returned empty output."
    }

    $parsed = ([string]$jsonLine) | ConvertFrom-Json
    if (-not $parsed.ok) {
        if ($parsed.configuration_error) {
            throw "Invalid explicit ADB configuration (POCKETCOMPUTE_ADB_PATH): $($parsed.error)"
        }
        return $null
    }

    return [PSCustomObject]@{
        Executable = [string]$parsed.executable
        Source     = [string]$parsed.source
        Version    = [string]$parsed.version
    }
}

function Test-AdbSerial {
    param([string]$Serial)
    if ([string]::IsNullOrWhiteSpace($Serial)) {
        return $false
    }
    if ($Serial.StartsWith("-") -or $Serial.Contains("..")) {
        return $false
    }
    return ($Serial -match '^[A-Za-z0-9_.:-]+$')
}

function ConvertFrom-AdbDevicesOutput {
    [CmdletBinding()]
    param(
        [AllowEmptyCollection()]
        [string[]]$Lines = @()
    )

    $results = @()
    if ($null -eq $Lines) {
        return $results
    }

    foreach ($line in $Lines) {
        if ([string]::IsNullOrWhiteSpace($line)) {
            continue
        }
        $trimmed = $line.Trim()
        if ($trimmed -eq "List of devices attached") {
            continue
        }
        if ($trimmed.StartsWith("*")) {
            continue
        }
        $parts = $trimmed -split '\s+'
        if ($parts.Length -lt 2) {
            continue
        }
        $deviceSerial = $parts[0]
        if (-not (Test-AdbSerial $deviceSerial)) {
            continue
        }
        $rawState = $parts[1].ToLowerInvariant()
        $normalizedState = "unknown"
        if ($rawState -eq "device" -or $rawState -eq "unauthorized" -or $rawState -eq "offline") {
            $normalizedState = $rawState
        }
        $results += [PSCustomObject]@{
            Serial = $deviceSerial
            State  = $normalizedState
            Raw    = $trimmed
        }
    }

    return ,$results
}

function Test-AdbSocketSpec {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) {
        return $false
    }
    $prefixes = @("tcp:", "localabstract:", "localreserved:", "localfilesystem:", "jdwp:", "vsock:")
    foreach ($prefix in $prefixes) {
        if ($Value.StartsWith($prefix)) {
            return $true
        }
    }
    return $false
}

function Invoke-PocketComputeReverseForward {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$AdbPath,
        [AllowEmptyCollection()]
        [object[]]$Devices = @(),
        [Parameter(Mandatory = $true)]
        [int]$Port,
        [string]$SelectedSerial = "",
        [switch]$DryRun
    )

    $authorized = @()
    if ($null -ne $Devices) {
        $authorized = @($Devices | Where-Object { $_.State -eq "device" })
    }

    $targetSerial = $null
    $explicit = $SelectedSerial.Trim()

    if ($explicit) {
        if (-not (Test-AdbSerial $explicit)) {
            Write-Warning "Selected Android serial '$explicit' is invalid; skipping reverse forwarding."
            return [PSCustomObject]@{ Status = "skipped"; Serial = $explicit; Reason = "invalid_serial" }
        }
        $match = $null
        foreach ($d in $Devices) {
            if ($d.Serial -eq $explicit) {
                $match = $d
                break
            }
        }
        if ($null -eq $match) {
            Write-Warning "Selected Android device '$explicit' is not connected."
            return [PSCustomObject]@{ Status = "skipped"; Serial = $explicit; Reason = "selected_not_connected" }
        }
        if ($match.State -ne "device") {
            Write-Warning "Selected Android device '$explicit' is in state '$($match.State)'; skipping reverse forwarding."
            return [PSCustomObject]@{ Status = "skipped"; Serial = $explicit; Reason = "selected_$($match.State)" }
        }
        $targetSerial = $match.Serial
    }
    else {
        if ($authorized.Count -eq 0) {
            Write-Warning "No authorized Android devices connected; skipping reverse forwarding."
            return [PSCustomObject]@{ Status = "skipped"; Serial = $null; Reason = "no_authorized_device" }
        }
        if ($authorized.Count -gt 1) {
            Write-Warning "Multiple authorized Android devices detected. Pass -Serial or set POCKETCOMPUTE_ADB_SERIAL; skipping reverse forwarding."
            return [PSCustomObject]@{ Status = "skipped"; Serial = $null; Reason = "multiple_authorized_devices" }
        }
        $targetSerial = $authorized[0].Serial
    }

    $expectedSpec = "tcp:$Port"
    $listOutput = @(& $AdbPath -s $targetSerial reverse --list 2>&1)
    if ($LASTEXITCODE -eq 0) {
        foreach ($line in $listOutput) {
            $fields = ($line | Out-String).Trim() -split '\s+'
            $sockets = @($fields | Where-Object { Test-AdbSocketSpec $_ })
            if ($sockets.Count -ge 2) {
                $localSpec = $sockets[$sockets.Count - 2]
                $remoteSpec = $sockets[$sockets.Count - 1]
                if ($localSpec -eq $expectedSpec -and $remoteSpec -eq $expectedSpec) {
                    Write-Host "[OK] Preserved existing reverse mapping $expectedSpec -> $expectedSpec on $targetSerial" -ForegroundColor Green
                    return [PSCustomObject]@{ Status = "preserved"; Serial = $targetSerial; Reason = "already_mapped" }
                }
            }
        }
    }

    if ($DryRun) {
        Write-Host "[DryRun] Would run: $AdbPath -s $targetSerial reverse $expectedSpec $expectedSpec" -ForegroundColor Cyan
        return [PSCustomObject]@{ Status = "dry_run"; Serial = $targetSerial; Reason = "dry_run" }
    }

    $revOut = & $AdbPath -s $targetSerial reverse $expectedSpec $expectedSpec 2>&1
    if ($LASTEXITCODE -ne 0) {
        $detail = ($revOut | Out-String).Trim()
        Write-Warning "USB reverse forwarding failed for '$targetSerial': $detail"
        return [PSCustomObject]@{ Status = "failed"; Serial = $targetSerial; Reason = "adb_reverse_failed" }
    }

    Write-Host "[OK] USB reverse forwarding configured: $expectedSpec -> $expectedSpec on $targetSerial" -ForegroundColor Green
    return [PSCustomObject]@{ Status = "configured"; Serial = $targetSerial; Reason = "ok" }
}

function Test-AndroidPackageName {
    param([string]$PackageName)
    if ([string]::IsNullOrWhiteSpace($PackageName)) {
        return $false
    }
    return ($PackageName -match '^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$')
}

function Invoke-PocketComputeAndroidAppLaunch {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$AdbPath,
        [AllowEmptyCollection()]
        [object[]]$Devices = @(),
        [string]$SelectedSerial = "",
        [string]$PackageName = "com.pocketcompute.androidworker"
    )

    if (-not (Test-AndroidPackageName $PackageName)) {
        Write-Warning "Invalid Android package name '$PackageName'; skipping automatic app launch."
        return [PSCustomObject]@{ Status = "skipped"; Serial = $null; Reason = "invalid_package_name" }
    }

    # Only launch on a device that has completed USB-debugging authorization.
    $authorized = @()
    if ($null -ne $Devices) {
        $authorized = @($Devices | Where-Object { $_.State -eq "device" })
    }

    $targetSerial = $null
    $explicit = $SelectedSerial.Trim()

    if ($explicit) {
        if (-not (Test-AdbSerial $explicit)) {
            Write-Warning "Selected Android serial '$explicit' is invalid; skipping automatic app launch."
            return [PSCustomObject]@{ Status = "skipped"; Serial = $explicit; Reason = "invalid_serial" }
        }
        $match = $null
        foreach ($device in $authorized) {
            if ($device.Serial -eq $explicit) {
                $match = $device
                break
            }
        }
        if ($null -eq $match) {
            Write-Warning "Cannot launch PocketCompute: selected device '$explicit' is not connected and authorized."
            return [PSCustomObject]@{ Status = "skipped"; Serial = $explicit; Reason = "selected_device_unavailable" }
        }
        $targetSerial = $match.Serial
    }
    elseif ($authorized.Count -eq 1) {
        $targetSerial = $authorized[0].Serial
    }
    elseif ($authorized.Count -eq 0) {
        Write-Host "[INFO] No authorized Android device available; skipping mobile app launch." -ForegroundColor Yellow
        return [PSCustomObject]@{ Status = "skipped"; Serial = $null; Reason = "no_authorized_device" }
    }
    else {
        Write-Warning "Multiple authorized Android devices detected. Set -Serial or POCKETCOMPUTE_ADB_SERIAL to select one; skipping automatic app launch."
        return [PSCustomObject]@{ Status = "skipped"; Serial = $null; Reason = "multiple_authorized_devices" }
    }

    # PowerShell 7 can promote native stderr into an error record. ADB may emit
    # harmless diagnostics on stderr, so preserve the caller preference locally.
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"

        Write-Host "`nChecking PocketCompute Android app on $targetSerial..." -ForegroundColor Cyan
        $packageOutput = @(& $AdbPath -s $targetSerial shell pm path $PackageName 2>&1)
        $packageExitCode = $LASTEXITCODE
        $packageLines = @($packageOutput | ForEach-Object { ([string]$_).Trim() })
        $hasPackage = @($packageLines | Where-Object { $_ -match '^package:' }).Count -gt 0

        if ($packageExitCode -ne 0 -or -not $hasPackage) {
            Write-Warning "PocketCompute Android app '$PackageName' is not installed on '$targetSerial'. Install the Android worker APK, then run the coordinator again."
            return [PSCustomObject]@{ Status = "skipped"; Serial = $targetSerial; Reason = "app_not_installed" }
        }

        Write-Host "[OK] PocketCompute Android app is installed on $targetSerial." -ForegroundColor Green
        Write-Host "Launching PocketCompute Android app..." -ForegroundColor Cyan

        $launchOutput = @(
            & $AdbPath -s $targetSerial shell monkey `
                -p $PackageName `
                -c android.intent.category.LAUNCHER 1 2>&1
        )
        $launchExitCode = $LASTEXITCODE

        if ($launchExitCode -ne 0) {
            $detail = ($launchOutput | Out-String).Trim()
            Write-Warning "Could not launch PocketCompute on '$targetSerial'. ADB output: $detail"
            return [PSCustomObject]@{ Status = "failed"; Serial = $targetSerial; Reason = "launch_failed" }
        }

        $launchText = ($launchOutput | Out-String).Trim()
        if ($launchText -match 'No activities found|monkey aborted') {
            Write-Warning "PocketCompute is installed, but Android did not find a launchable activity. Check the Android launcher activity and manifest. $launchText"
            return [PSCustomObject]@{ Status = "failed"; Serial = $targetSerial; Reason = "no_launcher_activity" }
        }

        Write-Host "[OK] PocketCompute Android app launch requested on $targetSerial." -ForegroundColor Green
        return [PSCustomObject]@{ Status = "launched"; Serial = $targetSerial; Reason = "ok" }
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
}

function Wait-PocketComputeHealth {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$HealthUrl,
        [Parameter(Mandatory = $false)]
        $Process = $null,
        [int]$TimeoutSeconds = 20
    )

    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($null -ne $Process -and $Process.HasExited) {
            return $false
        }
        try {
            $resp = Invoke-WebRequest -Uri $HealthUrl -Method Get -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
            if ($resp.StatusCode -eq 200) {
                return $true
            }
        }
        catch {
            # Coordinator not ready yet; keep polling until deadline or premature exit.
        }
        Start-Sleep -Milliseconds 250
    }
    return $false
}

function Clear-PocketComputeStartupEnv {
    [CmdletBinding()]
    param(
        [hashtable]$SavedEnv = @{}
    )

    Remove-Item Env:POCKETCOMPUTE_ADMIN_TOKEN -ErrorAction SilentlyContinue
    if ($null -eq $SavedEnv) {
        return
    }
    foreach ($name in $SavedEnv.Keys) {
        $original = $SavedEnv[$name]
        if ($null -eq $original) {
            Remove-Item -Path ("Env:" + $name) -ErrorAction SilentlyContinue
        }
        else {
            Set-Item -Path ("Env:" + $name) -Value ([string]$original)
        }
    }
}

function Test-LoopbackHost {
    param([string]$Value)
    $normalized = $Value.Trim().ToLowerInvariant()
    if ($normalized -eq "localhost" -or $normalized -eq "127.0.0.1" -or $normalized -eq "::1" -or $normalized -eq "[::1]") {
        return $true
    }
    $parsedIp = $null
    if ([System.Net.IPAddress]::TryParse($Value.Trim(), [ref]$parsedIp)) {
        return [System.Net.IPAddress]::IsLoopback($parsedIp)
    }
    return $false
}

if ($MyInvocation.InvocationName -ne '.') {
    $exitCode = 0
    $savedEnv = @{
        "POCKETCOMPUTE_HOST"       = [Environment]::GetEnvironmentVariable("POCKETCOMPUTE_HOST", "Process")
        "POCKETCOMPUTE_PORT"       = [Environment]::GetEnvironmentVariable("POCKETCOMPUTE_PORT", "Process")
        "POCKETCOMPUTE_ADMIN_HOST" = [Environment]::GetEnvironmentVariable("POCKETCOMPUTE_ADMIN_HOST", "Process")
        "POCKETCOMPUTE_ADMIN_PORT" = [Environment]::GetEnvironmentVariable("POCKETCOMPUTE_ADMIN_PORT", "Process")
        "POCKETCOMPUTE_USB_PORT"   = [Environment]::GetEnvironmentVariable("POCKETCOMPUTE_USB_PORT", "Process")
        "POCKETCOMPUTE_ADB_SERIAL" = [Environment]::GetEnvironmentVariable("POCKETCOMPUTE_ADB_SERIAL", "Process")
    }
    $coordinatorProcess = $null
    $pushedRoot = $false

    try {
        do {
            if ([string]::IsNullOrWhiteSpace($HostAddress)) {
                throw "HostAddress must not be empty."
            }
            if (-not (Test-LoopbackHost $HostAddress)) {
                throw "HostAddress '$HostAddress' is not loopback. Local USB development transport requires loopback binding (127.0.0.1, ::1, or localhost)."
            }
            if ($Port -lt 1 -or $Port -gt 65535) {
                throw "Port must be between 1 and 65535."
            }
            if ($AdminPort -lt 1 -or $AdminPort -gt 65535) {
                throw "AdminPort must be between 1 and 65535."
            }
            if ($AdminPort -eq $Port) {
                throw "AdminPort ($AdminPort) must be different from Port ($Port)."
            }
            if ($HealthTimeoutSeconds -lt 1) {
                throw "HealthTimeoutSeconds must be a positive integer."
            }

            $projectRoot = Split-Path -Parent $PSScriptRoot
            Push-Location -LiteralPath $projectRoot
            $pushedRoot = $true

            Write-Host "`n========================================" -ForegroundColor Cyan
            Write-Host "       POCKETCOMPUTE COORDINATOR" -ForegroundColor Cyan
            Write-Host "========================================`n" -ForegroundColor Cyan

            # 1. Python environment & dependencies
            $pythonInfo = Resolve-PocketComputePython -ProjectRoot $projectRoot
            Write-Host "[OK] Python ($($pythonInfo.Source)): $($pythonInfo.Version) [$($pythonInfo.Executable)]" -ForegroundColor Green
            if (-not $pythonInfo.IsExpectedMajorMinor) {
                Write-Warning "Expected Python 3.15.x (project baseline: 3.15.2); detected '$($pythonInfo.Version)'."
            }

            # 2. Check coordinator worker and admin port occupancy BEFORE adb reverse or starting coordinator
            $portOwner = Get-PocketComputePortOwner -Port $Port
            if ($null -ne $portOwner) {
                Write-Host "[ERROR] Worker port $Port is already in use by PID $($portOwner.Pid) ($($portOwner.ProcessName))." -ForegroundColor Red
                Write-Host "        Detected via $($portOwner.Source). This script will NOT terminate existing processes." -ForegroundColor Yellow
                Write-Host "        Stop the occupying process manually or pass a different -Port value." -ForegroundColor Yellow
                $exitCode = 1
                break
            }
            Write-Host "[OK] Worker port $Port is available." -ForegroundColor Green

            $adminPortOwner = Get-PocketComputePortOwner -Port $AdminPort
            if ($null -ne $adminPortOwner) {
                Write-Host "[ERROR] Admin port $AdminPort is already in use by PID $($adminPortOwner.Pid) ($($adminPortOwner.ProcessName))." -ForegroundColor Red
                Write-Host "        Detected via $($adminPortOwner.Source). This script will NOT terminate existing processes." -ForegroundColor Yellow
                Write-Host "        Stop the occupying process manually or pass a different -AdminPort value." -ForegroundColor Yellow
                $exitCode = 1
                break
            }
            Write-Host "[OK] Admin port $AdminPort is available." -ForegroundColor Green

            # 3. ADB discovery reusing services.coordinator.adb.discover_adb_config()
            $adbInfo = Resolve-PocketComputeAdb -ProjectRoot $projectRoot -PythonExe $pythonInfo.Executable

            $setupAdbScript = Join-Path $PSScriptRoot "setup_adb_path.ps1"
            if ([string]::IsNullOrWhiteSpace($env:POCKETCOMPUTE_ADB_PATH) -and -not (Get-Command adb -ErrorAction SilentlyContinue) -and (Test-Path -LiteralPath $setupAdbScript -PathType Leaf)) {
                try {
                    if ($DryRun -or $NoStart) {
                        & $setupAdbScript -DryRun -SkipDeviceCheck | Out-Host
                    }
                    else {
                        . $setupAdbScript -SkipDeviceCheck | Out-Host
                    }
                }
                catch {
                    Write-Warning "Optional setup_adb_path.ps1 check did not complete: $($_.Exception.Message)"
                }
            }

            $devices = @()
            $effectiveSerial = $Serial.Trim()
            if (-not $effectiveSerial -and $env:POCKETCOMPUTE_ADB_SERIAL) {
                $effectiveSerial = $env:POCKETCOMPUTE_ADB_SERIAL.Trim()
            }
            if ($effectiveSerial -and -not (Test-AdbSerial $effectiveSerial)) {
                throw "Invalid ADB serial identifier '$effectiveSerial'."
            }

            if ($null -eq $adbInfo) {
                Write-Warning "ADB not found. USB Android connectivity will remain unavailable until Platform-Tools is installed."
            }
            else {
                Write-Host "[OK] ADB ($($adbInfo.Source)): $($adbInfo.Executable) [$($adbInfo.Version)]" -ForegroundColor Green
                $previousAdbPreference = $ErrorActionPreference
                try {
                    $ErrorActionPreference = "Continue"
                    $adbVersionOutput = @(& $adbInfo.Executable version 2>&1)
                    $adbVersionExitCode = $LASTEXITCODE
                }
                finally {
                    $ErrorActionPreference = $previousAdbPreference
                }
                foreach ($line in $adbVersionOutput) {
                    Write-Host ([string]$line)
                }
                if ($adbVersionExitCode -ne 0) {
                    throw "ADB version check failed."
                }

                if ($DryRun) {
                    Write-Host "[DryRun] Skipping ADB server initialization ('adb start-server'), device enumeration, and reverse forwarding." -ForegroundColor Cyan
                }
                else {
                    # Start or reuse the ADB server before asking it for connected devices.
                    # A fresh ADB server normally prints "daemon not running; starting now";
                    # that message is informational and must not terminate PowerShell.
                    Write-Host "`nInitializing ADB server..." -ForegroundColor Cyan
                    $previousAdbPreference = $ErrorActionPreference
                    try {
                        $ErrorActionPreference = "Continue"
                        $adbStartOutput = @(& $adbInfo.Executable start-server 2>&1)
                        $adbStartExitCode = $LASTEXITCODE
                    }
                    finally {
                        $ErrorActionPreference = $previousAdbPreference
                    }

                    foreach ($line in $adbStartOutput) {
                        Write-Host ([string]$line)
                    }
                    if ($adbStartExitCode -ne 0) {
                        $adbStartError = ($adbStartOutput | ForEach-Object { [string]$_ } | Out-String).Trim()
                        throw "ADB server initialization failed (exit code $adbStartExitCode): $adbStartError"
                    }
                    Write-Host "[OK] ADB server is running or was started successfully." -ForegroundColor Green

                    Write-Host "`nChecking Android devices..." -ForegroundColor Cyan
                    $previousAdbPreference = $ErrorActionPreference
                    try {
                        $ErrorActionPreference = "Continue"
                        $rawDevices = @(& $adbInfo.Executable devices -l 2>&1)
                        $devicesExitCode = $LASTEXITCODE
                    }
                    finally {
                        $ErrorActionPreference = $previousAdbPreference
                    }
                    if ($devicesExitCode -ne 0) {
                        $devErr = ($rawDevices | ForEach-Object { [string]$_ } | Out-String).Trim()
                        throw "ADB device discovery failed: $devErr"
                    }

                    $devices = ConvertFrom-AdbDevicesOutput -Lines $rawDevices
                    if ($devices.Count -eq 0) {
                        Write-Host "[INFO] No Android devices connected." -ForegroundColor Yellow
                    }
                    else {
                        foreach ($dev in $devices) {
                            switch ($dev.State) {
                                "device" { Write-Host "[OK] Authorized device: $($dev.Raw)" -ForegroundColor Green }
                                "unauthorized" { Write-Host "[WARNING] Unauthorized device (approve USB debugging on phone): $($dev.Raw)" -ForegroundColor Yellow }
                                "offline" { Write-Host "[WARNING] Offline device: $($dev.Raw)" -ForegroundColor Yellow }
                                default { Write-Host "[WARNING] Unknown device state: $($dev.Raw)" -ForegroundColor Yellow }
                            }
                        }
                    }

                    if ($SkipReverse) {
                        Write-Host "[INFO] Skipping ADB reverse forwarding (-SkipReverse)." -ForegroundColor Gray
                    }
                    else {
                        [void](Invoke-PocketComputeReverseForward -AdbPath $adbInfo.Executable -Devices $devices -Port $Port -SelectedSerial $effectiveSerial -DryRun:$DryRun)
                    }
                }
            }

            $displayHost = $HostAddress.Trim()
            $urlHost = if ($displayHost.Contains(":") -and -not $displayHost.StartsWith("[")) { "[$displayHost]" } else { $displayHost }
            $baseUrl = "http://${urlHost}:$Port"
            $adminBaseUrl = "http://${urlHost}:$AdminPort"
            $healthUrl = "$baseUrl/health"

            Write-Host "`n========================================" -ForegroundColor Cyan
            Write-Host "         STARTUP CONFIGURATION" -ForegroundColor Cyan
            Write-Host "========================================" -ForegroundColor Cyan
            Write-Host "Coordinator : $baseUrl"
            Write-Host "Admin       : $adminBaseUrl/admin"
            Write-Host "Health      : $healthUrl"

            if ($DryRun -or $NoStart) {
                $modeLabel = if ($DryRun) { "DryRun" } else { "NoStart" }
                Write-Host "`n[$modeLabel] Preflight checks complete; coordinator was NOT started." -ForegroundColor Cyan
                $exitCode = 0
                break
            }

            # 4. Generate ephemeral 256-bit admin token & launch coordinator
            $adminToken = New-PocketComputeAdminToken

            Write-Host "`nADMIN TOKEN (shown once, keep private):" -ForegroundColor Yellow
            Write-Host $adminToken -ForegroundColor Yellow

            $env:POCKETCOMPUTE_HOST = $displayHost
            $env:POCKETCOMPUTE_PORT = [string]$Port
            $env:POCKETCOMPUTE_ADMIN_HOST = $displayHost
            $env:POCKETCOMPUTE_ADMIN_PORT = [string]$AdminPort
            $env:POCKETCOMPUTE_USB_PORT = [string]$Port
            if ($effectiveSerial) {
                $env:POCKETCOMPUTE_ADB_SERIAL = $effectiveSerial
            }
            $env:POCKETCOMPUTE_ADMIN_TOKEN = $adminToken

            Write-Host "`nStarting PocketCompute coordinator..." -ForegroundColor Green
            Write-Host "Press Ctrl+C to stop the coordinator.`n" -ForegroundColor Gray

            $coordinatorProcess = Start-Process `
                -FilePath $pythonInfo.Executable `
                -ArgumentList @("-m", "services.coordinator") `
                -WorkingDirectory $projectRoot `
                -NoNewWindow `
                -PassThru

            # Clear sensitive token from parent session immediately after child inherits env.
            Remove-Item Env:POCKETCOMPUTE_ADMIN_TOKEN -ErrorAction SilentlyContinue
            $adminToken = $null

            $healthy = Wait-PocketComputeHealth -HealthUrl $healthUrl -Process $coordinatorProcess -TimeoutSeconds $HealthTimeoutSeconds
            if (-not $healthy) {
                if ($coordinatorProcess.HasExited) {
                    Write-Host "[ERROR] Coordinator exited prematurely with exit code $($coordinatorProcess.ExitCode)." -ForegroundColor Red
                }
                else {
                    Write-Host "[ERROR] Coordinator did not respond HTTP 200 at $healthUrl within ${HealthTimeoutSeconds}s." -ForegroundColor Red
                }
                $exitCode = 1
                break
            }

            Write-Host "[OK] Coordinator is healthy at $healthUrl" -ForegroundColor Green

            # Open the Android worker app after the backend is ready. A missing or
            # disconnected phone is non-fatal: the Windows coordinator stays running.
            if ($SkipAppLaunch) {
                Write-Host "[INFO] Skipping Android app launch (-SkipAppLaunch)." -ForegroundColor Gray
            }
            elseif ($null -ne $adbInfo -and -not $DryRun) {
                [void](Invoke-PocketComputeAndroidAppLaunch `
                    -AdbPath $adbInfo.Executable `
                    -Devices $devices `
                    -SelectedSerial $effectiveSerial `
                    -PackageName "com.pocketcompute.androidworker")
            }

            while (-not $coordinatorProcess.HasExited) {
                Start-Sleep -Milliseconds 300
            }
            $exitCode = [int]$coordinatorProcess.ExitCode
        } while ($false)
    }
    catch {
        Write-Host "[ERROR] $($_.Exception.Message)" -ForegroundColor Red
        $exitCode = 1
    }
    finally {
        if ($null -ne $coordinatorProcess -and -not $coordinatorProcess.HasExited) {
            try {
                [void]$coordinatorProcess.WaitForExit(3000)
            }
            catch {
                # Ignore WaitForExit races during shutdown.
            }
            if (-not $coordinatorProcess.HasExited) {
                Stop-Process -Id $coordinatorProcess.Id -ErrorAction SilentlyContinue
                try {
                    [void]$coordinatorProcess.WaitForExit(3000)
                }
                catch {
                    # Ignore WaitForExit races after Stop-Process.
                }
            }
        }
        Clear-PocketComputeStartupEnv -SavedEnv $savedEnv
        if ($pushedRoot) {
            Pop-Location
        }
        if (-not $DryRun -and -not $NoStart) {
            Write-Host "`nPocketCompute coordinator stopped." -ForegroundColor Yellow
        }
    }

    if ($exitCode -ne 0) {
        exit $exitCode
    }
}
