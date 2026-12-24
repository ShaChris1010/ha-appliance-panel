from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    """Reject any unexpected extra fields on incoming API payloads."""

    model_config = ConfigDict(extra="forbid")


class LoginRequest(StrictModel):
    username: str = Field(..., min_length=1, max_length=32)
    password: str = Field(..., min_length=1, max_length=128)
    device_label: str = Field(default="手機瀏覽器", min_length=1, max_length=32)


class DeviceActionRequest(StrictModel):
    action: str = Field(..., min_length=1, max_length=32)
    params: dict[str, Any] = Field(default_factory=dict)


class NovaActionRequest(StrictModel):
    device_id: str = Field(..., min_length=1, max_length=40)
    action: str = Field(..., min_length=1, max_length=32)
    params: dict[str, Any] = Field(default_factory=dict)


class NovaSceneRequest(StrictModel):
    scene_id: str = Field(..., min_length=1, max_length=16)


class GateRemoteToggleRequest(StrictModel):
    enabled: bool


class CreateFamilyUserRequest(StrictModel):
    username: str = Field(..., min_length=2, max_length=24, pattern=r"^[a-z0-9_]+$")
    display_name: str = Field(..., min_length=1, max_length=20)
    password: str = Field(..., min_length=8, max_length=128)


class UserStatusUpdateRequest(StrictModel):
    active: bool


RoleType = Literal["owner", "family", "nova"]
ChannelType = Literal["web", "private_link", "system"]
