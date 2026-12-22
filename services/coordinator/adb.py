"""Controlled ADB integration for the Windows development transport."""

from __future__ import annotations

import os
import math
import re
import subprocess
import time
import threading
from dataclasses import dataclass
from enum import StrEnum


class AdbError(RuntimeError):
    """Base error for controlled ADB operations."""


class AdbUnavailableError(AdbError):
    pass


class AdbCommandError(AdbError):
    pass


class AdbTimeoutError(AdbError):
    pass


class AdbDeviceState(StrEnum):
    DEVICE = "device"
    UNAUTHORIZED = "unauthorized"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


class UsbTransportState(StrEnum):
    DISCONNECTED = "disconnected"
    DISCOVERING = "discovering"
    AVAILABLE = "available"
    FORWARDED = "forwarded"
    ERROR = "error"


@dataclass(frozen=True)
class AdbConfig:
    executable: str = "adb"
    reverse_port: int = 8000
    command_timeout_seconds: float = 10.0
    max_retries: int = 2
    retry_delay_seconds: float = 0.25

    def __post_init__(self) -> None:
        object.__setattr__(self, "executable", self.executable.strip())
        executable = self.executable.strip()
        if not executable or executable.startswith("-") or any(ord(char) < 0x20 for char in executable):
            raise ValueError("ADB executable must not be empty")
        if not 1 <= self.reverse_port <= 65535:
            raise ValueError("ADB reverse port must be between 1 and 65535")
        if not math.isfinite(self.command_timeout_seconds) or self.command_timeout_seconds <= 0:
            raise ValueError("ADB command timeout must be positive")
        if not 0 <= self.max_retries <= 5:
            raise ValueError("ADB max retries must be between 0 and 5")
        if not math.isfinite(self.retry_delay_seconds) or self.retry_delay_seconds < 0:
            raise ValueError("ADB retry delay must not be negative")

    @classmethod
    def from_environment(cls) -> "AdbConfig":
        def read_float(name: str, default: float) -> float:
            try:
                return float(os.getenv(name, str(default)))
            except ValueError as exc:
                raise ValueError(f"{name} must be numeric") from exc

        def read_int(name: str, default: int) -> int:
            try:
                return int(os.getenv(name, str(default)))
            except ValueError as exc:
                raise ValueError(f"{name} must be an integer") from exc

        return cls(
            executable=os.getenv("POCKETCOMPUTE_ADB_PATH", "adb"),
            reverse_port=read_int("POCKETCOMPUTE_USB_PORT", 8000),
            command_timeout_seconds=read_float("POCKETCOMPUTE_ADB_TIMEOUT_SECONDS", 10.0),
            max_retries=read_int("POCKETCOMPUTE_ADB_MAX_RETRIES", 2),
            retry_delay_seconds=read_float("POCKETCOMPUTE_ADB_RETRY_DELAY_SECONDS", 0.25),
        )


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: AdbDeviceState
    details: dict[str, str]

    @property
    def authorized(self) -> bool:
        return self.state is AdbDeviceState.DEVICE


@dataclass(frozen=True)
class AdbCommandResult:
    stdout: str
    stderr: str


class AdbClient:
    """Runs a fixed, argument-list-only ADB command set; no shell input is accepted."""

    def __init__(self, config: AdbConfig, *, runner=subprocess.run) -> None:
        self.config = config
        self._runner = runner

    def _run(self, *arguments: str, serial: str | None = None) -> AdbCommandResult:
        if serial is not None:
            validate_serial(serial)
        command = [self.config.executable]
        if serial is not None:
            command.extend(["-s", serial])
        command.extend(arguments)
        try:
            completed = self._runner(
                command,
                capture_output=True,
                text=True,
                timeout=self.config.command_timeout_seconds,
                check=False,
                shell=False,
            )
        except FileNotFoundError as exc:
            raise AdbUnavailableError("ADB executable is unavailable") from exc
        except subprocess.TimeoutExpired as exc:
            raise AdbTimeoutError("ADB command timed out") from exc
        if completed.returncode != 0:
            message = (completed.stderr or completed.stdout or "ADB command failed").strip()
            raise AdbCommandError(message[:256])
        return AdbCommandResult(completed.stdout or "", completed.stderr or "")

    def list_devices(self) -> list[AdbDevice]:
        result = self._run("devices", "-l")
        devices: list[AdbDevice] = []
        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("List of devices attached") or line.startswith("*"):
                continue
            fields = line.split()
            if len(fields) < 2:
                continue
            serial, raw_state = fields[0], fields[1]
            if not is_valid_serial(serial):
                continue
            try:
                state = AdbDeviceState(raw_state)
            except ValueError:
                state = AdbDeviceState.UNKNOWN
            details = {
                key.removeprefix("x-"): value
                for field in fields[2:]
                if ":" in field
                for key, value in [field.split(":", 1)]
            }
            devices.append(AdbDevice(serial=serial, state=state, details=details))
        return devices

    def authorized_device(self, devices: list[AdbDevice] | None = None) -> AdbDevice:
        candidates = devices if devices is not None else self.list_devices()
        authorized = [device for device in candidates if device.authorized]
        if not authorized:
            if any(device.state is AdbDeviceState.UNAUTHORIZED for device in candidates):
                raise AdbCommandError("An Android device is connected but ADB authorization is required")
            if any(device.state is AdbDeviceState.OFFLINE for device in candidates):
                raise AdbCommandError("An Android device is offline in ADB")
            raise AdbCommandError("No authorized Android device is connected")
        if len(authorized) > 1:
            raise AdbCommandError("Multiple authorized Android devices are connected; select one explicitly")
        return authorized[0]

    def establish_reverse(self, serial: str) -> AdbCommandResult:
        validate_serial(serial)
        last_error: AdbError | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                return self._run(
                    "reverse",
                    f"tcp:{self.config.reverse_port}",
                    f"tcp:{self.config.reverse_port}",
                    serial=serial,
                )
            except AdbError as exc:
                last_error = exc
                if not is_retryable_adb_error(exc) or attempt >= self.config.max_retries:
                    break
                if self.config.retry_delay_seconds:
                    time.sleep(self.config.retry_delay_seconds)
        assert last_error is not None
        raise last_error

    def remove_reverse(self, serial: str) -> AdbCommandResult:
        validate_serial(serial)
        return self._run("reverse", "--remove", f"tcp:{self.config.reverse_port}", serial=serial)

    def list_reverses(self, serial: str) -> list[tuple[str, str]]:
        validate_serial(serial)
        result = self._run("reverse", "--list", serial=serial)
        mappings: list[tuple[str, str]] = []
        for line in result.stdout.splitlines():
            fields = line.split()
            socket_fields = [field for field in fields if _is_socket_spec(field)]
            if len(socket_fields) < 2:
                continue
            mappings.append((socket_fields[-2], socket_fields[-1]))
        return mappings


class UsbTransportManager:
    """Tracks ADB availability independently from worker pairing or sessions."""

    def __init__(self, client: AdbClient) -> None:
        self.client = client
        self.state = UsbTransportState.DISCONNECTED
        self.device: AdbDevice | None = None
        self.forwarded_serial: str | None = None
        self.last_error: str | None = None
        self.last_cleanup_error: str | None = None
        self._lock = threading.RLock()

    def discover(self) -> list[AdbDevice]:
        with self._lock:
            self.state = UsbTransportState.DISCOVERING
            self.device = None
            self.last_error = None
            try:
                devices = self.client.list_devices()
                self.device = self.client.authorized_device(devices)
                self.state = UsbTransportState.AVAILABLE
                return devices
            except AdbError as exc:
                self.state = UsbTransportState.ERROR
                self.last_error = str(exc)
                raise

    def establish(self) -> AdbDevice:
        with self._lock:
            if self.state is UsbTransportState.FORWARDED:
                self.close()
            self.discover()
            assert self.device is not None
            serial = self.device.serial
            self.forwarded_serial = serial
            self.last_cleanup_error = None
            try:
                for local, _remote in self.client.list_reverses(serial):
                    if local == f"tcp:{self.client.config.reverse_port}":
                        self.client.remove_reverse(serial)
                self.client.establish_reverse(serial)
                self.state = UsbTransportState.FORWARDED
                return self.device
            except AdbError as exc:
                self.state = UsbTransportState.ERROR
                self.last_error = str(exc)
                self._remove_forward_best_effort(serial, primary_error=exc)
                raise

    def close(self) -> None:
        with self._lock:
            self._remove_forward_best_effort(self.forwarded_serial)
            self.device = None
            self.forwarded_serial = None
            self.state = UsbTransportState.DISCONNECTED

    def _remove_forward_best_effort(self, serial: str | None, *, primary_error: AdbError | None = None) -> None:
        if serial is None:
            return
        try:
            self.client.remove_reverse(serial)
        except AdbError as exc:
            self.last_cleanup_error = str(exc)
        if primary_error is not None:
            self.last_error = str(primary_error)


SERIAL_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]+$")


def is_valid_serial(serial: str) -> bool:
    return bool(serial) and not serial.startswith("-") and bool(SERIAL_PATTERN.fullmatch(serial))


def validate_serial(serial: str) -> str:
    if not is_valid_serial(serial):
        raise ValueError("Invalid ADB serial identifier")
    return serial


def _is_socket_spec(value: str) -> bool:
    return value.startswith(("tcp:", "localabstract:", "localreserved:", "localfilesystem:", "jdwp:", "vsock:"))


def is_retryable_adb_error(error: AdbError) -> bool:
    if isinstance(error, (AdbUnavailableError, AdbTimeoutError)):
        return isinstance(error, AdbTimeoutError)
    message = str(error).lower()
    permanent = ("unauthorized", "offline", "no permissions", "unknown device", "more than one device")
    transient = ("cannot connect to daemon", "connection refused", "daemon not running", "server")
    return not any(marker in message for marker in permanent) and any(marker in message for marker in transient)
