from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from services.coordinator.adb import (
    AdbClient,
    AdbCommandError,
    AdbConfig,
    AdbConfigurationError,
    AdbDevice,
    AdbDeviceState,
    AdbDiscoveryResult,
    AdbTimeoutError,
    AdbUnavailableError,
    UsbDeviceMonitor,
    UsbMonitorConfig,
    UsbTransportManager,
    UsbTransportState,
)
from services.coordinator.app import create_app
from services.coordinator.config import CoordinatorConfig


def request(app, method: str, path: str, *, client: tuple[str, int] = ("127.0.0.1", 12345), **kwargs) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=client)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as http_client:
            return await http_client.request(method, path, **kwargs)

    return asyncio.run(run())


def test_local_connectivity_announcement_reports_identity(tmp_path: Path):
    app = create_app(tmp_path / "connectivity.sqlite3", admin_token="test-coordinator-token")
    response = request(
        app,
        "POST",
        "/api/v1/connectivity/announce",
        json={
            "app_id": "com.pocketcompute.androidworker",
            "app_version": "0.1.0",
            "device_id": "android-device-id",
            "platform": "android",
            "transport": "usb-adb",
            "protocol_version": "1.0.0",
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "connected"
    assert response.json()["coordinator_id"] == "windows-coordinator"


def test_connectivity_announcement_rejects_non_loopback(tmp_path: Path):
    app = create_app(tmp_path / "connectivity.sqlite3", admin_token="test-coordinator-token")
    response = request(
        app,
        "POST",
        "/api/v1/connectivity/announce",
        client=("192.168.1.20", 12345),
        json={"app_id": "app", "app_version": "0.1.0", "device_id": "device"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "connectivity_requires_loopback"


def test_connectivity_announcement_rejects_protocol_mismatch_and_accepts_ipv6_loopback(tmp_path: Path):
    app = create_app(tmp_path / "connectivity.sqlite3", admin_token="test-coordinator-token")
    mismatch = request(app, "POST", "/api/v1/connectivity/announce", json={"app_id": "app", "app_version": "0.1.0", "device_id": "device", "protocol_version": "2.0.0"})
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "protocol_version_incompatible"
    ipv6 = request(app, "POST", "/api/v1/connectivity/announce", client=("::1", 12345), json={"app_id": "app", "app_version": "0.1.0", "device_id": "device"})
    assert ipv6.status_code == 200


def test_connectivity_announcement_identity_validation(tmp_path: Path):
    app = create_app(tmp_path / "connectivity.sqlite3", admin_token="test-coordinator-token")
    invalid = request(app, "POST", "/api/v1/connectivity/announce", json={"app_id": "bad id", "app_version": "0.1.0", "device_id": "device"})
    assert invalid.status_code == 422


def test_usb_transport_manager_tracks_discovery_forwarding_and_cleanup():
    class FakeAdb:
        config = type("Config", (), {"reverse_port": 8000})()

        def list_devices(self):
            return [type("Device", (), {"serial": "phone", "state": AdbDeviceState.DEVICE, "authorized": True})()]

        def authorized_device(self, devices):
            return devices[0]

        def establish_reverse(self, serial):
            assert serial == "phone"

        def list_reverses(self, serial):
            return []

        def remove_reverse(self, serial):
            assert serial == "phone"

    manager = UsbTransportManager(FakeAdb())
    assert manager.state is UsbTransportState.DISCONNECTED
    assert manager.establish().serial == "phone"
    assert manager.state is UsbTransportState.FORWARDED
    manager.close()
    assert manager.state is UsbTransportState.DISCONNECTED
    assert manager.device is None


def test_transport_manager_cleans_partial_forward_and_reestablishes_safely():
    class FakeAdb:
        config = type("Config", (), {"reverse_port": 8000})()

        def __init__(self):
            self.fail = True
            self.removals = 0
            self.establishments = 0

        def list_devices(self):
            return [type("Device", (), {"serial": "phone", "state": AdbDeviceState.DEVICE, "authorized": True})()]

        def authorized_device(self, devices):
            return devices[0]

        def list_reverses(self, serial):
            return []

        def establish_reverse(self, serial):
            self.establishments += 1
            if self.fail:
                raise AdbCommandError("partial forward")

        def remove_reverse(self, serial):
            self.removals += 1

    fake = FakeAdb()
    manager = UsbTransportManager(fake)
    try:
        manager.establish()
    except AdbCommandError:
        pass
    assert fake.removals == 1
    fake.fail = False
    manager.establish()
    manager.establish()
    assert fake.establishments == 3
    assert manager.forwarded_serial == "phone"
    manager.close()
    assert manager.state is UsbTransportState.DISCONNECTED


def test_transport_manager_preserves_primary_error_when_cleanup_fails():
    class FailingCleanupAdb:
        config = type("Config", (), {"reverse_port": 8000})()

        def list_devices(self):
            return [type("Device", (), {"serial": "phone", "state": AdbDeviceState.DEVICE, "authorized": True})()]

        def authorized_device(self, devices):
            return devices[0]

        def list_reverses(self, serial):
            return []

        def establish_reverse(self, serial):
            raise AdbCommandError("primary establish failure")

        def remove_reverse(self, serial):
            raise AdbCommandError("secondary cleanup failure")

    manager = UsbTransportManager(FailingCleanupAdb())
    try:
        manager.establish()
    except AdbCommandError as error:
        assert str(error) == "primary establish failure"
    assert manager.last_error == "primary establish failure"
    assert manager.last_cleanup_error == "secondary cleanup failure"


def test_transport_manager_state_is_safe_under_concurrent_establishment():
    class FakeAdb:
        config = type("Config", (), {"reverse_port": 8000})()

        def list_devices(self):
            return [type("Device", (), {"serial": "phone", "state": AdbDeviceState.DEVICE, "authorized": True})()]

        def authorized_device(self, devices):
            return devices[0]

        def list_reverses(self, serial):
            return []

        def establish_reverse(self, serial):
            return None

        def remove_reverse(self, serial):
            return None

    manager = UsbTransportManager(FakeAdb())
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: manager.establish().serial, range(2)))
    assert manager.state is UsbTransportState.FORWARDED
    manager.close()


class ScriptedAdb:
    """Thread-safe fake ADB client simulating device presence, mappings, and transient errors."""

    def __init__(self, *, port: int = 8000, selected_serial: str | None = None) -> None:
        self.config = AdbConfig(
            reverse_port=port,
            max_retries=1,
            retry_delay_seconds=0,
            selected_serial=selected_serial,
        )
        self.lock = threading.Lock()
        self.devices: list[AdbDevice] = []
        self.reverses: dict[str, list[tuple[str, str]]] = {}
        self.list_devices_error: Exception | None = None
        self.list_reverses_error: Exception | None = None
        self.establish_error: Exception | None = None
        self.drop_mapping_after_establish = False
        self.establish_calls: list[str] = []
        self.remove_calls: list[str] = []
        self.list_reverses_calls: list[str] = []

    def _real_client(self) -> AdbClient:
        return AdbClient(self.config, runner=lambda *args, **kwargs: None)

    def list_devices(self) -> list[AdbDevice]:
        with self.lock:
            if self.list_devices_error is not None:
                raise self.list_devices_error
            return list(self.devices)

    def authorized_device(self, devices: list[AdbDevice] | None = None, *, selected_serial: str | None = None) -> AdbDevice:
        return self._real_client().authorized_device(devices, selected_serial=selected_serial)

    def list_reverses(self, serial: str) -> list[tuple[str, str]]:
        with self.lock:
            self.list_reverses_calls.append(serial)
            if self.list_reverses_error is not None:
                raise self.list_reverses_error
            return list(self.reverses.get(serial, []))

    def establish_reverse(self, serial: str) -> None:
        with self.lock:
            self.establish_calls.append(serial)
            if self.establish_error is not None:
                raise self.establish_error
            if self.drop_mapping_after_establish:
                return
            port = self.config.reverse_port
            existing = [pair for pair in self.reverses.get(serial, []) if pair[0] != f"tcp:{port}"]
            existing.append((f"tcp:{port}", f"tcp:{port}"))
            self.reverses[serial] = existing

    def remove_reverse(self, serial: str) -> None:
        with self.lock:
            self.remove_calls.append(serial)
            port = self.config.reverse_port
            self.reverses[serial] = [pair for pair in self.reverses.get(serial, []) if pair[0] != f"tcp:{port}"]


def _device(serial: str, state: AdbDeviceState = AdbDeviceState.DEVICE) -> AdbDevice:
    return AdbDevice(serial=serial, state=state, details={})


def test_monitor_forwards_device_connected_at_startup():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager, UsbMonitorConfig(poll_interval_seconds=0.05, initial_backoff_seconds=0.02, max_backoff_seconds=0.1))

    assert monitor.start() is True
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and manager.state is not UsbTransportState.FORWARDED:
            time.sleep(0.01)
        assert manager.state is UsbTransportState.FORWARDED
        assert manager.forwarded_serial == "phone-1"
        assert fake.reverses["phone-1"] == [("tcp:8000", "tcp:8000")]
    finally:
        monitor.stop(remove_forward=True)
    assert not monitor.is_running()
    assert manager.state is UsbTransportState.DISCONNECTED


def test_monitor_marks_disconnected_when_usb_removed():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager, UsbMonitorConfig(poll_interval_seconds=2.0, initial_backoff_seconds=0.5, max_backoff_seconds=4.0))

    state, delay = monitor.poll_once()
    assert state is UsbTransportState.FORWARDED
    assert delay == 2.0

    # Simulate USB cable removal.
    fake.devices = []
    fake.reverses.clear()
    state, delay = monitor.poll_once()
    assert state is UsbTransportState.DISCONNECTED
    assert manager.state is UsbTransportState.DISCONNECTED
    assert manager.forwarded_serial is None
    assert manager.device is None
    assert manager.snapshot()["forwarded"] is False
    assert delay == 2.0
    assert monitor.tracked_devices() == {}


def test_monitor_restores_reverse_mapping_on_reconnect():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager)

    assert monitor.poll_once()[0] is UsbTransportState.FORWARDED
    assert len(fake.establish_calls) == 1

    # Unplug and replug without reverse mapping.
    fake.devices = []
    fake.reverses.clear()
    assert monitor.poll_once()[0] is UsbTransportState.DISCONNECTED

    fake.devices = [_device("phone-1")]
    assert monitor.poll_once()[0] is UsbTransportState.FORWARDED
    assert len(fake.establish_calls) == 2
    assert fake.reverses["phone-1"] == [("tcp:8000", "tcp:8000")]


def test_reconcile_preserves_valid_mapping_and_unrelated_reverses():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    fake.reverses["phone-1"] = [("tcp:9000", "tcp:9000"), ("tcp:8000", "tcp:8000")]
    manager = UsbTransportManager(fake)

    device = manager.reconcile()
    assert device.serial == "phone-1"
    assert manager.state is UsbTransportState.FORWARDED
    assert fake.remove_calls == []
    assert fake.establish_calls == []
    assert fake.reverses["phone-1"] == [("tcp:9000", "tcp:9000"), ("tcp:8000", "tcp:8000")]


def test_reconcile_replaces_stale_mapping_and_preserves_unrelated():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    fake.reverses["phone-1"] = [("tcp:9000", "tcp:9000"), ("tcp:8000", "tcp:9999")]
    manager = UsbTransportManager(fake)

    manager.reconcile()
    assert manager.state is UsbTransportState.FORWARDED
    assert fake.remove_calls == ["phone-1"]
    assert fake.establish_calls == ["phone-1"]
    assert ("tcp:9000", "tcp:9000") in fake.reverses["phone-1"]
    assert ("tcp:8000", "tcp:8000") in fake.reverses["phone-1"]
    assert ("tcp:8000", "tcp:9999") not in fake.reverses["phone-1"]


def test_monitor_does_not_forward_unauthorized_device():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-unauth", AdbDeviceState.UNAUTHORIZED)]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager)

    state, delay = monitor.poll_once()
    assert state is UsbTransportState.ERROR
    assert delay == monitor.config.poll_interval_seconds
    assert manager.state is UsbTransportState.ERROR
    assert manager.forwarded_serial is None
    assert fake.establish_calls == []
    assert monitor.tracked_devices() == {"phone-unauth": AdbDeviceState.UNAUTHORIZED}


def test_monitor_recovers_when_offline_device_becomes_authorized():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1", AdbDeviceState.OFFLINE)]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager)

    assert monitor.poll_once()[0] is UsbTransportState.ERROR
    assert fake.establish_calls == []
    assert monitor.tracked_devices() == {"phone-1": AdbDeviceState.OFFLINE}

    fake.devices = [_device("phone-1", AdbDeviceState.DEVICE)]
    assert monitor.poll_once()[0] is UsbTransportState.FORWARDED
    assert fake.establish_calls == ["phone-1"]
    assert monitor.tracked_devices() == {"phone-1": AdbDeviceState.DEVICE}


def test_monitor_recovers_after_adb_server_restart():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager, UsbMonitorConfig(poll_interval_seconds=2.0, initial_backoff_seconds=0.5, max_backoff_seconds=4.0))

    assert monitor.poll_once()[0] is UsbTransportState.FORWARDED

    # Simulate ADB server restart (error on list_devices, mapping cleared).
    fake.list_devices_error = AdbCommandError("cannot connect to daemon at tcp:5037")
    fake.reverses.clear()
    state1, delay1 = monitor.poll_once()
    assert state1 is UsbTransportState.DISCONNECTED
    assert manager.state is UsbTransportState.DISCONNECTED
    assert manager.snapshot()["forwarded"] is False
    assert delay1 == 0.5
    state2, delay2 = monitor.poll_once()
    assert state2 is UsbTransportState.DISCONNECTED
    assert manager.state is UsbTransportState.DISCONNECTED
    assert delay2 == 1.0

    # Server comes back up; mapping is recreated and backoff resets.
    fake.list_devices_error = None
    state, delay_recovered = monitor.poll_once()
    assert state is UsbTransportState.FORWARDED
    assert delay_recovered == 2.0
    assert fake.reverses["phone-1"] == [("tcp:8000", "tcp:8000")]


@pytest.mark.parametrize(
    "error",
    [
        AdbCommandError("cannot connect to daemon at tcp:5037"),
        AdbTimeoutError("ADB command timed out"),
    ],
)
def test_monitor_clears_forwarded_state_on_transient_discovery_error_and_recovers(error: Exception):
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(
        manager,
        UsbMonitorConfig(poll_interval_seconds=2.0, initial_backoff_seconds=0.5, max_backoff_seconds=2.0),
    )

    state, delay = monitor.poll_once()
    assert state is UsbTransportState.FORWARDED
    assert manager.snapshot()["forwarded"] is True
    assert delay == 2.0

    # Transient list_devices() failure must clear stale FORWARDED state and back off.
    fake.list_devices_error = error
    state1, delay1 = monitor.poll_once()
    assert state1 is UsbTransportState.DISCONNECTED
    assert manager.state is UsbTransportState.DISCONNECTED
    assert manager.device is None
    assert manager.forwarded_serial is None
    assert manager.last_error == str(error)
    assert manager.snapshot()["forwarded"] is False
    assert monitor.tracked_devices() == {}
    assert delay1 == 0.5

    state2, delay2 = monitor.poll_once()
    assert state2 is UsbTransportState.DISCONNECTED
    assert delay2 == 1.0

    # Once ADB responds again, forwarding and backoff recover cleanly.
    fake.list_devices_error = None
    fake.reverses.clear()
    recovered_state, recovered_delay = monitor.poll_once()
    assert recovered_state is UsbTransportState.FORWARDED
    assert manager.state is UsbTransportState.FORWARDED
    assert manager.forwarded_serial == "phone-1"
    assert manager.last_error is None
    assert manager.snapshot()["forwarded"] is True
    assert recovered_delay == 2.0
    assert fake.reverses["phone-1"] == [("tcp:8000", "tcp:8000")]


def test_multiple_device_ambiguity_and_explicit_serial_selection():
    fake_ambiguous = ScriptedAdb()
    fake_ambiguous.devices = [_device("phone-a"), _device("phone-b")]
    ambiguous_monitor = UsbDeviceMonitor(UsbTransportManager(fake_ambiguous))

    state, _delay = ambiguous_monitor.poll_once()
    assert state is UsbTransportState.ERROR
    assert fake_ambiguous.establish_calls == []

    # With explicit serial selection, only the chosen device receives forwarding.
    fake_selected = ScriptedAdb(selected_serial="phone-b")
    fake_selected.devices = [_device("phone-a"), _device("phone-b")]
    selected_monitor = UsbDeviceMonitor(UsbTransportManager(fake_selected))

    assert selected_monitor.poll_once()[0] is UsbTransportState.FORWARDED
    assert fake_selected.establish_calls == ["phone-b"]
    assert "phone-a" not in fake_selected.reverses


def test_monitor_handles_repeated_disconnect_reconnect_cycles():
    fake = ScriptedAdb()
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager)

    for _ in range(4):
        fake.devices = []
        fake.reverses.clear()
        assert monitor.poll_once()[0] is UsbTransportState.DISCONNECTED
        assert manager.forwarded_serial is None

        fake.devices = [_device("phone-1")]
        assert monitor.poll_once()[0] is UsbTransportState.FORWARDED
        assert manager.forwarded_serial == "phone-1"
        assert fake.reverses["phone-1"] == [("tcp:8000", "tcp:8000")]

    assert len(fake.establish_calls) == 4


def test_monitor_retries_forwarding_failure_with_bounded_backoff_and_verifies_mapping():
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    fake.establish_error = AdbTimeoutError("ADB command timed out")
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(
        manager,
        UsbMonitorConfig(poll_interval_seconds=2.0, initial_backoff_seconds=1.0, max_backoff_seconds=3.0),
    )

    _, delay1 = monitor.poll_once()
    _, delay2 = monitor.poll_once()
    _, delay3 = monitor.poll_once()
    assert (delay1, delay2, delay3) == (1.0, 2.0, 3.0)
    assert manager.state is UsbTransportState.ERROR

    # Even if establish_reverse returns without error, missing mapping fails verification.
    fake.establish_error = None
    fake.drop_mapping_after_establish = True
    state, delay4 = monitor.poll_once()
    assert state is UsbTransportState.ERROR
    assert "verification failed" in (manager.last_error or "").lower()
    assert delay4 == 3.0

    # Once verification succeeds, transport transitions to FORWARDED and backoff resets.
    fake.drop_mapping_after_establish = False
    state, delay5 = monitor.poll_once()
    assert state is UsbTransportState.FORWARDED
    assert delay5 == 2.0
    assert fake.reverses["phone-1"] == [("tcp:8000", "tcp:8000")]


def test_coordinator_lifespan_starts_and_stops_usb_monitor_cleanly(tmp_path: Path):
    fake = ScriptedAdb()
    fake.devices = [_device("phone-1")]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager, UsbMonitorConfig(poll_interval_seconds=0.05, initial_backoff_seconds=0.02, max_backoff_seconds=0.1))
    app = create_app(tmp_path / "lifespan.sqlite3", admin_token="test-coordinator-token", usb_monitor=monitor)

    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and manager.state is not UsbTransportState.FORWARDED:
            time.sleep(0.01)
        assert monitor.is_running()
        assert manager.state is UsbTransportState.FORWARDED
        assert client.get("/health").status_code == 200

    assert not monitor.is_running()
    assert manager.state is UsbTransportState.DISCONNECTED
    assert fake.remove_calls == ["phone-1"]


def test_monitor_prevents_duplicate_instances_and_overlapping_reconciles():
    entered = threading.Event()
    release = threading.Event()
    in_flight = 0
    max_in_flight = 0
    guard = threading.Lock()

    class BlockingAdb(ScriptedAdb):
        def list_reverses(self, serial: str) -> list[tuple[str, str]]:
            nonlocal in_flight, max_in_flight
            with guard:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            entered.set()
            release.wait(timeout=2.0)
            try:
                return super().list_reverses(serial)
            finally:
                with guard:
                    in_flight -= 1

    fake = BlockingAdb()
    fake.devices = [_device("phone-1")]
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(manager, UsbMonitorConfig(poll_interval_seconds=5.0, initial_backoff_seconds=1.0, max_backoff_seconds=5.0))

    assert monitor.start() is True
    assert monitor.start() is False
    try:
        assert entered.wait(timeout=2.0)
        # Concurrent poll_once() must return immediately without overlapping forwarding.
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: monitor.poll_once(), range(4)))
        assert max_in_flight == 1
    finally:
        release.set()
        monitor.stop(remove_forward=True)

    assert not monitor.is_running()


def test_monitor_handles_unavailable_adb_with_backoff():
    fake = ScriptedAdb()
    fake.list_devices_error = AdbUnavailableError("ADB executable is unavailable")
    manager = UsbTransportManager(fake)
    monitor = UsbDeviceMonitor(
        manager,
        UsbMonitorConfig(poll_interval_seconds=2.0, initial_backoff_seconds=0.5, max_backoff_seconds=1.0),
    )

    state1, delay1 = monitor.poll_once()
    state2, delay2 = monitor.poll_once()
    state3, delay3 = monitor.poll_once()
    assert (state1, state2, state3) == (UsbTransportState.DISCONNECTED,) * 3
    assert (delay1, delay2, delay3) == (0.5, 1.0, 1.0)


def test_adb_config_validates_selected_serial_and_monitor_config():
    assert AdbConfig(selected_serial="abc123").selected_serial == "abc123"
    assert AdbConfig(selected_serial="  ").selected_serial is None
    with pytest.raises(ValueError):
        AdbConfig(selected_serial="-invalid")
    with pytest.raises(ValueError):
        UsbMonitorConfig(poll_interval_seconds=0)
    with pytest.raises(ValueError):
        UsbMonitorConfig(initial_backoff_seconds=2.0, max_backoff_seconds=1.0)


def test_coordinator_lifespan_auto_discovers_adb_and_starts_stops_monitor(tmp_path: Path, monkeypatch):
    discovery_order: list[str] = []

    def fake_resolver(*, default_port: int):
        discovery_order.append(f"discover:{default_port}")
        return (
            AdbConfig(executable="C:\\sdk\\platform-tools\\adb.exe", reverse_port=default_port, retry_delay_seconds=0),
            AdbDiscoveryResult(
                executable="C:\\sdk\\platform-tools\\adb.exe",
                source="ANDROID_HOME",
                version="Android Debug Bridge version 1.0.41",
            ),
        )

    def fake_adb_run(cmd, **kwargs):
        discovery_order.append(cmd[1] if len(cmd) > 1 else cmd[0])
        assert kwargs["shell"] is False
        return type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    config = CoordinatorConfig(
        database_path=tmp_path / "auto.sqlite3",
        admin_token="test-coordinator-token",
        host="127.0.0.1",
        port=8123,
        usb_auto_monitor=True,
    )
    app = create_app(config=config, adb_config_resolver=fake_resolver)
    monkeypatch.setattr("services.coordinator.adb.subprocess.run", fake_adb_run)

    with TestClient(app, base_url="http://127.0.0.1:8123", client=("127.0.0.1", 50000)) as client:
        assert client.get("/health").status_code == 200
        assert app.state.adb_discovery is not None
        assert app.state.adb_discovery.source == "ANDROID_HOME"
        assert app.state.usb_monitor is not None
        assert app.state.usb_monitor.is_running()
        assert discovery_order[0] == "discover:8123"

    assert not app.state.usb_monitor.is_running()
    assert app.state.usb_transport.state is UsbTransportState.DISCONNECTED


def test_coordinator_lifespan_handles_missing_adb_gracefully_and_rejects_bad_explicit(tmp_path: Path):
    def missing_resolver(*, default_port: int):
        raise AdbUnavailableError("ADB not installed")

    config = CoordinatorConfig(
        database_path=tmp_path / "missing-adb.sqlite3",
        admin_token="test-coordinator-token",
        usb_auto_monitor=True,
    )
    app = create_app(config=config, adb_config_resolver=missing_resolver)
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        assert client.get("/health").status_code == 200
        assert app.state.adb_discovery is None
        assert app.state.usb_monitor is None

    def invalid_explicit_resolver(*, default_port: int):
        raise AdbConfigurationError("Configured POCKETCOMPUTE_ADB_PATH does not exist")

    bad_app = create_app(config=config, adb_config_resolver=invalid_explicit_resolver)
    with pytest.raises(AdbConfigurationError, match="POCKETCOMPUTE_ADB_PATH"):
        with TestClient(bad_app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)):
            pass
