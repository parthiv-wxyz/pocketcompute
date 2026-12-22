from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from services.coordinator.adb import AdbClient, AdbCommandError, AdbDeviceState, UsbTransportManager, UsbTransportState
from services.coordinator.app import create_app
from services.coordinator.config import CoordinatorConfig


def request(app, method: str, path: str, *, client: tuple[str, int] = ("127.0.0.1", 12345), **kwargs) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=client)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http_client:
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
