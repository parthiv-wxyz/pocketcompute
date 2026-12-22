from __future__ import annotations

from unittest.mock import Mock

import pytest

from services.coordinator.adb import (
    AdbClient,
    AdbCommandError,
    AdbConfig,
    AdbDeviceState,
    AdbTimeoutError,
    AdbUnavailableError,
    is_valid_serial,
)


def completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    return Mock(stdout=stdout, stderr=stderr, returncode=returncode)


def test_adb_output_parsing_and_device_states():
    runner = Mock(return_value=completed("List of devices attached\nabc123\tdevice product:phone model:Pixel_7\nnope\tunauthorized\nold\toffline\n"))
    client = AdbClient(AdbConfig(), runner=runner)

    devices = client.list_devices()

    assert [(device.serial, device.state) for device in devices] == [
        ("abc123", AdbDeviceState.DEVICE),
        ("nope", AdbDeviceState.UNAUTHORIZED),
        ("old", AdbDeviceState.OFFLINE),
    ]
    assert devices[0].details["product"] == "phone"
    assert client.authorized_device(devices).serial == "abc123"


@pytest.mark.parametrize("state", [AdbDeviceState.UNAUTHORIZED, AdbDeviceState.OFFLINE])
def test_unauthorized_or_offline_device_is_rejected(state):
    client = AdbClient(AdbConfig(), runner=Mock())
    with pytest.raises(AdbCommandError):
        client.authorized_device([Mock(serial="phone", state=state, authorized=False)])


def test_multiple_authorized_devices_are_rejected():
    client = AdbClient(AdbConfig(), runner=Mock())
    devices = [Mock(serial="one", state=AdbDeviceState.DEVICE, authorized=True), Mock(serial="two", state=AdbDeviceState.DEVICE, authorized=True)]
    with pytest.raises(AdbCommandError, match="Multiple"):
        client.authorized_device(devices)


def test_reverse_command_construction_and_cleanup():
    runner = Mock(side_effect=[completed(), completed()])
    client = AdbClient(AdbConfig(executable="adb-test", reverse_port=8765), runner=runner)

    client.establish_reverse("abc123")
    client.remove_reverse("abc123")

    assert runner.call_args_list[0].args[0] == ["adb-test", "-s", "abc123", "reverse", "tcp:8765", "tcp:8765"]
    assert runner.call_args_list[1].args[0] == ["adb-test", "-s", "abc123", "reverse", "--remove", "tcp:8765"]
    assert all(call.kwargs["shell"] is False for call in runner.call_args_list)


def test_reverse_list_uses_selected_serial_and_parses_real_two_column_output():
    runner = Mock(return_value=completed("tcp:8000 tcp:8000\n"))
    client = AdbClient(AdbConfig(), runner=runner)

    assert client.list_reverses("phone") == [("tcp:8000", "tcp:8000")]
    assert runner.call_args.args[0] == ["adb", "-s", "phone", "reverse", "--list"]


def test_reverse_list_supports_documented_serial_and_optional_label_rows():
    runner = Mock(return_value=completed("phone tcp:8000 tcp:8000\n(reverse) tcp:9000 tcp:9000\nhost-1 tcp:7000 tcp:7000\nmalformed row\n"))
    client = AdbClient(AdbConfig(), runner=runner)

    assert client.list_reverses("phone") == [
        ("tcp:8000", "tcp:8000"),
        ("tcp:9000", "tcp:9000"),
        ("tcp:7000", "tcp:7000"),
    ]


def test_reverse_failure_is_retried_with_bound():
    runner = Mock(return_value=completed(stderr="cannot connect to daemon", returncode=1))
    client = AdbClient(AdbConfig(max_retries=2, retry_delay_seconds=0), runner=runner)

    with pytest.raises(AdbCommandError):
        client.establish_reverse("abc123")
    assert runner.call_count == 3


@pytest.mark.parametrize("serial", ["", "-bad", "bad\nserial", "bad serial", "bad$serial"])
def test_serial_allowlist_rejects_empty_leading_hyphen_and_controls(serial):
    assert not is_valid_serial(serial)


def test_malformed_device_rows_and_daemon_startup_lines_are_skipped():
    runner = Mock(return_value=completed("* daemon started successfully *\nList of devices attached\n\n-bad\tdevice\nvalid\tdevice product:phone\nmalformed\n"))
    devices = AdbClient(AdbConfig(), runner=runner).list_devices()
    assert [device.serial for device in devices] == ["valid"]


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_non_finite_environment_configuration_is_rejected(monkeypatch, value):
    monkeypatch.setenv("POCKETCOMPUTE_ADB_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError):
        AdbConfig.from_environment()


def test_invalid_adb_executable_values_are_rejected():
    with pytest.raises(ValueError):
        AdbConfig(executable="-adb")
    with pytest.raises(ValueError):
        AdbConfig(executable="adb\n--version")


def test_permanent_adb_failures_are_not_retried():
    runner = Mock(return_value=completed(stderr="device unauthorized", returncode=1))
    client = AdbClient(AdbConfig(max_retries=3, retry_delay_seconds=0), runner=runner)
    with pytest.raises(AdbCommandError):
        client.establish_reverse("phone")
    assert runner.call_count == 1


def test_timeout_is_retryable_but_unavailable_is_not():
    import subprocess

    timeout_runner = Mock(side_effect=subprocess.TimeoutExpired("adb", 1))
    with pytest.raises(AdbTimeoutError):
        AdbClient(AdbConfig(max_retries=2, retry_delay_seconds=0), runner=timeout_runner).establish_reverse("phone")
    assert timeout_runner.call_count == 3

    unavailable_runner = Mock(side_effect=FileNotFoundError())
    with pytest.raises(AdbUnavailableError):
        AdbClient(AdbConfig(max_retries=2, retry_delay_seconds=0), runner=unavailable_runner).establish_reverse("phone")
    assert unavailable_runner.call_count == 1


def test_adb_unavailable_is_explicit():
    runner = Mock(side_effect=FileNotFoundError())
    client = AdbClient(AdbConfig(), runner=runner)
    with pytest.raises(AdbUnavailableError):
        client.list_devices()


@pytest.mark.parametrize("kwargs", [{"reverse_port": 0}, {"max_retries": 6}, {"command_timeout_seconds": 0}])
def test_adb_configuration_boundaries(kwargs):
    with pytest.raises(ValueError):
        AdbConfig(**kwargs)
