from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Request

from app.deps import get_ctx, raise_api_error, require_owner
from app.models import (
    CreateFamilyUserRequest,
    GateRemoteToggleRequest,
    UserStatusUpdateRequest,
)

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/audit")
def list_audit(request: Request, limit: int = 100) -> dict:
    ctx = get_ctx(request)
    require_owner(request)
    return {
        "ok": True,
        "code": "OK",
        "logs": ctx.db.list_audit_logs(limit=limit),
    }


@router.get("/sessions")
def list_sessions(request: Request) -> dict:
    ctx = get_ctx(request)
    require_owner(request)
    return {
        "ok": True,
        "code": "OK",
        "sessions": ctx.db.list_sessions(),
    }


@router.post("/sessions/{session_id}/revoke")
def revoke_session(session_id: int, request: Request) -> dict:
    ctx = get_ctx(request)
    owner = require_owner(request)
    revoked = ctx.db.revoke_session_by_id(session_id)
    if revoked is None:
        raise_api_error(404, "SESSION_NOT_FOUND", "找不到指定的裝置連線")
    ctx.db.write_audit(
        actor=owner["username"],
        role=owner["role"],
        channel="web",
        device_id=f"session:{session_id}",
        action="revoke_session",
        params={"target_user": revoked["username"]},
        ok=True,
        code="OK",
    )
    return {
        "ok": True,
        "code": "OK",
        "revoked": revoked,
    }


@router.get("/users")
def list_users(request: Request) -> dict:
    ctx = get_ctx(request)
    require_owner(request)
    return {
        "ok": True,
        "code": "OK",
        "users": ctx.db.list_users(),
    }


@router.post("/users")
def create_family_user(payload: CreateFamilyUserRequest, request: Request) -> dict:
    ctx = get_ctx(request)
    owner = require_owner(request)
    try:
        user = ctx.db.create_family_user(
            username=payload.username.strip().lower(),
            display_name=payload.display_name.strip(),
            password=payload.password,
        )
    except sqlite3.IntegrityError:
        raise_api_error(409, "USERNAME_EXISTS", "此帳號名稱已存在")

    ctx.db.write_audit(
        actor=owner["username"],
        role=owner["role"],
        channel="web",
        device_id=f"user:{user['username']}",
        action="create_family_user",
        params={},
        ok=True,
        code="OK",
    )
    return {
        "ok": True,
        "code": "OK",
        "user": user,
    }


@router.post("/users/{user_id}/status")
def update_user_status(user_id: int, payload: UserStatusUpdateRequest, request: Request) -> dict:
    ctx = get_ctx(request)
    owner = require_owner(request)
    changed = ctx.db.set_user_active(user_id, payload.active)
    if not changed:
        raise_api_error(400, "USER_UPDATE_FAILED", "無法變更此帳號狀態（站主帳號不可停用）")
    ctx.db.write_audit(
        actor=owner["username"],
        role=owner["role"],
        channel="web",
        device_id=f"user_id:{user_id}",
        action="set_user_active",
        params={"active": payload.active},
        ok=True,
        code="OK",
    )
    return {"ok": True, "code": "OK", "user_id": user_id, "active": payload.active}


@router.get("/gate-remote")
def get_gate_remote(request: Request) -> dict:
    ctx = get_ctx(request)
    require_owner(request)
    return {
        "ok": True,
        "code": "OK",
        "enabled": ctx.db.is_gate_remote_enabled(),
    }


@router.post("/gate-remote")
def set_gate_remote(payload: GateRemoteToggleRequest, request: Request) -> dict:
    ctx = get_ctx(request)
    owner = require_owner(request)
    enabled = ctx.db.set_gate_remote_enabled(payload.enabled)
    ctx.db.write_audit(
        actor=owner["username"],
        role=owner["role"],
        channel="web",
        device_id="gate_garage",
        action="set_gate_remote",
        params={"enabled": enabled},
        ok=True,
        code="OK",
    )
    return {
        "ok": True,
        "code": "OK",
        "enabled": enabled,
    }


@router.get("/notifications")
def list_notifications(request: Request, limit: int = 50) -> dict:
    ctx = get_ctx(request)
    require_owner(request)
    return {
        "ok": True,
        "code": "OK",
        "notifications": ctx.db.list_notification_logs(limit=limit),
    }


@router.get("/system")
def system_info(request: Request) -> dict:
    ctx = get_ctx(request)
    require_owner(request)
    return {
        "ok": True,
        "code": "OK",
        "system": {
            "adapter_name": ctx.adapter.adapter_name,
            "ha_adapter_mode": ctx.settings.ha_adapter,
            "demo_mode": ctx.settings.demo_mode,
            "telegram_mode": ctx.settings.telegram_mode,
            "nova_enabled": ctx.settings.nova_enabled,
            "gate_remote_enabled": ctx.db.is_gate_remote_enabled(),
            "nova_allowed_cidrs": [str(n) for n in ctx.settings.nova_allowed_cidrs],
            "web_blocked_cidrs": [str(n) for n in ctx.settings.effective_web_blocked_cidrs],
            "rate_limit": {
                "window_seconds": ctx.settings.rate_limit_window_seconds,
                "per_actor": ctx.settings.rate_limit_per_actor,
                "global_limit": ctx.settings.rate_limit_global,
            },
        },
    }
