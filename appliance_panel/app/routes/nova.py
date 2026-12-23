from __future__ import annotations

from fastapi import APIRouter, Request

from app.adapters import HAAdapterError
from app.deps import (
    execute_whitelisted_device_action,
    execute_whitelisted_scene,
    get_ctx,
    raise_api_error,
    require_nova,
)
from app.models import NovaActionRequest, NovaSceneRequest
from app.whitelist import NOVA_STATUS_VOCAB

router = APIRouter(prefix="/api/nova", tags=["nova"])


@router.get("/state")
def nova_state(request: Request) -> dict:
    ctx = get_ctx(request)
    require_nova(request)
    try:
        raw_states = ctx.adapter.get_all_states()
    except HAAdapterError as exc:
        raise_api_error(502, exc.code, exc.code)

    devices = [
        ctx.registry.sanitize_device_for_nova(spec, raw_states.get(dev_id, {}))
        for dev_id, spec in ctx.registry.devices.items()
    ]
    return {
        "ok": True,
        "code": "OK",
        "gate_remote_enabled": ctx.db.is_gate_remote_enabled(),
        "devices": devices,
    }


@router.post("/action")
def nova_action(payload: NovaActionRequest, request: Request) -> dict:
    ctx = get_ctx(request)
    ident = require_nova(request)
    result = execute_whitelisted_device_action(
        ctx,
        actor=ident["actor"],
        role=ident["role"],
        channel=ident["channel"],
        device_id=payload.device_id,
        action=payload.action,
        params=payload.params,
    )
    raw_status = str(result.state.get("status", "")).strip().lower()
    return {
        "ok": True,
        "code": result.code,
        "device_id": result.spec.device_id,
        "action": payload.action,
        "status": NOVA_STATUS_VOCAB.get(raw_status, "其他"),
    }


@router.post("/scene")
def nova_scene(payload: NovaSceneRequest, request: Request) -> dict:
    ctx = get_ctx(request)
    ident = require_nova(request)
    _, scene = execute_whitelisted_scene(
        ctx,
        actor=ident["actor"],
        role=ident["role"],
        channel=ident["channel"],
        scene_id=payload.scene_id,
    )
    return {
        "ok": True,
        "code": "OK",
        "scene_id": scene.scene_id,
    }
