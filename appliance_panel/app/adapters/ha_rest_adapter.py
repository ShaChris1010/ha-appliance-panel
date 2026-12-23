from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any

import httpx

from app.adapters.base import HAAdapter, HAAdapterError, HANotSentError, HAResultUnknownError
from app.adapters.ha_client import HAClient
from app.whitelist import DeviceSpec, SceneSpec, WhitelistRegistry

log = logging.getLogger("home_hub")

GATE_READ_TIMEOUT = 3.0
GATE_SEND_TIMEOUT = 8.0
# 溫度、音量、電量、剩餘時間都不可能這麼大；超過就是壞掉的值，當成讀不到
MAX_SANE_NUMBER = 1_000_000


def _gate_script_state(ha_obj: dict[str, Any] | None) -> str:
    if ha_obj is None:
        return "not_found"
    # 只有明確的 off 才算可以送；看不懂的值一律當成無法使用
    state = ha_obj.get("state")
    return {"off": "idle", "on": "running"}.get(state, "unavailable") if isinstance(state, str) else "unavailable"


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and abs(number) <= MAX_SANE_NUMBER else None


def _minutes(obj: dict[str, Any] | None) -> int | None:
    """剩餘時間只認帶單位的數字（min／h）；其他格式一律當不知道。"""
    attrs = (obj or {}).get("attributes")
    if not isinstance(attrs, dict):
        return None
    factor = {"min": 1, "h": 60}.get(attrs.get("unit_of_measurement"))
    value = _number(obj.get("state"))
    if factor is None or value is None or not 0 <= value * factor <= 1440:
        return None
    return int(round(value * factor))


class HomeAssistantRestAdapter(HAAdapter):
    """Production adapter connecting to Home Assistant REST API via entity mapping."""

    adapter_name = "HomeAssistantRestAdapter"

    def __init__(
        self,
        registry: WhitelistRegistry,
        base_url: str,
        token: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.registry = registry
        self._client = HAClient(base_url, token, transport)

    @property
    def ha_ok(self) -> bool:
        return self._client.last_ok

    def ping(self) -> None:
        self._client.request("GET", "/api/")

    def _call_service(self, domain: str, service: str, payload: dict[str, Any]) -> None:
        resp = self._client.request("POST", f"/api/services/{domain}/{service}", json=payload)
        if resp.status_code >= 500:
            raise HAResultUnknownError("HA_RESULT_UNKNOWN", "Home Assistant 回應異常，結果不明")
        if resp.status_code >= 400:
            raise HAAdapterError("HA_SERVICE_ERROR", "家電服務呼叫失敗")

    def _fetch_entity_state(self, entity_id: str) -> dict[str, Any] | None:
        return self._client.get_state(entity_id)

    # ------------------------------------------------------------------
    # 鐵門（只由 app.gate.GateService 呼叫）
    # ------------------------------------------------------------------
    def gate_script_state(self, spec: DeviceSpec) -> str:
        return _gate_script_state(
            self._client.get_state(spec.ha_entity_id, timeout=GATE_READ_TIMEOUT, gate=True)
        )

    def gate_send(self, spec: DeviceSpec) -> None:
        # 用 script.turn_on 指定實體：立刻返回。直接呼叫腳本名稱會卡住等 60 秒。
        resp = self._client.request(
            "POST",
            "/api/services/script/turn_on",
            json={"entity_id": spec.ha_entity_id},
            timeout=GATE_SEND_TIMEOUT,
            gate=True,
        )
        if 400 <= resp.status_code < 500:
            raise HANotSentError("HA_REJECTED", "Home Assistant 拒絕了這個指令，沒有送出")
        if resp.status_code != 200:
            raise HAResultUnknownError("HA_RESULT_UNKNOWN", "Home Assistant 回應異常，結果不明")

    def gate_last_triggered(self, spec: DeviceSpec) -> float:
        unreadable = HAAdapterError("GATE_EVIDENCE_UNAVAILABLE", "讀不到鐵門動作紀錄")
        ha_obj = self._client.get_state(spec.evidence_entity_id)
        attrs = (ha_obj or {}).get("attributes")
        # 自動化被停用（off）或無法使用時，last_triggered 不會更新，不能當證據
        if ha_obj is None or ha_obj.get("state") != "on" or not isinstance(attrs, dict):
            raise unreadable
        if "last_triggered" not in attrs:
            raise unreadable
        raw = attrs["last_triggered"]
        if raw is None:
            return 0.0
        try:
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                raise unreadable
            return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            raise unreadable from None

    def _normalize_entity(
        self,
        spec: DeviceSpec,
        ha_obj: dict[str, Any] | None,
        remaining: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """讀不到就說讀不到：not_found／unavailable／unknown，數值一律回 None，不補預設。"""
        if ha_obj is None:
            raw_state, attrs = "not_found", {}
        else:
            raw_state = str(ha_obj.get("state", "unknown")).strip().lower()
            attrs = ha_obj.get("attributes")
            attrs = attrs if isinstance(attrs, dict) else {}
        missing = raw_state if raw_state in {"not_found", "unavailable"} else "unknown"

        if spec.kind == "climate":
            status, mode = missing, None
            if raw_state == "off":
                status = "off"
            elif raw_state in {"cool", "dry", "fan_only", "auto"}:
                status, mode = "on", raw_state
            elif raw_state in {"heat", "heat_cool"}:
                status, mode = "on", "other"
            temp = _number(attrs.get("temperature"))
            if temp is not None:
                temp = int(temp) if temp == int(temp) else round(temp, 1)
            return {"status": status, "mode": mode, "temperature": temp}

        if spec.kind == "cover":
            return {"status": raw_state if raw_state in {"open", "closed", "opening", "closing"} else missing}

        if spec.kind == "media_player":
            status = missing
            if raw_state in {"off", "standby"}:
                status = "off"
            elif raw_state in {"on", "idle", "playing", "paused", "buffering"}:
                status = "on"
            vol = _number(attrs.get("volume_level"))
            vol_pct = None if vol is None else max(0, min(100, int(round(vol * 100))))
            muted = attrs.get("is_volume_muted")
            # Never forward media_title or app_name!
            return {"status": status, "volume": vol_pct, "muted": muted if isinstance(muted, bool) else None}

        if spec.kind == "vacuum":
            status = (
                raw_state
                if raw_state in {"docked", "cleaning", "paused", "returning", "idle", "error"}
                else missing
            )
            bat = _number(attrs.get("battery_level"))
            # Never forward arbitrary vacuum error text!
            return {"status": status, "battery": None if bat is None else max(0, min(100, int(round(bat))))}

        if spec.kind == "sensor_washer":
            status = missing
            if raw_state in {"running", "washing", "rinsing", "spinning", "drying", "on"}:
                status = "running"
            elif raw_state in {"power_off", "off", "end", "idle", "standby"}:
                status = "idle"
            elif raw_state in {"pause", "paused"}:
                status = "paused"
            elif raw_state not in {"not_found", "unavailable", "unknown", ""}:
                status = "other"
            return {"status": status, "remaining_min": _minutes(remaining)}

        if spec.kind == "binary_sensor":
            if raw_state in {"on", "open"}:
                return {"status": "open"}
            return {"status": "closed" if raw_state in {"off", "closed"} else missing}

        if spec.kind == "lock_readonly":
            return {"status": raw_state if raw_state in {"locked", "unlocked"} else missing}

        return {"status": "unknown"}

    def _safe_state(
        self,
        spec: DeviceSpec,
        ha_obj: dict[str, Any] | None,
        remaining: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """單一設備的怪值只影響自己：那台顯示未知，不拖垮整頁。"""
        try:
            return self._normalize_entity(spec, ha_obj, remaining)
        except Exception as exc:
            log.warning("設備狀態看不懂：%s（%s）", spec.device_id, type(exc).__name__)
            return self._normalize_entity(spec, {"state": "unknown", "attributes": {}})

    def get_all_states(self) -> dict[str, dict[str, Any]]:
        by_entity = {
            x["entity_id"]: x
            for x in self._client.get_states()
            if isinstance(x, dict) and isinstance(x.get("entity_id"), str)
        }
        result: dict[str, dict[str, Any]] = {}
        for dev_id, spec in self.registry.devices.items():
            if spec.kind == "gate":
                result[dev_id] = {"script_state": _gate_script_state(by_entity.get(spec.ha_entity_id))}
                continue
            result[dev_id] = self._safe_state(
                spec,
                by_entity.get(spec.ha_entity_id),
                by_entity.get(spec.extra_entities.get("remaining", "")),
            )
        return result

    def missing_devices(self) -> tuple[list[str], list[str]]:
        """「找到幾台」唯一的算法。任何一個實體不存在＝不存在；主要或證據實體 unavailable＝暫時無法使用。

        其他唯讀實體（例如洗衣機剩餘時間）沒在運轉時本來就可能 unavailable，不算。
        """
        states = {
            x["entity_id"]: x.get("state")
            for x in self._client.get_states()
            if isinstance(x, dict) and isinstance(x.get("entity_id"), str)
        }
        not_found: list[str] = []
        unavailable: list[str] = []
        for dev_id, spec in self.registry.devices.items():
            main = [e for e in (spec.ha_entity_id, spec.evidence_entity_id) if e]
            if any(e not in states for e in (*main, *spec.extra_entities.values())):
                not_found.append(dev_id)
            elif any(states[e] == "unavailable" for e in main):
                unavailable.append(dev_id)
        return not_found, unavailable

    def execute_action(
        self,
        spec: DeviceSpec,
        action: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        eid = spec.ha_entity_id

        if spec.kind == "climate":
            if action == "power":
                svc = "turn_on" if params["state"] == "on" else "turn_off"
                self._call_service("climate", svc, {"entity_id": eid})
            elif action == "set_temperature":
                self._call_service(
                    "climate",
                    "set_temperature",
                    {"entity_id": eid, "temperature": params["temperature"]},
                )
            elif action == "set_mode":
                self._call_service(
                    "climate",
                    "set_hvac_mode",
                    {"entity_id": eid, "hvac_mode": params["mode"]},
                )

        elif spec.kind == "cover":
            svc_map = {"open": "open_cover", "close": "close_cover", "stop": "stop_cover"}
            self._call_service("cover", svc_map[action], {"entity_id": eid})

        elif spec.kind == "media_player":
            if action == "power":
                target = params.get("state", "toggle")
                svc = {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}[target]
                self._call_service("media_player", svc, {"entity_id": eid})
            elif action == "vol_up":
                self._call_service("media_player", "volume_up", {"entity_id": eid})
            elif action == "vol_down":
                self._call_service("media_player", "volume_down", {"entity_id": eid})
            elif action == "mute":
                muted = self._safe_state(spec, self._fetch_entity_state(eid)).get("muted")
                if muted is None:
                    raise HANotSentError("STATE_UNKNOWN", "讀不到目前的靜音狀態，沒有送出")
                self._call_service(
                    "media_player",
                    "volume_mute",
                    {"entity_id": eid, "is_volume_muted": not muted},
                )

        elif spec.kind == "vacuum":
            svc_map = {"start": "start", "pause": "pause", "dock": "return_to_base"}
            self._call_service("vacuum", svc_map[action], {"entity_id": eid})

        else:  # 含鐵門：鐵門只能走 GateService
            raise HANotSentError("ACTION_NOT_ALLOWED", "此設備不能用一般動作控制")

        try:
            return self._safe_state(spec, self._fetch_entity_state(eid))
        except HAAdapterError:
            return {"status": "unknown"}  # 指令已被 HA 接受，只是讀不回狀態，不能回報成失敗

    def execute_scene(self, scene: SceneSpec) -> dict[str, dict[str, Any]]:
        self._call_service("scene", "turn_on", {"entity_id": scene.ha_entity_id})
        return self.get_all_states()
