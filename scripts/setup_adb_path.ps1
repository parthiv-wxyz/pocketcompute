<#
.SYNOPSIS
    Idempotently adds the Android SDK platform-tools directory to the Windows User PATH.

.DESCRIPTION
    Discovers the Android SDK (via -SdkPath, ANDROID_HOME, ANDROID_SDK_ROOT, or
    %LOCALAPPDATA%\Android\Sdk), verifies that platform-tools\adb.exe exists, and
    appends platform-tools to the persisted User PATH only when not already present
    (normalized case-insensitive comparison). Never modifies Machine/System PATH
    and never requires administrator elevation.

.PARAMETER DryRun
    Report what would be changed without modifying User PATH or current session PATH.

.PARAMETER SkipDeviceCheck
    Skip running `where.exe adb`, `adb version`, and `adb devices`.

.PARAMETER SdkPath
    Optional explicit Android SDK root directory override.
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$SkipDeviceCheck,
    [string]$SdkPath = ""
)

$ErrorActionPreference = "Stop"

function Normalize-PathEntry {
    param([string]$Entry)
    if ($null -eq $Entry) {
        return ""
    }
    return $Entry.Trim().TrimEnd('\', '/').ToLowerInvariant()
}

function Test-PathContainsEntry {
    param(
        [string]$PathValue,
        [string]$TargetEntry
    )
    if ([string]::IsNullOrEmpty($PathValue)) {
        return $false
    }
    $normalizedTarget = Normalize-PathEntry $TargetEntry
    if ([string]::IsNullOrEmpty($normalizedTarget)) {
        return $false
    }
    foreach ($entry in ($PathValue -split ';')) {
        if ((Normalize-PathEntry $entry) -eq $normalizedTarget) {
            return $true
        }
    }
    return $false
}

function Append-PathEntry {
    param(
        [string]$PathValue,
        [string]$Entry
    )
    if ([string]::IsNullOrEmpty($PathValue)) {
        return $Entry
    }
    if ($PathValue.EndsWith(";")) {
        return "$PathValue$Entry"
    }
    return "$PathValue;$Entry"
}

$resolvedSdk = $null
$discoverySource = $null

if (-not [string]::IsNullOrWhiteSpace($SdkPath)) {
    $resolvedSdk = $SdkPath.Trim()
    $discoverySource = "-SdkPath"
} elseif (-not [string]::IsNullOrWhiteSpace($env:ANDROID_HOME)) {
    $resolvedSdk = $env:ANDROID_HOME.Trim()
    $discoverySource = "ANDROID_HOME"
} elseif (-not [string]::IsNullOrWhiteSpace($env:ANDROID_SDK_ROOT)) {
    $resolvedSdk = $env:ANDROID_SDK_ROOT.Trim()
    $discoverySource = "ANDROID_SDK_ROOT"
} elseif (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
    $resolvedSdk = Join-Path $env:LOCALAPPDATA "Android\Sdk"
    $discoverySource = "LOCALAPPDATA"
}

if ([string]::IsNullOrWhiteSpace($resolvedSdk)) {
    Write-Error "Android SDK could not be discovered. Pass -SdkPath or set ANDROID_HOME / ANDROID_SDK_ROOT."
    exit 1
}

$platformTools = Join-Path $resolvedSdk "platform-tools"
$adbExe = Join-Path $platformTools "adb.exe"

if (-not (Test-Path -LiteralPath $adbExe -PathType Leaf)) {
    Write-Error "adb.exe was not found at '$adbExe' (discovered via $discoverySource)."
    exit 1
}

Write-Output "Found adb.exe at '$adbExe' (source: $discoverySource)."

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($null -eq $userPath) {
    $userPath = ""
}

if (Test-PathContainsEntry -PathValue $userPath -TargetEntry $platformTools) {
    Write-Output "User PATH already contains: $platformTools"
} elseif ($DryRun) {
    Write-Output "[DryRun] Would append to User PATH: $platformTools"
} else {
    $updatedUserPath = Append-PathEntry -PathValue $userPath -Entry $platformTools
    [Environment]::SetEnvironmentVariable("Path", $updatedUserPath, "User")
    Write-Output "Added to User PATH: $platformTools"
}

$sessionPath = $env:Path
if ($null -eq $sessionPath) {
    $sessionPath = ""
}

if (Test-PathContainsEntry -PathValue $sessionPath -TargetEntry $platformTools) {
    Write-Output "Current session PATH already contains: $platformTools"
} elseif ($DryRun) {
    Write-Output "[DryRun] Would append to current session PATH: $platformTools"
} else {
    $env:Path = Append-PathEntry -PathValue $sessionPath -Entry $platformTools
    Write-Output "Updated current session PATH with: $platformTools"
}

if (-not $SkipDeviceCheck) {
    Write-Output ""
    Write-Output "Verifying adb resolution:"
    & where.exe adb
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "'where.exe adb' did not find adb in the current session PATH."
    }
    Write-Output ""
    & adb version
    Write-Output ""
    & adb devices
}

Write-Output ""
Write-Output "Note: Already-open PowerShell, CMD, and IDE terminals inherit PATH at launch time."
Write-Output "Restart existing terminals/IDEs to pick up User PATH changes, or dot-source this script"
Write-Output "('. .\scripts\setup_adb_path.ps1') to update the current PowerShell session immediately."
