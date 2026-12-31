from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Request

from app.deps import AppContext, get_ctx, raise_api_error, require_owner
from app.models import (
    CreateFamilyUserRequest,
    GateRemoteToggleRequest,
    UserStatusUpdateRequest,
)

router = APIRouter(prefix="/api/admin", tags=["admin"])

# 打開鐵門總開關前，最多等通知送達幾秒。前端等這個請求 30 秒（app.js 的 GATE_MASTER_TIMEOUT_MS），一定要比這裡長
GATE_NOTICE_LIMIT_SECONDS = 10.0

GATE_OPEN_REFUSALS = {
    "GATE_NOT_CONFIGURED": (409, "設備表沒有鐵門，不能打開鐵門遠端總開關"),
    "GATE_REMOTE_RATE_LIMITED": (429, "打開總開關太頻繁，請過一分鐘再試"),
    "GATE_NOTICE_NOT_DELIVERED": (502, "Telegram 通知沒有確認送達，所以總開關沒有打開。請確認通知正常後再試"),
    "GATE_REMOTE_CANCELLED": (409, "等待通知送達時有人按了關閉，所以總開關沒有打開"),
    "UNAUTHORIZED": (401, "請先登入，或此裝置已被撤銷"),
}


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


def _open_gate_remote(ctx: AppContext, owner: dict[str, Any]) -> None:
    """先確認通知送達才打開；任何一關沒過就維持「關」，並回專屬代碼。"""

    def refuse(code: str, headers: dict[str, str] | None = None) -> None:
        ctx.db.write_audit(
            actor=owner["username"],
            role=owner["role"],
            channel="web",
            device_id="gate_garage",
            action="set_gate_remote",
            params={"enabled": True},
            ok=False,
            code=code,
        )
        status, message = GATE_OPEN_REFUSALS[code]
        raise_api_error(status, code, message, headers=headers)

    close_count = ctx.db.gate_remote_close_count()  # 要在送通知之前記下
    if ctx.registry.gate is None:
        refuse("GATE_NOT_CONFIGURED")
    limited = ctx.gate_open_limiter.check_and_record("gate_remote")
    if not limited.allowed:
        refuse("GATE_REMOTE_RATE_LIMITED", {"Retry-After": str(limited.retry_after)})
    notice = ctx.notifier.confirm_gate_remote_opening(
        actor=owner["username"],
        role=owner["role"],
        device_label=owner["device_label"],
        limit_seconds=GATE_NOTICE_LIMIT_SECONDS,
    )
    if not notice.delivered:
        refuse("GATE_NOTICE_NOT_DELIVERED")
    code = ctx.db.open_gate_remote(session_id=owner["id"], close_count=close_count)
    if code != "OK":
        refuse(code)


@router.post("/gate-remote")
def set_gate_remote(payload: GateRemoteToggleRequest, request: Request) -> dict:
    ctx = get_ctx(request)
    owner = require_owner(request)
    enabled = payload.enabled
    if not enabled:
        ctx.db.set_gate_remote_enabled(False)
    elif ctx.db.is_gate_remote_enabled():
        return {"ok": True, "code": "OK", "enabled": True}
    else:
        _open_gate_remote(ctx, owner)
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
