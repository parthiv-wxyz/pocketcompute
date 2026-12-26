"""Controlled ADB integration for the Windows development transport."""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

logger = logging.getLogger(__name__)


class AdbError(RuntimeError):
    """Base error for controlled ADB operations."""


class AdbUnavailableError(AdbError):
    pass


class AdbCommandError(AdbError):
    pass


class AdbTimeoutError(AdbError):
    pass


class AdbConfigurationError(AdbError, ValueError):
    """Raised when an explicitly configured ADB setting is invalid."""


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
    selected_serial: str | None = None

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
        if self.selected_serial is not None:
            normalized_serial = self.selected_serial.strip()
            if not normalized_serial:
                object.__setattr__(self, "selected_serial", None)
            else:
                validate_serial(normalized_serial)
                object.__setattr__(self, "selected_serial", normalized_serial)

    @classmethod
    def from_environment(cls, *, default_port: int = 8000, env: Mapping[str, str] | None = None) -> "AdbConfig":
        environ = os.environ if env is None else env

        def read_float(name: str, default: float) -> float:
            try:
                return float(environ.get(name, str(default)))
            except ValueError as exc:
                raise ValueError(f"{name} must be numeric") from exc

        def read_int(name: str, default: int) -> int:
            try:
                return int(environ.get(name, str(default)))
            except ValueError as exc:
                raise ValueError(f"{name} must be an integer") from exc

        raw_serial = environ.get("POCKETCOMPUTE_ADB_SERIAL")
        selected_serial = raw_serial.strip() if raw_serial is not None and raw_serial.strip() else None

        return cls(
            executable=environ.get("POCKETCOMPUTE_ADB_PATH", "adb"),
            reverse_port=read_int("POCKETCOMPUTE_USB_PORT", default_port),
            command_timeout_seconds=read_float("POCKETCOMPUTE_ADB_TIMEOUT_SECONDS", 10.0),
            max_retries=read_int("POCKETCOMPUTE_ADB_MAX_RETRIES", 2),
            retry_delay_seconds=read_float("POCKETCOMPUTE_ADB_RETRY_DELAY_SECONDS", 0.25),
            selected_serial=selected_serial,
        )


@dataclass(frozen=True)
class UsbMonitorConfig:
    poll_interval_seconds: float = 2.0
    initial_backoff_seconds: float = 1.0
    max_backoff_seconds: float = 15.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.poll_interval_seconds) or self.poll_interval_seconds <= 0:
            raise ValueError("USB monitor poll interval must be positive")
        if not math.isfinite(self.initial_backoff_seconds) or self.initial_backoff_seconds <= 0:
            raise ValueError("USB monitor initial backoff must be positive")
        if not math.isfinite(self.max_backoff_seconds) or self.max_backoff_seconds < self.initial_backoff_seconds:
            raise ValueError("USB monitor max backoff must not be less than initial backoff")


@dataclass(frozen=True)
class AdbDiscoveryResult:
    executable: str
    source: str
    version: str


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

    def authorized_device(
        self,
        devices: list[AdbDevice] | None = None,
        *,
        selected_serial: str | None = None,
    ) -> AdbDevice:
        candidates = devices if devices is not None else self.list_devices()
        target_serial = selected_serial if selected_serial is not None else getattr(self.config, "selected_serial", None)
        if target_serial is not None:
            validate_serial(target_serial)
            match = next((device for device in candidates if device.serial == target_serial), None)
            if match is None:
                raise AdbCommandError(f"Selected Android device '{target_serial}' is not connected")
            if match.state is AdbDeviceState.UNAUTHORIZED:
                raise AdbCommandError(f"Selected Android device '{target_serial}' requires ADB authorization")
            if match.state is AdbDeviceState.OFFLINE:
                raise AdbCommandError(f"Selected Android device '{target_serial}' is offline in ADB")
            if not match.authorized:
                raise AdbCommandError(f"Selected Android device '{target_serial}' is in unknown ADB state")
            return match
        authorized = [device for device in candidates if device.authorized]
        if not authorized:
            if any(device.state is AdbDeviceState.UNAUTHORIZED for device in candidates):
                raise AdbCommandError("An Android device is connected but ADB authorization is required")
            if any(device.state is AdbDeviceState.OFFLINE for device in candidates):
                raise AdbCommandError("An Android device is offline in ADB")
            if any(device.state is AdbDeviceState.UNKNOWN for device in candidates):
                raise AdbCommandError("An Android device is in an unknown ADB state")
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

    def __init__(self, client: AdbClient, *, on_state_change=None) -> None:
        self.client = client
        self.state = UsbTransportState.DISCONNECTED
        self.device: AdbDevice | None = None
        self.forwarded_serial: str | None = None
        self.last_error: str | None = None
        self.last_cleanup_error: str | None = None
        self._lock = threading.RLock()
        self._on_state_change = on_state_change
        self._last_emitted_forwarded: bool = False
        self._last_emitted_serial: str | None = None

    def set_state_change_callback(self, callback) -> None:
        with self._lock:
            self._on_state_change = callback

    def _emit_transition_if_changed(self) -> None:
        with self._lock:
            callback = self._on_state_change
            forwarded = self.state is UsbTransportState.FORWARDED and self.forwarded_serial is not None
            serial = self.forwarded_serial or (self.device.serial if self.device is not None else None)
            if callback is None:
                self._last_emitted_forwarded = forwarded
                self._last_emitted_serial = serial
                return
            if forwarded == self._last_emitted_forwarded and serial == self._last_emitted_serial:
                return
            self._last_emitted_forwarded = forwarded
            self._last_emitted_serial = serial
            snap = {
                "state": self.state.value,
                "serial": serial,
                "device_state": self.device.state.value if self.device is not None else None,
                "forwarded": forwarded,
                "forwarded_serial": self.forwarded_serial,
                "selected_serial": getattr(self.client.config, "selected_serial", None),
                "last_error": self.last_error,
            }
        try:
            callback(forwarded, snap)
        except Exception:
            logger.debug("USB transport state callback failed", exc_info=True)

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

    def reconcile(self, devices: list[AdbDevice] | None = None) -> AdbDevice:
        """Verify device authorization and ensure the configured reverse mapping exists.

        Preserves an existing valid mapping and never removes unrelated mappings.
        """
        try:
            with self._lock:
                expected_local = f"tcp:{self.client.config.reverse_port}"
                expected_remote = expected_local
                try:
                    candidates = devices if devices is not None else self.client.list_devices()
                    target = self.client.authorized_device(candidates)
                except AdbError as exc:
                    self.device = None
                    self.forwarded_serial = None
                    self.last_error = str(exc)
                    message = str(exc).lower()
                    if "no authorized android device is connected" in message or "is not connected" in message:
                        self.state = UsbTransportState.DISCONNECTED
                    else:
                        self.state = UsbTransportState.ERROR
                    raise

                if self.forwarded_serial is not None and self.forwarded_serial != target.serial:
                    self.forwarded_serial = None

                serial = target.serial
                self.last_cleanup_error = None
                attempted_establish = False
                try:
                    mappings = self.client.list_reverses(serial)
                    matching_local = [(local, remote) for local, remote in mappings if local == expected_local]
                    if matching_local == [(expected_local, expected_remote)]:
                        self.device = target
                        self.forwarded_serial = serial
                        self.state = UsbTransportState.FORWARDED
                        self.last_error = None
                        return target

                    if matching_local:
                        self.client.remove_reverse(serial)

                    attempted_establish = True
                    self.client.establish_reverse(serial)

                    verified = self.client.list_reverses(serial)
                    verified_local = [(local, remote) for local, remote in verified if local == expected_local]
                    if verified_local != [(expected_local, expected_remote)]:
                        raise AdbCommandError(
                            f"ADB reverse mapping verification failed for {expected_local}"
                        )

                    self.device = target
                    self.forwarded_serial = serial
                    self.state = UsbTransportState.FORWARDED
                    self.last_error = None
                    return target
                except AdbError as exc:
                    self.device = None
                    self.forwarded_serial = None
                    self.state = UsbTransportState.ERROR
                    self.last_error = str(exc)
                    if attempted_establish:
                        self._remove_forward_best_effort(serial, primary_error=exc)
                    raise
        finally:
            self._emit_transition_if_changed()

    def mark_disconnected(self, *, reason: str | None = None) -> None:
        with self._lock:
            self.device = None
            self.forwarded_serial = None
            self.state = UsbTransportState.DISCONNECTED
            self.last_error = reason
        self._emit_transition_if_changed()

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "state": self.state.value,
                "serial": self.device.serial if self.device is not None else None,
                "device_state": self.device.state.value if self.device is not None else None,
                "forwarded": self.state is UsbTransportState.FORWARDED and self.forwarded_serial is not None,
                "forwarded_serial": self.forwarded_serial,
                "selected_serial": getattr(self.client.config, "selected_serial", None),
                "last_error": self.last_error,
                "last_cleanup_error": self.last_cleanup_error,
            }

    def close(self) -> None:
        with self._lock:
            self._remove_forward_best_effort(self.forwarded_serial)
            self.device = None
            self.forwarded_serial = None
            self.state = UsbTransportState.DISCONNECTED
        self._emit_transition_if_changed()

    def _remove_forward_best_effort(self, serial: str | None, *, primary_error: AdbError | None = None) -> None:
        if serial is None:
            return
        try:
            self.client.remove_reverse(serial)
        except AdbError as exc:
            self.last_cleanup_error = str(exc)
        if primary_error is not None:
            self.last_error = str(primary_error)


class UsbDeviceMonitor:
    """Lifecycle-aware Windows ADB monitor that automatically recovers reverse forwarding."""

    def __init__(
        self,
        manager: UsbTransportManager,
        config: UsbMonitorConfig = UsbMonitorConfig(),
    ) -> None:
        self.manager = manager
        self.config = config
        self._lock = threading.Lock()
        self._reconcile_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._backoff = config.initial_backoff_seconds
        self._device_states: dict[str, AdbDeviceState] = {}
        self._last_error_logged: str | None = None

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._running = True
            self._backoff = self.config.initial_backoff_seconds
            thread = threading.Thread(
                target=self._run_loop,
                name="pocketcompute-adb-monitor",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True

    def stop(self, *, timeout_seconds: float = 5.0, remove_forward: bool = True) -> None:
        with self._lock:
            self._running = False
            self._stop_event.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_seconds)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
        if remove_forward:
            self.manager.close()
        else:
            self.manager.mark_disconnected(reason="USB monitor stopped")

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def tracked_devices(self) -> dict[str, AdbDeviceState]:
        with self._lock:
            return dict(self._device_states)

    def poll_once(self) -> tuple[UsbTransportState, float]:
        """Run one non-overlapping reconciliation cycle and return (state, next_delay_seconds)."""
        if not self._reconcile_lock.acquire(blocking=False):
            return self.manager.state, self.config.poll_interval_seconds
        try:
            try:
                devices = self.manager.client.list_devices()
            except AdbUnavailableError:
                raise
            except AdbError as exc:
                self._update_tracked_devices([])
                self.manager.mark_disconnected(reason=str(exc))
                delay = self._advance_backoff_and_log(str(exc))
                return UsbTransportState.DISCONNECTED, delay
            self._update_tracked_devices(devices)
            if self._stop_event.is_set():
                return self.manager.state, 0.0
            device = self.manager.reconcile(devices=devices)
            with self._lock:
                self._backoff = self.config.initial_backoff_seconds
                if self._last_error_logged is not None:
                    logger.info(
                        "USB ADB transport recovered for %s on tcp:%d",
                        device.serial,
                        self.manager.client.config.reverse_port,
                    )
                    self._last_error_logged = None
            return UsbTransportState.FORWARDED, self.config.poll_interval_seconds
        except AdbUnavailableError as exc:
            self._update_tracked_devices([])
            self.manager.mark_disconnected(reason=str(exc))
            return UsbTransportState.DISCONNECTED, self._advance_backoff_and_log(str(exc))
        except AdbError as exc:
            message = str(exc)
            if self._is_absent_device_error(message):
                self._log_once(message)
                with self._lock:
                    self._backoff = self.config.initial_backoff_seconds
                return UsbTransportState.DISCONNECTED, self.config.poll_interval_seconds
            if self._is_device_policy_error(message):
                self._log_once(message)
                with self._lock:
                    self._backoff = self.config.initial_backoff_seconds
                return UsbTransportState.ERROR, self.config.poll_interval_seconds
            delay = self._advance_backoff_and_log(message)
            return self.manager.state, delay
        except Exception as exc:
            message = f"Unexpected USB monitor error: {type(exc).__name__}"
            self.manager.mark_disconnected(reason=message)
            delay = self._advance_backoff_and_log(message)
            return UsbTransportState.ERROR, delay
        finally:
            self._reconcile_lock.release()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            _state, delay = self.poll_once()
            if self._stop_event.wait(delay):
                break

    def _update_tracked_devices(self, devices: list[AdbDevice]) -> None:
        next_states = {device.serial: device.state for device in devices}
        with self._lock:
            previous = self._device_states
            for serial in sorted(previous.keys() - next_states.keys()):
                logger.info("ADB device disconnected: %s", serial)
            for serial, state in sorted(next_states.items()):
                if previous.get(serial) != state:
                    logger.info("ADB device %s state: %s", serial, state.value)
            self._device_states = next_states

    def _advance_backoff_and_log(self, message: str) -> float:
        self._log_once(message)
        with self._lock:
            delay = self._backoff
            self._backoff = min(self._backoff * 2.0, self.config.max_backoff_seconds)
            return delay

    def _log_once(self, message: str) -> None:
        with self._lock:
            if message != self._last_error_logged:
                logger.warning("USB ADB monitor: %s", message)
                self._last_error_logged = message

    @staticmethod
    def _is_absent_device_error(message: str) -> bool:
        lowered = message.lower()
        return "no authorized android device is connected" in lowered or "is not connected" in lowered

    @staticmethod
    def _is_device_policy_error(message: str) -> bool:
        lowered = message.lower()
        return any(
            marker in lowered
            for marker in (
                "authorization is required",
                "requires adb authorization",
                "is offline in adb",
                "unknown adb state",
                "multiple authorized android devices",
            )
        )


def _validate_executable_candidate(value: str) -> str:
    candidate = value.strip()
    if not candidate or candidate.startswith("-") or any(ord(char) < 0x20 for char in candidate):
        raise AdbConfigurationError("ADB executable path must be non-empty, must not start with '-', and must not contain control characters")
    return candidate


def _probe_adb_version(
    executable: str,
    *,
    timeout_seconds: float,
    runner=subprocess.run,
) -> str:
    try:
        completed = runner(
            [executable, "version"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            shell=False,
        )
    except FileNotFoundError as exc:
        raise AdbUnavailableError(f"ADB executable is unavailable: {executable}") from exc
    except PermissionError as exc:
        raise AdbUnavailableError(f"ADB executable is not accessible: {executable}") from exc
    except OSError as exc:
        raise AdbUnavailableError(f"Failed to execute ADB candidate {executable}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdbTimeoutError(f"ADB version check timed out for {executable}") from exc
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout or "ADB version check failed").strip()
        raise AdbCommandError(f"ADB version check failed for {executable}: {message[:256]}")
    first_line = next((line.strip() for line in (completed.stdout or "").splitlines() if line.strip()), "")
    if not first_line:
        raise AdbCommandError(f"ADB version check returned empty output for {executable}")
    return first_line[:128]


def _has_path_separator(candidate: str) -> bool:
    return any(sep in candidate for sep in ("/", "\\")) or (len(candidate) >= 2 and candidate[1] == ":")


def resolve_adb_executable(
    *,
    explicit_path: str | None = None,
    env: Mapping[str, str] | None = None,
    path_lookup=shutil.which,
    runner=subprocess.run,
    timeout_seconds: float = 5.0,
    is_file=None,
) -> AdbDiscoveryResult:
    """Resolve and verify an ADB executable without modifying the system.

    Precedence:
    1. Explicit POCKETCOMPUTE_ADB_PATH (fails with AdbConfigurationError if invalid)
    2. ANDROID_HOME/platform-tools/adb.exe
    3. ANDROID_SDK_ROOT/platform-tools/adb.exe
    4. %LOCALAPPDATA%/Android/Sdk/platform-tools/adb.exe
    5. adb on PATH
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("ADB discovery timeout must be positive")

    environ = os.environ if env is None else env
    file_check = (lambda candidate: Path(candidate).is_file()) if is_file is None else is_file

    configured = explicit_path if explicit_path is not None else environ.get("POCKETCOMPUTE_ADB_PATH")
    if configured is not None:
        candidate = _validate_executable_candidate(configured)
        if _has_path_separator(candidate):
            try:
                exists = file_check(candidate)
            except OSError as exc:
                raise AdbConfigurationError(
                    f"Configured POCKETCOMPUTE_ADB_PATH is inaccessible: {candidate}"
                ) from exc
            if not exists:
                raise AdbConfigurationError(
                    f"Configured POCKETCOMPUTE_ADB_PATH does not exist or is not a file: {candidate}"
                )
            resolved_explicit = candidate
        else:
            resolved_from_path = path_lookup(candidate)
            resolved_explicit = resolved_from_path if resolved_from_path else candidate
        try:
            version = _probe_adb_version(resolved_explicit, timeout_seconds=timeout_seconds, runner=runner)
        except AdbError as exc:
            raise AdbConfigurationError(
                f"Configured POCKETCOMPUTE_ADB_PATH could not be executed ({resolved_explicit}): {exc}"
            ) from exc
        return AdbDiscoveryResult(executable=resolved_explicit, source="explicit", version=version)

    candidates: list[tuple[str, str]] = []
    for var_name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = environ.get(var_name, "").strip()
        if root:
            candidates.append((var_name, os.path.join(root, "platform-tools", "adb.exe")))

    local_app_data = environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(
            ("LOCALAPPDATA", os.path.join(local_app_data, "Android", "Sdk", "platform-tools", "adb.exe"))
        )

    path_adb = path_lookup("adb")
    if path_adb:
        candidates.append(("PATH", path_adb))

    seen: set[str] = set()
    failures: list[str] = []
    for source, raw_candidate in candidates:
        try:
            candidate = _validate_executable_candidate(raw_candidate)
        except AdbConfigurationError as exc:
            failures.append(f"{source}: {exc}")
            continue
        dedupe_key = os.path.normcase(os.path.normpath(candidate))
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        try:
            exists = file_check(candidate)
        except OSError as exc:
            failures.append(f"{source} ({candidate}): inaccessible ({exc})")
            continue
        if not exists:
            failures.append(f"{source} ({candidate}): not found")
            continue
        try:
            version = _probe_adb_version(candidate, timeout_seconds=timeout_seconds, runner=runner)
        except AdbError as exc:
            failures.append(f"{source} ({candidate}): {exc}")
            continue
        return AdbDiscoveryResult(executable=candidate, source=source, version=version)

    detail = "; ".join(failures) if failures else "no candidate paths found"
    raise AdbUnavailableError(
        "Could not locate a working ADB executable. Install Android SDK Platform-Tools "
        "or set POCKETCOMPUTE_ADB_PATH explicitly. Checked: " + detail
    )


def discover_adb_config(
    *,
    default_port: int = 8000,
    env: Mapping[str, str] | None = None,
    path_lookup=shutil.which,
    runner=subprocess.run,
    is_file=None,
) -> tuple[AdbConfig, AdbDiscoveryResult]:
    """Load AdbConfig from environment and resolve/verify the ADB executable."""
    environ = os.environ if env is None else env
    base_config = AdbConfig.from_environment(default_port=default_port, env=environ)
    discovery = resolve_adb_executable(
        explicit_path=environ.get("POCKETCOMPUTE_ADB_PATH"),
        env=environ,
        path_lookup=path_lookup,
        runner=runner,
        timeout_seconds=min(base_config.command_timeout_seconds, 5.0),
        is_file=is_file,
    )
    resolved_config = AdbConfig(
        executable=discovery.executable,
        reverse_port=base_config.reverse_port,
        command_timeout_seconds=base_config.command_timeout_seconds,
        max_retries=base_config.max_retries,
        retry_delay_seconds=base_config.retry_delay_seconds,
        selected_serial=base_config.selected_serial,
    )
    return resolved_config, discovery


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
    permanent = (
        "unauthorized",
        "offline",
        "no permissions",
        "unknown device",
        "more than one device",
        "not found",
        "no devices",
    )
    transient = (
        "cannot connect to daemon",
        "connection refused",
        "daemon not running",
        "server",
        "protocol fault",
        "device reset",
    )
    return not any(marker in message for marker in permanent) and any(marker in message for marker in transient)
