from __future__ import annotations

from fastapi import APIRouter, Request, Response

from app.config import is_loopback_ip
from app.deps import (
    check_login_rate,
    enforce_owner_source,
    enforce_web_source,
    get_client_ip,
    get_ctx,
    get_source,
    raise_api_error,
    require_web_session,
)
from app.models import LoginRequest
from app.security import verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.get("/demo-info")
def demo_info(request: Request) -> dict:
    ctx = get_ctx(request)
    # 帳密只給本機來源；其他來源一律當作沒有展示模式
    if not ctx.settings.demo_mode or not is_loopback_ip(get_client_ip(request)):
        return {"demo_mode": False}
    accounts = [
        {
            "username": ctx.settings.owner_username,
            "display_name": ctx.settings.owner_display_name,
            "role": "owner",
            "password": ctx.settings.owner_password,
            "note": "站主（完整控制＋管理頁＋鐵門總開關＋撤銷裝置）",
        }
    ]
    if ctx.settings.seed_demo_family:
        accounts.append(
            {
                "username": ctx.settings.demo_family_username,
                "display_name": ctx.settings.demo_family_display_name,
                "role": "family",
                "password": ctx.settings.demo_family_password,
                "note": "家人（一般家電＋場景＋鐵門，無管理頁）",
            }
        )
    return {"demo_mode": True, "accounts": accounts}


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response) -> dict:
    ctx = get_ctx(request)
    # 1. Source binding FIRST: block host-machine / private-link IPs from web login
    source = enforce_web_source(request, ctx, action="login")

    username = payload.username.strip().lower()
    lock_keys = [f"user:{username}", f"user_ip:{username}:{source.key}"]
    user = ctx.db.get_user_by_username(username)

    # 站主綁來源：在驗密碼與計失敗次數之前就擋，別台裝置猜不了密碼、也鎖不住站主
    if user and user["role"] == "owner":
        enforce_owner_source(ctx, source, actor=username, action="login")

    limited = check_login_rate(ctx, source)
    if not limited.allowed:
        ctx.db.write_audit(
            actor=username,
            role="anonymous",
            channel="web",
            device_id="-",
            action="login",
            params={},
            ok=False,
            code="LOGIN_RATE_LIMITED",
        )
        raise_api_error(
            429,
            "LOGIN_RATE_LIMITED",
            "登入嘗試過於頻繁，請稍後再試",
            headers={"Retry-After": str(limited.retry_after)},
        )

    # 2. Check lockout
    remaining_lock = ctx.db.check_login_locked(lock_keys)
    if remaining_lock > 0:
        ctx.db.write_audit(
            actor=username,
            role="anonymous",
            channel="web",
            device_id="-",
            action="login",
            params={},
            ok=False,
            code="ACCOUNT_LOCKED",
        )
        raise_api_error(
            423,
            "ACCOUNT_LOCKED",
            "連續登入失敗次數過多，帳號已暫時鎖定，請稍後再試",
            headers={"Retry-After": str(remaining_lock)},
        )

    # 3. Verify credentials
    valid = bool(user and user["active"] and verify_password(payload.password, user["password_hash"]))
    if not valid:
        locked_for = ctx.db.record_login_failure(
            lock_keys,
            max_failures=ctx.settings.login_max_failures,
            lockout_seconds=ctx.settings.login_lockout_seconds,
        )
        if locked_for > 0:
            ctx.db.write_audit(
                actor=username,
                role="anonymous",
                channel="web",
                device_id="-",
                action="login",
                params={},
                ok=False,
                code="ACCOUNT_LOCKED",
            )
            raise_api_error(
                423,
                "ACCOUNT_LOCKED",
                "連續登入失敗已達上限，帳號已鎖定",
                headers={"Retry-After": str(locked_for)},
            )
        ctx.db.write_audit(
            actor=username,
            role="anonymous",
            channel="web",
            device_id="-",
            action="login",
            params={},
            ok=False,
            code="INVALID_CREDENTIALS",
        )
        raise_api_error(401, "INVALID_CREDENTIALS", "帳號或密碼錯誤")

    # 4. Success: clear failure counters, issue revocable DB session cookie
    ctx.db.clear_login_failures(lock_keys)
    ctx.db.upgrade_password_hash(user["id"], payload.password, user["password_hash"])
    raw_token, session = ctx.db.create_session(
        user_id=user["id"],
        username=user["username"],
        role=user["role"],
        device_label=payload.device_label,
        ttl_days=ctx.settings.session_ttl_days,
        source_ip=source.key,
        device_code=source.key,
        replace_same_source=user["role"] == "owner",
    )
    response.set_cookie(
        key=ctx.settings.cookie_name,
        value=raw_token,
        httponly=True,
        secure=ctx.settings.cookie_secure,
        samesite="strict",
        max_age=ctx.settings.session_ttl_days * 86400,
        path="/",
    )

    ctx.notifier.notify_new_device_login(
        username=user["username"],
        role=user["role"],
        device_label=session["device_label"],
    )
    ctx.db.write_audit(
        actor=user["username"],
        role=user["role"],
        channel="web",
        device_id=f"session:{session['id']}",
        action="login",
        params={},
        ok=True,
        code="LOGIN_OK",
    )
    return {
        "ok": True,
        "code": "LOGIN_OK",
        "user": {
            "username": user["username"],
            "display_name": user["display_name"],
            "role": user["role"],
            "session_id": session["id"],
            "device_label": session["device_label"],
        },
    }


@router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    ctx = get_ctx(request)
    token = request.cookies.get(ctx.settings.cookie_name, "")
    session = ctx.db.get_active_session(token, device_code=get_source(request).key) if token else None
    if session and not session["same_device"]:
        raise_api_error(401, "UNAUTHORIZED", "請先登入，或此裝置已被撤銷")
    if token:
        ctx.db.revoke_session_by_token(token)
    response.delete_cookie(key=ctx.settings.cookie_name, path="/")
    if session:
        ctx.db.write_audit(
            actor=session["username"],
            role=session["role"],
            channel="web",
            device_id=f"session:{session['id']}",
            action="logout",
            params={},
            ok=True,
            code="LOGOUT_OK",
        )
    return {"ok": True, "code": "LOGOUT_OK"}


@router.get("/me")
def me(request: Request) -> dict:
    session = require_web_session(request)
    return {
        "ok": True,
        "user": {
            "username": session["username"],
            "display_name": session["display_name"],
            "role": session["role"],
            "session_id": session["id"],
            "device_label": session["device_label"],
        },
    }
