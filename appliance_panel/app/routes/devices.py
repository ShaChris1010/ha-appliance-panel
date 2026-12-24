from __future__ import annotations

from fastapi import APIRouter, Request

from app.adapters import HAAdapterError
from app.adapters.base import ha_read_code
from app.deps import (
    execute_whitelisted_device_action,
    execute_whitelisted_scene,
    get_ctx,
    require_web_session,
)
from app.models import DeviceActionRequest

router = APIRouter(prefix="/api", tags=["devices"])


@router.get("/state")
def get_home_state(request: Request) -> dict:
    ctx = get_ctx(request)
    session = require_web_session(request, ctx)
    # HA 讀不到時仍回 200：冷卻倒數、總開關、通知失敗都要看得到。原因放在最外層 code。
    ha_code = "OK"
    try:
        raw_states = ctx.adapter.get_all_states()
    except HAAdapterError as exc:
        ha_code = ha_read_code(exc)
        raw_states = {
            dev_id: {"status": "unavailable"}
            for dev_id, spec in ctx.registry.devices.items()
            if spec.kind != "gate"
        }
    gate = ctx.registry.gate
    if gate is not None:
        raw_states[gate.device_id] = ctx.gate.public_state(
            raw_states.get(gate.device_id, {}).get("script_state")
        )

    devices_out = []
    for dev_id, spec in ctx.registry.devices.items():
        devices_out.append(
            {
                "device_id": spec.device_id,
                "name": spec.name,
                "room": spec.room,
                "room_label": spec.room_label,
                "kind": spec.kind,
                "read_only": spec.read_only,
                "one_way_ir": spec.one_way_ir,
                "hint": spec.hint,
                "allowed_actions": list(spec.allowed_actions),
                "allowed_modes": list(spec.allowed_modes),
                "min_temp": spec.min_temp,
                "max_temp": spec.max_temp,
                "state": raw_states.get(dev_id, {"status": "unknown"}),
            }
        )

    scenes_out = [
        {
            "scene_id": sc.scene_id,
            "name": sc.name,
            "description": sc.description,
        }
        for sc in ctx.registry.scenes.values()
    ]

    return {
        "ok": True,
        "code": ha_code,
        "ha_ok": ha_code == "OK",
        "notify": ctx.notifier.status(),
        "gate_remote_enabled": ctx.db.is_gate_remote_enabled(),
        "adapter_mode": ctx.settings.ha_adapter,
        "user": {
            "username": session["username"],
            "display_name": session["display_name"],
            "role": session["role"],
            "device_label": session["device_label"],
        },
        "room_titles": ctx.registry.room_titles,
        "devices": devices_out,
        "scenes": scenes_out,
    }


@router.post("/devices/{device_id}/action")
def device_action(device_id: str, payload: DeviceActionRequest, request: Request) -> dict:
    ctx = get_ctx(request)
    session = require_web_session(request, ctx)
    result = execute_whitelisted_device_action(
        ctx,
        actor=session["username"],
        role=session["role"],
        channel="web",
        device_id=device_id,
        action=payload.action,
        params=payload.params,
        session_id=session["id"],
    )
    return {
        "ok": True,
        "code": result.code,
        "device_id": result.spec.device_id,
        "action": payload.action,
        "state": result.state,
        **result.extra,
    }


@router.post("/scenes/{scene_id}")
def run_scene(scene_id: str, request: Request) -> dict:
    ctx = get_ctx(request)
    session = require_web_session(request, ctx)
    all_states, scene = execute_whitelisted_scene(
        ctx,
        actor=session["username"],
        role=session["role"],
        channel="web",
        scene_id=scene_id,
    )
    return {
        "ok": True,
        "code": "OK",
        "scene_id": scene.scene_id,
        "name": scene.name,
        "states": all_states,
    }
