"""Tests for Windows ADB PATH setup script and Stage 3 validator prefs safety."""

from __future__ import annotations

import os
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SETUP_SCRIPT = REPO_ROOT / "scripts" / "setup_adb_path.ps1"
VALIDATOR_SCRIPT = REPO_ROOT / "scripts" / "validate_stage3_device.py"


def _run_powershell(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _get_user_path() -> str | None:
    res = _run_powershell(
        ["-Command", '[Environment]::GetEnvironmentVariable("Path", "User")']
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.rstrip("\r\n")


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell 5.1")
def test_setup_adb_path_script_parses_cleanly_in_powershell() -> None:
    assert SETUP_SCRIPT.is_file()
    parse_cmd = (
        "$tokens = $null; $errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{SETUP_SCRIPT}', [ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.ToString() }; exit 1 }"
    )
    res = _run_powershell(["-Command", parse_cmd])
    assert res.returncode == 0, f"Parse errors:\n{res.stdout}\n{res.stderr}"


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell 5.1")
def test_setup_adb_path_dry_run_reports_would_add_for_fake_sdk(tmp_path: Path) -> None:
    fake_sdk = tmp_path / "fake-android-sdk"
    fake_adb = fake_sdk / "platform-tools" / "adb.exe"
    fake_adb.parent.mkdir(parents=True)
    fake_adb.write_bytes(b"")

    before_user_path = _get_user_path()
    res = _run_powershell(
        [
            "-File",
            str(SETUP_SCRIPT),
            "-SdkPath",
            str(fake_sdk),
            "-DryRun",
            "-SkipDeviceCheck",
        ]
    )
    after_user_path = _get_user_path()

    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert "[DryRun] Would append to User PATH:" in res.stdout
    assert str(fake_adb.parent) in res.stdout
    assert after_user_path == before_user_path


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell 5.1")
def test_setup_adb_path_dry_run_detects_already_present_user_path_entry() -> None:
    user_path = _get_user_path() or ""
    existing_entry = next((p.strip() for p in user_path.split(";") if p.strip()), "")
    if not existing_entry:
        return
    # Verify normalized deduplication against an existing User PATH entry via
    # a trailing backslash + alternate casing check when LOCALAPPDATA SDK exists.
    local_app_data = os.getenv("LOCALAPPDATA")
    if not local_app_data:
        return
    sdk_dir = Path(local_app_data) / "Android" / "Sdk"
    platform_tools = sdk_dir / "platform-tools"
    if not (platform_tools / "adb.exe").is_file():
        return
    normalized_entries = {
        p.strip().rstrip("\\/").lower() for p in user_path.split(";") if p.strip()
    }
    res = _run_powershell(
        [
            "-File",
            str(SETUP_SCRIPT),
            "-SdkPath",
            str(sdk_dir) + "\\",
            "-DryRun",
            "-SkipDeviceCheck",
        ]
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    if str(platform_tools).rstrip("\\/").lower() in normalized_entries:
        assert "User PATH already contains:" in res.stdout
    else:
        assert "[DryRun] Would append to User PATH:" in res.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell 5.1")
def test_setup_adb_path_missing_sdk_fails_cleanly(tmp_path: Path) -> None:
    missing_sdk = tmp_path / "does-not-exist-sdk"
    res = _run_powershell(
        [
            "-File",
            str(SETUP_SCRIPT),
            "-SdkPath",
            str(missing_sdk),
            "-DryRun",
            "-SkipDeviceCheck",
        ]
    )
    assert res.returncode != 0
    combined = f"{res.stdout}\n{res.stderr}"
    assert "adb.exe was not found" in combined


def test_validate_stage3_device_has_no_prefs_overwrite_leak() -> None:
    py_compile.compile(str(VALIDATOR_SCRIPT), doraise=True)
    source = VALIDATOR_SCRIPT.read_text(encoding="utf-8")
    assert "pocketcompute_connectivity.xml" not in source
    assert "coordinator_port" not in source
    assert "run-as" not in source
    assert "DEVICE_ENDPOINT_PORT = 8000" in source
    assert 'adb("reverse", local, target)' in source
