"""Small development-transport connectivity contract."""

from typing import Literal

from pydantic import Field

from .models import NonEmptyString, ProtocolModel, SemVer


class ConnectivityAnnouncement(ProtocolModel):
    app_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    app_version: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$")
    device_id: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.:-]+$")
    platform: Literal["android"] = "android"
    transport: Literal["usb-adb"] = "usb-adb"
    protocol_version: SemVer = "1.0.0"


class ConnectivityResponse(ProtocolModel):
    status: Literal["connected"] = "connected"
    coordinator_id: NonEmptyString
    protocol_version: SemVer
