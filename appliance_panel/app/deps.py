from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException, Request

from app.adapters import HAAdapter, HAAdapterError, HomeAssistantRestAdapter
from app.config import (
    KNOWN_WEAK_SECRETS,
    SERVE_MODE,
    Settings,
    StartupRefused,
    check_startup_settings,
    normalize_ip,
)
from app.database import GATE_NOT_SENT, Database
from app.gate import GATE_CONFIRM_SECONDS, GateService
from app.notifier import TelegramNotifier
from app.security import RateLimitResult, SlidingWindowRateLimiter, verify_api_key
from app.source import Source
from app.whitelist import DeviceSpec, WhitelistError, WhitelistRegistry

GATE_OPENS_PER_MINUTE = 3


@dataclass
class AppContext:
    settings: Settings
    db: Database
    registry: WhitelistRegistry
    adapter: HAAdapter
    notifier: TelegramNotifier
    gate: GateService
    rate_limiter: SlidingWindowRateLimiter
    login_limiter: SlidingWindowRateLimiter  # 一般來源：每來源＋全域兩層
    owner_login_limiter: SlidingWindowRateLimiter  # 站主已登記來源：每來源獨立額度
    gate_open_limiter: SlidingWindowRateLimiter  # 打開鐵門遠端總開關；每次都會送一則通知


def load_registry(settings: Settings) -> WhitelistRegistry:
    try:
        return WhitelistRegistry(settings.devices_config_path, table=settings.site_table)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise StartupRefused(f"設備表讀不到或格式錯誤（{type(exc).__name__}）") from None


def open_database(settings: Settings) -> Database:
    """開資料庫並讓站主帳號與設定一致。先查展示密碼，再更新站主密碼：展示資料庫一律拒絕。"""
    db = Database(settings.db_path)
    try:
        if not settings.demo_mode and db.has_active_user_with_password(KNOWN_WEAK_SECRETS):
            raise StartupRefused("DB_PATH：資料庫裡有帳號仍在用展示或範本密碼，請換全新的資料庫")
        if settings.seed_demo_family and settings.demo_family_username:
            db.seed_demo_family_user(
                settings.demo_family_username,
                settings.demo_family_display_name,
                settings.demo_family_password,
            )
        synced = db.sync_owner(
            username=settings.owner_username,
            display_name=settings.owner_display_name,
            password=settings.owner_password,
        )
        if synced == "conflict":
            raise StartupRefused("OWNER_USERNAME：資料庫裡同名帳號不是站主")
        if synced == "updated":
            db.write_audit(
                actor="system",
                role="system",
                channel="system",
                device_id="-",
                action="owner_password_sync",
                params={},
                ok=True,
                code="OWNER_PASSWORD_UPDATED",
            )
        db.fail_interrupted_notifications()
    except BaseException:
        db.close()
        raise
    return db


def close_gate_remote_without_gate(db: Database, registry: WhitelistRegistry) -> None:
    """設備表沒有鐵門：總開關存回「關」，之後加回鐵門時不會一啟動就是開的。"""
    if registry.gate is not None or not db.is_gate_remote_enabled():
        return
    db.set_gate_remote_enabled(False)
    db.write_audit(
        actor="system",
        role="system",
        channel="system",
        device_id="gate_garage",
        action="set_gate_remote",
        params={"enabled": False},
        ok=True,
        code="GATE_NOT_CONFIGURED",
    )


def assemble_context(
    settings: Settings,
    *,
    db: Database,
    registry: WhitelistRegistry,
    adapter: HAAdapter,
    notifier: TelegramNotifier,
    clock: Callable[[], float] = time.time,
) -> AppContext:
    close_gate_remote_without_gate(db, registry)
    return AppContext(
        settings=settings,
        db=db,
        registry=registry,
        adapter=adapter,
        notifier=notifier,
        gate=GateService(db=db, adapter=adapter, notifier=notifier, spec=registry.gate, clock=clock),
        rate_limiter=SlidingWindowRateLimiter(
            window_seconds=settings.rate_limit_window_seconds,
            per_actor=settings.rate_limit_per_actor,
            global_limit=settings.rate_limit_global,
        ),
        login_limiter=SlidingWindowRateLimiter(
            window_seconds=settings.rate_limit_window_seconds,
            per_actor=settings.login_rate_limit_per_source,
            global_limit=settings.login_rate_limit_global,
        ),
        owner_login_limiter=SlidingWindowRateLimiter(
            window_seconds=settings.rate_limit_window_seconds,
            per_actor=settings.login_rate_limit_owner,
            # 上限剛好是每個登記來源各自用滿：手機用滿不會擋到 iPad
            global_limit=settings.login_rate_limit_owner * max(1, settings.owner_source_count),
        ),
        gate_open_limiter=SlidingWindowRateLimiter(
            window_seconds=60, per_actor=GATE_OPENS_PER_MINUTE, global_limit=GATE_OPENS_PER_MINUTE
        ),
    )


def build_context(settings: Settings) -> AppContext:
    """啟動入口用的唯一建構方式。只吃設定，不能注入替身；不安全就丟 StartupRefused。"""
    check_startup_settings(settings)
    registry = load_registry(settings)
    adapter: HAAdapter
    if settings.demo_mode:
        from app.adapters.mock_adapter import MockHAAdapter  # 只有展示用得到，不打包進 App

        adapter = MockHAAdapter(registry=registry)
    else:
        problems = registry.config_problems()
        if problems:
            raise StartupRefused("設備表有錯：" + "；".join(problems))
        adapter = HomeAssistantRestAdapter(
            registry=registry, base_url=settings.ha_base_url, token=settings.ha_token
        )
    db = open_database(settings)
    notifier = TelegramNotifier(
        db=db,
        mode=settings.telegram_mode,
        bot_token=settings.telegram_bot_token,
        chat_id=settings.telegram_chat_id,
        max_retries=settings.telegram_max_retries,
    )
    return assemble_context(settings, db=db, registry=registry, adapter=adapter, notifier=notifier)


def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def get_source(request: Request) -> Source:
    """全程式唯一取得來源的地方。

    正式模式：最外層中介層已用 app.source 判斷過，結果放在 scope；沒有就是沒有來源。
    direct 模式：只看直接連線的對端位址，不看任何轉送標頭。
    """
    if get_ctx(request).settings.source_mode == SERVE_MODE:
        return request.scope.get("hub_source") or Source(ip="", key="")
    ip = normalize_ip(request.client.host) if request.client else ""
    return Source(ip=ip, key=ip)


def get_client_ip(request: Request) -> str:
    return get_source(request).ip


def raise_api_error(
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    raise HTTPException(
        status_code=status_code,
        detail={"ok": False, "code": code, "message": message, "extra": extra or {}},
        headers=headers,
    )


def is_owner_source(ctx: AppContext, source: Source) -> bool:
    if ctx.settings.source_mode == SERVE_MODE:
        return any(d.code == source.key for d in ctx.settings.owner_devices)
    return ctx.settings.is_owner_ip_allowed(source.ip)


def enforce_web_source(request: Request, ctx: AppContext, action: str = "web_access") -> Source:
    source = get_source(request)
    if ctx.settings.source_mode == SERVE_MODE:
        allowed = is_owner_source(ctx, source)
    else:
        allowed = ctx.settings.is_web_ip_allowed(source.ip)
    if not allowed:
        ctx.db.write_audit(
            actor="blocked_source",
            role="anonymous",
            channel="web",
            device_id="-",
            action=action,
            params={},
            ok=False,
            code="WEB_SOURCE_FORBIDDEN",
        )
        raise_api_error(
            403,
            "WEB_SOURCE_FORBIDDEN",
            "此來源位址不允許使用網頁帳號登入或操作（請改由手機經 Tailscale 連線）",
        )
    return source


def enforce_owner_source(ctx: AppContext, source: Source, *, actor: str, action: str) -> None:
    """站主只能從設定好的裝置（手機、iPad）登入與操作。"""
    if is_owner_source(ctx, source):
        return
    ctx.db.write_audit(
        actor=actor,
        role="owner",
        channel="web",
        device_id="-",
        action=action,
        params={},
        ok=False,
        code="OWNER_SOURCE_FORBIDDEN",
    )
    raise_api_error(403, "OWNER_SOURCE_FORBIDDEN", "站主帳號只能從已登記的手機或平板使用")


def check_login_rate(ctx: AppContext, source: Source) -> RateLimitResult:
    """別台裝置用滿一般額度時，站主已登記的來源仍能登入；站主自己的額度一樣有上限，擋暴力猜測。"""
    limiter = ctx.owner_login_limiter if is_owner_source(ctx, source) else ctx.login_limiter
    return limiter.check_and_record(source.key)


def require_web_session(request: Request, ctx: AppContext | None = None) -> dict[str, Any]:
    app_ctx = ctx or get_ctx(request)
    source = enforce_web_source(request, app_ctx, action="web_session")
    token = request.cookies.get(app_ctx.settings.cookie_name, "")
    session = app_ctx.db.get_active_session(token, device_code=source.key)
    if session is None:
        raise_api_error(401, "UNAUTHORIZED", "請先登入，或此裝置已被撤銷")
    if session["role"] == "owner":
        enforce_owner_source(app_ctx, source, actor=session["username"], action="web_session")
    if not session["same_device"]:
        raise_api_error(401, "UNAUTHORIZED", "請先登入，或此裝置已被撤銷")
    return session


def require_owner(request: Request) -> dict[str, Any]:
    ctx = get_ctx(request)
    session = require_web_session(request, ctx)
    if session["role"] != "owner":
        ctx.db.write_audit(
            actor=session["username"],
            role=session["role"],
            channel="web",
            device_id="admin",
            action="admin_access",
            params={},
            ok=False,
            code="FORBIDDEN_OWNER_ONLY",
        )
        raise_api_error(403, "FORBIDDEN_OWNER_ONLY", "僅限站主帳號存取管理功能")
    return session


def require_nova(request: Request) -> dict[str, str]:
    ctx = get_ctx(request)
    client_ip = get_client_ip(request)
    if not ctx.settings.is_nova_ip_allowed(client_ip):
        ctx.db.write_audit(
            actor="nova",
            role="nova",
            channel="private_link",
            device_id="-",
            action="nova_access",
            params={},
            ok=False,
            code="NOVA_SOURCE_FORBIDDEN",
        )
        raise_api_error(403, "NOVA_SOURCE_FORBIDDEN", "Nova 僅能從私有內線來源存取")

    api_key = request.headers.get("X-Nova-Key")
    if not verify_api_key(api_key, ctx.settings.nova_api_key):
        ctx.db.write_audit(
            actor="nova",
            role="nova",
            channel="private_link",
            device_id="-",
            action="nova_auth",
            params={},
            ok=False,
            code="INVALID_NOVA_KEY",
        )
        raise_api_error(401, "INVALID_NOVA_KEY", "Nova 金鑰驗證失敗")

    return {"actor": "nova", "role": "nova", "channel": "private_link"}


def enforce_rate_limit(
    ctx: AppContext,
    *,
    actor: str,
    role: str,
    channel: str,
    device_id: str,
    action: str,
) -> None:
    rl = ctx.rate_limiter.check_and_record(actor)
    if not rl.allowed:
        ctx.db.write_audit(
            actor=actor,
            role=role,
            channel=channel,
            device_id=device_id,
            action=action,
            params={},
            ok=False,
            code=rl.code,
        )
        raise_api_error(
            429,
            rl.code,
            "操作過於頻繁，請稍後再試",
            headers={"Retry-After": str(rl.retry_after)},
        )


@dataclass(frozen=True)
class ActionResult:
    spec: DeviceSpec
    state: dict[str, Any]
    code: str = "OK"
    extra: dict[str, Any] = field(default_factory=dict)


def _execute_gate_toggle(
    ctx: AppContext,
    spec: DeviceSpec,
    *,
    actor: str,
    role: str,
    channel: str,
    action: str,
    session_id: int | None,
) -> ActionResult:
    outcome = ctx.gate.toggle(spec, actor=actor, role=role, channel=channel, session_id=session_id)
    sent = outcome.result != GATE_NOT_SENT
    if outcome.command_id is None:
        # 送前就擋下：只留稽核。真的嘗試過的，稽核與通知由 GateService 負責（含事後補上）
        ctx.db.write_audit(
            actor=actor,
            role=role,
            channel=channel,
            device_id=spec.device_id,
            action=action,
            params={},
            ok=False,
            code=outcome.code,
        )

    extra = {
        "result": outcome.result,
        "command_id": outcome.command_id,
        "cooldown_remaining_sec": outcome.cooldown_remaining_sec,
    }
    if not sent:
        status = {"UNAUTHORIZED": 401, "GATE_REMOTE_DISABLED": 403, "GATE_COOLDOWN": 409}.get(outcome.code, 502)
        raise_api_error(status, outcome.code, outcome.message, extra=extra)
    extra["confirm_remaining_sec"] = GATE_CONFIRM_SECONDS
    extra["message"] = outcome.message
    return ActionResult(spec=spec, state=ctx.gate.public_state("running"), code=outcome.code, extra=extra)


def execute_whitelisted_device_action(
    ctx: AppContext,
    *,
    actor: str,
    role: str,
    channel: str,
    device_id: str,
    action: str,
    params: dict[str, Any],
    session_id: int | None = None,
) -> ActionResult:
    enforce_rate_limit(
        ctx,
        actor=actor,
        role=role,
        channel=channel,
        device_id=device_id,
        action=action,
    )

    try:
        spec, valid_action, valid_params = ctx.registry.validate_device_action(device_id, action, params)
    except WhitelistError as exc:
        ctx.db.write_audit(
            actor=actor,
            role=role,
            channel=channel,
            device_id=device_id,
            action=action,
            params={},
            ok=False,
            code=exc.code,
        )
        raise_api_error(exc.status_code, exc.code, exc.message)

    if spec.kind == "gate":
        return _execute_gate_toggle(
            ctx,
            spec,
            actor=actor,
            role=role,
            channel=channel,
            action=valid_action,
            session_id=session_id,
        )

    try:
        updated_state = ctx.adapter.execute_action(spec, valid_action, valid_params)
    except HAAdapterError as exc:
        ctx.db.write_audit(
            actor=actor,
            role=role,
            channel=channel,
            device_id=spec.device_id,
            action=valid_action,
            params=valid_params,
            ok=False,
            code=exc.code,
        )
        raise_api_error(502, exc.code, exc.message)

    ctx.db.write_audit(
        actor=actor,
        role=role,
        channel=channel,
        device_id=spec.device_id,
        action=valid_action,
        params=valid_params,
        ok=True,
        code="OK",
    )
    return ActionResult(spec=spec, state=updated_state)


def execute_whitelisted_scene(
    ctx: AppContext,
    *,
    actor: str,
    role: str,
    channel: str,
    scene_id: str,
) -> tuple[dict[str, dict[str, Any]], Any]:
    enforce_rate_limit(
        ctx,
        actor=actor,
        role=role,
        channel=channel,
        device_id=f"scene:{scene_id}",
        action="run_scene",
    )
    try:
        scene = ctx.registry.get_scene(scene_id)
    except WhitelistError as exc:
        ctx.db.write_audit(
            actor=actor,
            role=role,
            channel=channel,
            device_id=f"scene:{scene_id}",
            action="run_scene",
            params={},
            ok=False,
            code=exc.code,
        )
        raise_api_error(exc.status_code, exc.code, exc.message)

    try:
        all_states = ctx.adapter.execute_scene(scene)
    except HAAdapterError as exc:
        ctx.db.write_audit(
            actor=actor,
            role=role,
            channel=channel,
            device_id=f"scene:{scene.scene_id}",
            action="run_scene",
            params={},
            ok=False,
            code=exc.code,
        )
        raise_api_error(502, exc.code, exc.message)

    ctx.db.write_audit(
        actor=actor,
        role=role,
        channel=channel,
        device_id=f"scene:{scene.scene_id}",
        action="run_scene",
        params={},
        ok=True,
        code="OK",
    )
    return all_states, scene
