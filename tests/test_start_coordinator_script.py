"""Deterministic tests for scripts/start_coordinator.ps1 on Windows PowerShell 5.1."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell 5.1")


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "start_coordinator.ps1"
_VENV_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
PYTHON_EXE = _VENV_PYTHON if _VENV_PYTHON.is_file() else Path(sys.executable)
POWERSHELL = "powershell.exe"


def run_ps(command: str, *, env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env is not None:
        merged_env = env.copy()
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        cwd=str(PROJECT_ROOT),
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_script(args: list[str], *, env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env is not None:
        merged_env = env.copy()
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT_PATH), *args],
        cwd=str(PROJECT_ROOT),
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_fake_adb_cmd(
    tmp_path: Path,
    name: str,
    *,
    reverses: list[str] | None = None,
    reverse_exit: int = 0,
    pm_path_lines: list[str] | None = None,
    pm_path_exit: int = 0,
    monkey_lines: list[str] | None = None,
    monkey_exit: int = 0,
) -> tuple[Path, Path]:
    """Create a fake adb.cmd shim that logs invocations and simulates adb subcommands."""
    log_file = tmp_path / f"{name}.log"
    state_lines = "\n".join(f"echo {line}" for line in (reverses or []))
    pm_lines = "\n".join(f"echo {line}" for line in (pm_path_lines or []))
    mk_lines = "\n".join(f"echo {line}" for line in (monkey_lines or []))
    cmd_path = tmp_path / f"{name}.cmd"
    cmd_path.write_text(
        "@echo off\n"
        f'>> "{log_file}" echo %*\n'
        'if "%1"=="version" (\n'
        "  echo Android Debug Bridge version 1.0.41\n"
        "  echo Version 35.0.2-test\n"
        "  exit /b 0\n"
        ")\n"
        'if "%1"=="start-server" (\n'
        "  exit /b 0\n"
        ")\n"
        'if "%1"=="devices" (\n'
        "  echo List of devices attached\n"
        "  exit /b 0\n"
        ")\n"
        'if "%1"=="-s" if "%3"=="reverse" if "%4"=="--list" (\n'
        f"{state_lines}\n"
        "  exit /b 0\n"
        ")\n"
        'if "%1"=="-s" if "%3"=="reverse" (\n'
        f"  exit /b {reverse_exit}\n"
        ")\n"
        'if "%1"=="-s" if "%3"=="shell" if "%4"=="pm" if "%5"=="path" (\n'
        f"{pm_lines}\n"
        f"  exit /b {pm_path_exit}\n"
        ")\n"
        'if "%1"=="-s" if "%3"=="shell" if "%4"=="monkey" (\n'
        f"{mk_lines}\n"
        f"  exit /b {monkey_exit}\n"
        ")\n"
        "exit /b 0\n",
        encoding="ascii",
    )
    return cmd_path, log_file


def test_script_parses_cleanly_in_powershell_5_1():
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    result = run_ps(
        """
        $tokens = $null
        $errors = $null
        [void][System.Management.Automation.Language.Parser]::ParseFile(
            $env:TEST_SCRIPT_PATH,
            [ref]$tokens,
            [ref]$errors
        )
        if ($errors -and $errors.Count -gt 0) {
            $errors | ForEach-Object { Write-Output "$($_.Extent.StartLineNumber): $($_.Message)" }
            exit 1
        }
        Write-Output "PARSE_OK"
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PARSE_OK" in result.stdout


def test_new_admin_token_is_43_char_base64url_and_unique():
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $t1 = New-PocketComputeAdminToken
        $t2 = New-PocketComputeAdminToken
        [PSCustomObject]@{ t1 = $t1; t2 = $t2 } | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout.strip())
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", data["t1"])
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", data["t2"])
    assert data["t1"] != data["t2"]


def test_clear_startup_env_removes_token_restores_saved_and_keeps_unrelated():
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $env:POCKETCOMPUTE_ADMIN_TOKEN = "ephemeral-secret"
        $env:POCKETCOMPUTE_HOST = "0.0.0.0"
        $env:POCKETCOMPUTE_PORT = "19999"
        $env:POCKETCOMPUTE_ADMIN_HOST = "0.0.0.0"
        $env:POCKETCOMPUTE_ADMIN_PORT = "19998"
        $env:POCKETCOMPUTE_ADB_SERIAL = "temp-serial"
        $env:UNRELATED_KEEP_ME = "still-here"
        $saved = @{
            "POCKETCOMPUTE_HOST"       = "127.0.0.1"
            "POCKETCOMPUTE_PORT"       = $null
            "POCKETCOMPUTE_ADMIN_HOST" = "127.0.0.1"
            "POCKETCOMPUTE_ADMIN_PORT" = $null
            "POCKETCOMPUTE_ADB_SERIAL" = $null
        }
        Clear-PocketComputeStartupEnv -SavedEnv $saved
        [PSCustomObject]@{
            token      = $env:POCKETCOMPUTE_ADMIN_TOKEN
            host       = $env:POCKETCOMPUTE_HOST
            port       = $env:POCKETCOMPUTE_PORT
            admin_host = $env:POCKETCOMPUTE_ADMIN_HOST
            admin_port = $env:POCKETCOMPUTE_ADMIN_PORT
            serial     = $env:POCKETCOMPUTE_ADB_SERIAL
            unrelated  = $env:UNRELATED_KEEP_ME
        } | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout.strip())
    assert data["token"] is None
    assert data["host"] == "127.0.0.1"
    assert data["port"] is None
    assert data["admin_host"] == "127.0.0.1"
    assert data["admin_port"] is None
    assert data["serial"] is None
    assert data["unrelated"] == "still-here"


def test_resolve_adb_valid_invalid_explicit_and_missing(tmp_path: Path):
    fake_adb, _ = make_fake_adb_cmd(tmp_path, "adb")

    # 1. Valid explicit POCKETCOMPUTE_ADB_PATH
    env_valid = os.environ.copy()
    env_valid["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env_valid["TEST_PROJECT_ROOT"] = str(PROJECT_ROOT)
    env_valid["TEST_PYTHON_EXE"] = str(PYTHON_EXE)
    env_valid["POCKETCOMPUTE_ADB_PATH"] = str(fake_adb)
    valid = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $info = Resolve-PocketComputeAdb -ProjectRoot $env:TEST_PROJECT_ROOT -PythonExe $env:TEST_PYTHON_EXE
        $info | ConvertTo-Json -Compress
        """,
        env=env_valid,
    )
    assert valid.returncode == 0, valid.stdout + valid.stderr
    info = json.loads(valid.stdout.strip())
    assert info["Executable"].lower() == str(fake_adb).lower()
    assert "1.0.41" in info["Version"]

    # 2. Invalid explicit POCKETCOMPUTE_ADB_PATH must throw loudly
    env_bad = env_valid.copy()
    env_bad["POCKETCOMPUTE_ADB_PATH"] = str(tmp_path / "does_not_exist_adb.exe")
    bad = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        try {
            $null = Resolve-PocketComputeAdb -ProjectRoot $env:TEST_PROJECT_ROOT -PythonExe $env:TEST_PYTHON_EXE
            Write-Output "DID_NOT_THROW"
        }
        catch {
            Write-Output "THREW:$($_.Exception.Message)"
        }
        """,
        env=env_bad,
    )
    assert bad.returncode == 0, bad.stdout + bad.stderr
    assert "THREW:" in bad.stdout
    assert "POCKETCOMPUTE_ADB_PATH" in bad.stdout

    # 3. Missing ADB (cleared ADB env vars / minimal PATH) returns $null gracefully
    env_missing = os.environ.copy()
    for key in ("POCKETCOMPUTE_ADB_PATH", "ANDROID_HOME", "ANDROID_SDK_ROOT"):
        env_missing.pop(key, None)
    env_missing["PATH"] = (
        os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
        + os.pathsep
        + os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0")
    )
    env_missing["LOCALAPPDATA"] = str(tmp_path / "empty_localappdata")
    env_missing["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env_missing["TEST_PROJECT_ROOT"] = str(PROJECT_ROOT)
    env_missing["TEST_PYTHON_EXE"] = str(PYTHON_EXE)
    missing = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $info = Resolve-PocketComputeAdb -ProjectRoot $env:TEST_PROJECT_ROOT -PythonExe $env:TEST_PYTHON_EXE
        if ($null -eq $info) { Write-Output "MISSING_NULL" } else { Write-Output "FOUND:$($info.Executable)" }
        """,
        env=env_missing,
    )
    assert missing.returncode == 0, missing.stdout + missing.stderr
    assert "MISSING_NULL" in missing.stdout


def test_convert_from_adb_devices_output_parses_states_and_skips_noise():
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $lines = @(
            "List of devices attached",
            "* daemon not running; starting now at tcp:5037",
            "* daemon started successfully",
            "",
            "   ",
            "malformed_single_token",
            "0788731237162842\tdevice product:X6815B model:Infinix_X6815B",
            "emulator-5554 unauthorized",
            "SER-OFFLINE offline",
            "SER-WEIRD recovery"
        )
        $parsed = ConvertFrom-AdbDevicesOutput -Lines $lines
        $parsed | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    items = json.loads(result.stdout.strip())
    assert [(i["Serial"], i["State"]) for i in items] == [
        ("0788731237162842", "device"),
        ("emulator-5554", "unauthorized"),
        ("SER-OFFLINE", "offline"),
        ("SER-WEIRD", "unknown"),
    ]


def test_convert_from_adb_devices_output_rejects_unsafe_serials():
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $lines = @(
            "List of devices attached",
            "safe-device_01:5555 device",
            "bad;serial device",
            "../escape device",
            "serial`$(whoami) device",
            "pipe|serial device"
        )
        $parsed = ConvertFrom-AdbDevicesOutput -Lines $lines
        @($parsed) | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    raw = result.stdout.strip()
    items = json.loads(raw) if raw else []
    if isinstance(items, dict):
        items = [items]
    assert [i["Serial"] for i in items] == ["safe-device_01:5555"]


def test_reverse_forward_preserves_existing_matching_mapping(tmp_path: Path):
    fake_adb, log_file = make_fake_adb_cmd(
        tmp_path,
        "adb_preserve",
        reverses=["UsbFfs tcp:8000 tcp:8000", "UsbFfs tcp:9000 tcp:9000"],
    )
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @([PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" })
        Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8000 | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["Status"] == "preserved"
    assert out["Serial"] == "dev-1"
    log_text = log_file.read_text(encoding="ascii")
    assert "reverse --list" in log_text
    assert "reverse tcp:8000 tcp:8000" not in log_text
    assert "--remove" not in log_text


def test_reverse_forward_configures_missing_mapping_and_respects_dry_run(tmp_path: Path):
    fake_adb, log_file = make_fake_adb_cmd(
        tmp_path,
        "adb_configure",
        reverses=["UsbFfs tcp:9000 tcp:9000"],
    )
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)

    # DryRun must not execute reverse tcp:8123 tcp:8123
    dry = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @([PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" })
        Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8123 -DryRun | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert json.loads(dry.stdout.strip().splitlines()[-1])["Status"] == "dry_run"
    assert "reverse tcp:8123 tcp:8123" not in log_file.read_text(encoding="ascii")

    # Non-dry-run configures mapping
    real = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @([PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" })
        Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8123 | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert real.returncode == 0, real.stdout + real.stderr
    assert json.loads(real.stdout.strip().splitlines()[-1])["Status"] == "configured"
    assert "reverse tcp:8123 tcp:8123" in log_file.read_text(encoding="ascii")


def test_reverse_forward_multiple_devices_selected_serial_and_invalid_states(tmp_path: Path):
    fake_adb, log_file = make_fake_adb_cmd(tmp_path, "adb_multi", reverses=[])
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)

    multi = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @(
            [PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" },
            [PSCustomObject]@{ Serial = "dev-2"; State = "device"; Raw = "dev-2 device" }
        )
        Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8000 | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert multi.returncode == 0, multi.stdout + multi.stderr
    multi_out = json.loads(multi.stdout.strip().splitlines()[-1])
    assert multi_out["Status"] == "skipped"
    assert multi_out["Reason"] == "multiple_authorized_devices"
    assert not log_file.exists()

    selected = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @(
            [PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" },
            [PSCustomObject]@{ Serial = "dev-2"; State = "device"; Raw = "dev-2 device" }
        )
        Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8000 -SelectedSerial "dev-2" | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert selected.returncode == 0, selected.stdout + selected.stderr
    sel_out = json.loads(selected.stdout.strip().splitlines()[-1])
    assert sel_out["Status"] == "configured"
    assert sel_out["Serial"] == "dev-2"
    assert "-s dev-2 reverse tcp:8000 tcp:8000" in log_file.read_text(encoding="ascii")

    # Unauthorized / offline / missing selected serial must skip without invoking adb
    log_file.unlink()
    unauth = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @(
            [PSCustomObject]@{ Serial = "dev-unauth"; State = "unauthorized"; Raw = "dev-unauth unauthorized" },
            [PSCustomObject]@{ Serial = "dev-off"; State = "offline"; Raw = "dev-off offline" }
        )
        $r1 = Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8000
        $r2 = Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8000 -SelectedSerial "dev-unauth"
        $r3 = Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8000 -SelectedSerial "missing"
        @($r1, $r2, $r3) | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert unauth.returncode == 0, unauth.stdout + unauth.stderr
    r1, r2, r3 = json.loads(unauth.stdout.strip().splitlines()[-1])
    assert r1["Status"] == "skipped" and r1["Reason"] == "no_authorized_device"
    assert r2["Status"] == "skipped" and r2["Reason"] == "selected_unauthorized"
    assert r3["Status"] == "skipped" and r3["Reason"] == "selected_not_connected"
    assert not log_file.exists()


def test_reverse_forward_reports_failed_when_adb_reverse_exits_nonzero(tmp_path: Path):
    fake_adb, _ = make_fake_adb_cmd(tmp_path, "adb_fail", reverses=[], reverse_exit=1)
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @([PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" })
        Invoke-PocketComputeReverseForward -AdbPath $env:TEST_ADB -Devices $devices -Port 8000 | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["Status"] == "failed"
    assert out["Reason"] == "adb_reverse_failed"


def test_occupied_port_detected_and_not_killed():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        port = int(listener.getsockname()[1])
        my_pid = os.getpid()

        env = os.environ.copy()
        env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
        env["TEST_PORT"] = str(port)
        owner_proc = run_ps(
            """
            . $env:TEST_SCRIPT_PATH
            Get-PocketComputePortOwner -Port ([int]$env:TEST_PORT) | ConvertTo-Json -Compress
            """,
            env=env,
        )
        assert owner_proc.returncode == 0, owner_proc.stdout + owner_proc.stderr
        owner = json.loads(owner_proc.stdout.strip())
        assert owner["Pid"] == my_pid
        assert owner["Port"] == port
        assert owner["ProcessName"]

        # Run full script in a PS shell that also checks POCKETCOMPUTE_ADMIN_TOKEN afterwards
        run_env = os.environ.copy()
        run_env.pop("POCKETCOMPUTE_ADMIN_TOKEN", None)
        run_env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
        run_env["TEST_PORT"] = str(port)
        run_env["TEST_ADMIN_PORT"] = str(free_loopback_port())
        res = run_ps(
            """
            & $env:TEST_SCRIPT_PATH -Port ([int]$env:TEST_PORT) -AdminPort ([int]$env:TEST_ADMIN_PORT) -SkipReverse
            $code = $LASTEXITCODE
            Write-Output "TOKEN_AFTER=$($env:POCKETCOMPUTE_ADMIN_TOKEN)"
            exit $code
            """,
            env=run_env,
        )
        assert res.returncode != 0
        assert str(port) in res.stdout
        assert str(my_pid) in res.stdout
        assert "TOKEN_AFTER=\n" in res.stdout or res.stdout.rstrip().endswith("TOKEN_AFTER=")

        # Listener must still be alive and accepting connections.
        with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
            conn, _ = listener.accept()
            conn.close()
            assert client is not None


def test_invalid_explicit_adb_path_exits_nonzero_without_leaking_token(tmp_path: Path):
    port = free_loopback_port()
    admin_port = free_loopback_port()
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_PORT"] = str(port)
    env["TEST_ADMIN_PORT"] = str(admin_port)
    env["POCKETCOMPUTE_ADB_PATH"] = str(tmp_path / "nonexistent_adb.exe")
    env.pop("POCKETCOMPUTE_ADMIN_TOKEN", None)

    result = run_ps(
        """
        & $env:TEST_SCRIPT_PATH -Port ([int]$env:TEST_PORT) -AdminPort ([int]$env:TEST_ADMIN_PORT) -SkipReverse
        $code = $LASTEXITCODE
        Write-Output "TOKEN_AFTER=$($env:POCKETCOMPUTE_ADMIN_TOKEN)"
        exit $code
        """,
        env=env,
    )
    assert result.returncode != 0
    assert "POCKETCOMPUTE_ADB_PATH" in (result.stdout + result.stderr)
    assert "ADMIN TOKEN" not in result.stdout
    assert "TOKEN_AFTER=\n" in result.stdout or result.stdout.rstrip().endswith("TOKEN_AFTER=")


@pytest.mark.parametrize("args", [["-Port", "0"], ["-Port", "70000"], ["-HostAddress", ""]])
def test_invalid_port_and_empty_host_exit_nonzero(args: list[str]):
    result = run_script([*args, "-SkipReverse", "-DryRun"])
    assert result.returncode != 0


def test_premature_child_exit_cleans_up_without_leaving_token(tmp_path: Path):
    fake_adb, _ = make_fake_adb_cmd(tmp_path, "adb_premature_exit")
    port = free_loopback_port()
    admin_port = free_loopback_port()
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_PORT"] = str(port)
    env["TEST_ADMIN_PORT"] = str(admin_port)
    env["POCKETCOMPUTE_ADB_PATH"] = str(fake_adb)
    # Point database path to an existing directory so SQLite initialization fails immediately.
    env["POCKETCOMPUTE_DATABASE"] = str(tmp_path)
    env["POCKETCOMPUTE_USB_AUTO_MONITOR"] = "false"
    env.pop("POCKETCOMPUTE_ADMIN_TOKEN", None)

    result = run_ps(
        """
        & $env:TEST_SCRIPT_PATH -Port ([int]$env:TEST_PORT) -AdminPort ([int]$env:TEST_ADMIN_PORT) -SkipReverse -SkipAppLaunch -HealthTimeoutSeconds 5
        $code = $LASTEXITCODE
        Write-Output "TOKEN_AFTER=$($env:POCKETCOMPUTE_ADMIN_TOKEN)"
        exit $code
        """,
        env=env,
        timeout=30,
    )
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "exited prematurely" in combined or "did not respond HTTP 200" in combined
    assert "TOKEN_AFTER=\n" in result.stdout or result.stdout.rstrip().endswith("TOKEN_AFTER=")

    # Verify nothing was left listening on the ephemeral port.
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass


def test_static_security_and_ps51_compatibility():
    source = SCRIPT_PATH.read_text(encoding="utf-8")

    # No CLI --host / --port flags passed to services.coordinator.
    assert '"--host"' not in source and "'--host'" not in source
    assert '"--port"' not in source and "'--port'" not in source

    # No Invoke-Expression / iex.
    assert re.search(r"\bInvoke-Expression\b", source, re.IGNORECASE) is None
    assert re.search(r"(?m)^\s*iex\b|\|\s*iex\b", source, re.IGNORECASE) is None

    # No token written to disk or passed as a CLI argument.
    assert "Set-Content" not in source and "Out-File" not in source and "Add-Content" not in source
    assert re.search(r"-ArgumentList\s+[^\r\n]*adminToken", source, re.IGNORECASE) is None

    # Stop-Process calls (excluding comments) only target $coordinatorProcess.Id.
    non_comment_lines = [line for line in source.splitlines() if not line.lstrip().startswith("#")]
    stop_calls = [line.strip() for line in non_comment_lines if "Stop-Process" in line]
    assert stop_calls
    assert all("$coordinatorProcess.Id" in call for call in stop_calls)

    # AST tokenizer check for PowerShell 7+-only operators (??, ??=, &&, ||) outside comments/strings.
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    tok_check = run_ps(
        """
        $tokens = $null
        $errors = $null
        [void][System.Management.Automation.Language.Parser]::ParseFile(
            $env:TEST_SCRIPT_PATH,
            [ref]$tokens,
            [ref]$errors
        )
        $bad = @($tokens | Where-Object {
            $_.Kind -notin @('Comment', 'StringLiteral', 'StringExpandable', 'HereStringLiteral', 'HereStringExpandable') -and
            $_.Text -in @('??', '??=', '&&', '||')
        })
        if ($bad.Count -gt 0) {
            $bad | ForEach-Object { Write-Output "PS7_OP:$($_.Text)@$($_.Extent.StartLineNumber)" }
            exit 1
        }
        Write-Output "TOKENS_OK"
        """,
        env=env,
    )
    assert tok_check.returncode == 0, tok_check.stdout + tok_check.stderr
    assert "TOKENS_OK" in tok_check.stdout


def test_android_app_launch_authorized_single_device(tmp_path: Path):
    fake_adb, log_file = make_fake_adb_cmd(
        tmp_path,
        "adb_launch_ok",
        pm_path_lines=["package:/data/app/com.pocketcompute.androidworker/base.apk"],
        monkey_lines=["Events injected: 1"],
    )
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @([PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" })
        Invoke-PocketComputeAndroidAppLaunch -AdbPath $env:TEST_ADB -Devices $devices -PackageName "com.pocketcompute.androidworker" | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["Status"] == "launched"
    assert out["Serial"] == "dev-1"
    log_text = log_file.read_text(encoding="ascii")
    assert "shell pm path com.pocketcompute.androidworker" in log_text
    assert "shell monkey -p com.pocketcompute.androidworker -c android.intent.category.LAUNCHER 1" in log_text


def test_android_app_launch_not_installed_skips_even_with_non_package_noise(tmp_path: Path):
    fake_adb, log_file = make_fake_adb_cmd(
        tmp_path,
        "adb_launch_missing",
        pm_path_lines=["WARNING: harmless stdout diagnostic"],
        pm_path_exit=0,
    )
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @([PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" })
        Invoke-PocketComputeAndroidAppLaunch -AdbPath $env:TEST_ADB -Devices $devices | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["Status"] == "skipped"
    assert out["Reason"] == "app_not_installed"
    assert "shell monkey" not in log_file.read_text(encoding="ascii")


def test_android_app_launch_no_launcher_activity_fails(tmp_path: Path):
    fake_adb, _ = make_fake_adb_cmd(
        tmp_path,
        "adb_launch_no_act",
        pm_path_lines=["package:/data/app/com.pocketcompute.androidworker/base.apk"],
        monkey_lines=["** No activities found to run, monkey aborted."],
        monkey_exit=0,
    )
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @([PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" })
        Invoke-PocketComputeAndroidAppLaunch -AdbPath $env:TEST_ADB -Devices $devices | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["Status"] == "failed"
    assert out["Reason"] == "no_launcher_activity"


def test_android_app_launch_multiple_and_no_devices_skip(tmp_path: Path):
    fake_adb, log_file = make_fake_adb_cmd(tmp_path, "adb_launch_skip")
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $multi = @(
            [PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" },
            [PSCustomObject]@{ Serial = "dev-2"; State = "device"; Raw = "dev-2 device" }
        )
        $r1 = Invoke-PocketComputeAndroidAppLaunch -AdbPath $env:TEST_ADB -Devices $multi
        $r2 = Invoke-PocketComputeAndroidAppLaunch -AdbPath $env:TEST_ADB -Devices @()
        @($r1, $r2) | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    r1, r2 = json.loads(result.stdout.strip().splitlines()[-1])
    assert r1["Status"] == "skipped" and r1["Reason"] == "multiple_authorized_devices"
    assert r2["Status"] == "skipped" and r2["Reason"] == "no_authorized_device"
    assert not log_file.exists()


@pytest.mark.parametrize("bad_pkg", ["", "com;id", "com/evil", "../app", "single", "1bad.pkg"])
def test_android_app_launch_rejects_invalid_package_name(tmp_path: Path, bad_pkg: str):
    fake_adb, log_file = make_fake_adb_cmd(tmp_path, "adb_launch_badpkg")
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    env["TEST_ADB"] = str(fake_adb)
    env["TEST_BAD_PKG"] = bad_pkg
    result = run_ps(
        """
        . $env:TEST_SCRIPT_PATH
        $devices = @([PSCustomObject]@{ Serial = "dev-1"; State = "device"; Raw = "dev-1 device" })
        Invoke-PocketComputeAndroidAppLaunch -AdbPath $env:TEST_ADB -Devices $devices -PackageName $env:TEST_BAD_PKG | ConvertTo-Json -Compress
        """,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["Status"] == "skipped"
    assert out["Reason"] == "invalid_package_name"
    assert not log_file.exists()


def test_skip_app_launch_switch_and_dry_run_skips_adb_start_server(tmp_path: Path):
    fake_adb, log_file = make_fake_adb_cmd(tmp_path, "adb_dry_run")
    port = free_loopback_port()
    admin_port = free_loopback_port()
    env = os.environ.copy()
    env["POCKETCOMPUTE_ADB_PATH"] = str(fake_adb)
    result = run_script(
        ["-Port", str(port), "-AdminPort", str(admin_port), "-DryRun", "-SkipAppLaunch"],
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"http://127.0.0.1:{admin_port}/admin" in result.stdout
    log_text = log_file.read_text(encoding="ascii") if log_file.exists() else ""
    assert "start-server" not in log_text
    assert "reverse" not in log_text
    assert "monkey" not in log_text

    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "if ($SkipAppLaunch)" in source
    assert "elseif ($null -ne $adbInfo -and -not $DryRun)" in source


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "192.168.1.10", "::", "example.com"])
def test_non_loopback_host_fails_closed(bad_host: str):
    result = run_script(["-HostAddress", bad_host, "-SkipReverse", "-DryRun"])
    assert result.returncode != 0
    assert "loopback" in (result.stdout + result.stderr).lower()


def test_admin_port_default_conflict_and_occupancy():
    # Default AdminPort is 8001.
    env = os.environ.copy()
    env["TEST_SCRIPT_PATH"] = str(SCRIPT_PATH)
    default_check = run_ps(
        r"""
        $cmd = Get-Command $env:TEST_SCRIPT_PATH
        $param = $cmd.Parameters['AdminPort']
        $ast = (Get-Content -Raw $env:TEST_SCRIPT_PATH)
        if ($ast -match '\[int\]\$AdminPort\s*=\s*(\d+)') {
            Write-Output $Matches[1]
        } else {
            exit 1
        }
        """,
        env=env,
    )
    assert default_check.returncode == 0, default_check.stdout + default_check.stderr
    assert default_check.stdout.strip() == "8001"

    # Equal Port and AdminPort must fail non-zero.
    conflict = run_script(["-Port", "18001", "-AdminPort", "18001", "-SkipReverse", "-DryRun"])
    assert conflict.returncode != 0
    assert "different" in (conflict.stdout + conflict.stderr).lower()

    # Occupied AdminPort must be detected and NOT killed.
    worker_port = free_loopback_port()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        admin_port = int(listener.getsockname()[1])
        my_pid = os.getpid()

        res = run_script(["-Port", str(worker_port), "-AdminPort", str(admin_port), "-SkipReverse", "-DryRun"])
        assert res.returncode != 0
        assert str(admin_port) in res.stdout
        assert str(my_pid) in res.stdout

        with socket.create_connection(("127.0.0.1", admin_port), timeout=2) as client:
            conn, _ = listener.accept()
            conn.close()
            assert client is not None
