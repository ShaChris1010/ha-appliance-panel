from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Closed lookup tables for Nova output
NOVA_STATUS_VOCAB: dict[str, str] = {
    "on": "開",
    "off": "關",
    "open": "開著",
    "closed": "關著",
    "opening": "開啟中",
    "closing": "關閉中",
    "stopped": "停住",
    "docked": "待命中",
    "idle": "待命中",
    "cleaning": "清掃中",
    "paused": "暫停中",
    "returning": "回充中",
    "error": "異常",
    "running": "洗衣中",
    "standby": "待機",
    "locked": "已上鎖",
    "unlocked": "未上鎖",
}

NOVA_MODE_VOCAB: dict[str, str] = {
    "cool": "冷氣",
    "dry": "除濕",
    "fan_only": "送風",
    "auto": "自動",
}

ALLOWED_CLIMATE_MODES = frozenset({"cool", "dry", "fan_only", "auto"})
ALLOWED_SCENES = frozenset({"out", "home", "sleep"})
ROOM_IDS = ("1f", "2f", "status", "gate")
# 標題由設定提供的房間；設定表沒寫時用這裡的通用字
TITLED_ROOMS: dict[str, str] = {"1f": "一樓", "2f": "二樓"}

GATE_ACTION = "toggle"

PLACEHOLDER = "待填"
ENTITY_ID_RE = re.compile(r"[a-z_]+\.[a-z0-9_]+")
KIND_DOMAINS: dict[str, str] = {
    "climate": "climate",
    "cover": "cover",
    "media_player": "media_player",
    "vacuum": "vacuum",
    "gate": "script",
    "sensor_washer": "sensor",
    "binary_sensor": "binary_sensor",
    "lock_readonly": "lock",
}
EXTRA_ENTITY_DOMAINS = frozenset({"sensor", "binary_sensor"})


class WhitelistError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass(frozen=True)
class DeviceSpec:
    device_id: str
    name: str
    room: str
    room_label: str
    kind: str
    read_only: bool
    ha_entity_id: str
    integration: str
    allowed_actions: tuple[str, ...]
    allowed_modes: tuple[str, ...] = ()
    min_temp: int = 18
    max_temp: int = 30
    one_way_ir: bool = False
    hint: str = ""
    # 鐵門專用：「鐵門繼電器已動作」自動化，讀它的 last_triggered 當動作證據
    evidence_entity_id: str = ""
    # 一台設備的其他唯讀實體：欄位名稱 -> 實體 ID（例如洗衣機的剩餘時間）
    extra_entities: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SceneSpec:
    scene_id: str
    name: str
    description: str
    ha_entity_id: str


class WhitelistRegistry:
    def __init__(self, config_path: Path | None = None, *, table: Mapping[str, Any] | None = None) -> None:
        """table 有給就整張用它（正式模式的 site_config），不讀、也不疊合設備表檔案。"""
        raw = json.loads(config_path.read_text(encoding="utf-8")) if table is None else table
        titles = raw.get("room_titles", {})
        self.room_titles = {room: str(titles.get(room, default)) for room, default in TITLED_ROOMS.items()}
        self.devices: dict[str, DeviceSpec] = {}
        for dev_id, item in raw.get("devices", {}).items():
            # Defense-in-depth: never allow camera entities even if misconfigured
            if dev_id.startswith("camera") or item.get("kind") == "camera":
                continue
            self.devices[dev_id] = DeviceSpec(
                device_id=dev_id,
                name=str(item["name"]),
                room=str(item["room"]),
                room_label=str(item["room_label"]),
                kind=str(item["kind"]),
                read_only=bool(item.get("read_only", False)),
                ha_entity_id=str(item["ha_entity_id"]),
                integration=str(item.get("integration", "")),
                allowed_actions=tuple(item.get("allowed_actions", ())),
                allowed_modes=tuple(item.get("allowed_modes", ())),
                min_temp=int(item.get("min_temp", 18)),
                max_temp=int(item.get("max_temp", 30)),
                one_way_ir=bool(item.get("one_way_ir", False)),
                hint=str(item.get("hint", "")),
                evidence_entity_id=str(item.get("evidence_entity_id", "")),
                extra_entities={str(k): str(v) for k, v in item.get("extra_entities", {}).items()},
            )

        self.scenes: dict[str, SceneSpec] = {}
        for sc_id, item in raw.get("scenes", {}).items():
            if sc_id not in ALLOWED_SCENES:
                continue
            self.scenes[sc_id] = SceneSpec(
                scene_id=sc_id,
                name=str(item["name"]),
                description=str(item.get("description", "")),
                ha_entity_id=str(item["ha_entity_id"]),
            )

    @property
    def gate(self) -> DeviceSpec | None:
        return next((s for s in self.devices.values() if s.kind == "gate"), None)

    def config_problems(self) -> list[str]:
        """設備表本身的錯（不連 HA 就查得到）。正式模式有任何一項就拒絕啟動。"""
        bad: list[str] = []

        def check(label: str, entity_id: str, domains: frozenset[str]) -> None:
            if PLACEHOLDER in entity_id or not entity_id:
                bad.append(f"{label}：實體還沒填")
            elif not ENTITY_ID_RE.fullmatch(entity_id):
                bad.append(f"{label}：實體格式錯誤")
            elif entity_id.split(".", 1)[0] not in domains:
                bad.append(f"{label}：實體類型應為 {'／'.join(sorted(domains))}")

        for dev_id, spec in self.devices.items():
            if spec.room not in ROOM_IDS:
                bad.append(f"{dev_id}：不認得的房間代號")
            domain = KIND_DOMAINS.get(spec.kind)
            if domain is None:
                bad.append(f"{dev_id}：不支援的設備類型")
                continue
            check(dev_id, spec.ha_entity_id, frozenset({domain}))
            for key, entity_id in spec.extra_entities.items():
                check(f"{dev_id}.{key}", entity_id, EXTRA_ENTITY_DOMAINS)
            if spec.kind == "gate":
                check(f"{dev_id}.evidence_entity_id", spec.evidence_entity_id, frozenset({"automation"}))
                if spec.allowed_actions != (GATE_ACTION,):
                    bad.append(f"{dev_id}：鐵門動作只能是 {GATE_ACTION}")
        if sum(s.kind == "gate" for s in self.devices.values()) > 1:
            bad.append("設備表：鐵門只能有一個")
        for sc in self.scenes.values():
            check(f"scene:{sc.scene_id}", sc.ha_entity_id, frozenset({"scene"}))
        return bad

    def get_device(self, device_id: str) -> DeviceSpec:
        spec = self.devices.get(device_id)
        if spec is None:
            raise WhitelistError(403, "DEVICE_NOT_ALLOWED", "設備不在白名單內")
        return spec

    def get_scene(self, scene_id: str) -> SceneSpec:
        spec = self.scenes.get(scene_id)
        if spec is None:
            raise WhitelistError(400, "SCENE_NOT_ALLOWED", "場景不在白名單內")
        return spec

    def validate_device_action(
        self,
        device_id: str,
        action: str,
        params: dict[str, Any] | None,
    ) -> tuple[DeviceSpec, str, dict[str, Any]]:
        spec = self.get_device(device_id)
        if spec.read_only:
            raise WhitelistError(403, "DEVICE_READ_ONLY", "此設備僅供檢視狀態，不允許寫入操作")
        if action not in spec.allowed_actions or (spec.kind == "gate" and action != GATE_ACTION):
            raise WhitelistError(400, "ACTION_NOT_ALLOWED", "此設備不允許該操作")

        p = params or {}
        if not isinstance(p, dict):
            raise WhitelistError(400, "INVALID_PARAMS", "參數格式錯誤")

        validated: dict[str, Any] = {}

        if spec.kind == "climate":
            if action == "power":
                if set(p.keys()) != {"state"} or p.get("state") not in {"on", "off"}:
                    raise WhitelistError(400, "INVALID_PARAMS", "電源參數僅接受 on 或 off")
                validated["state"] = p["state"]
            elif action == "set_temperature":
                if set(p.keys()) != {"temperature"}:
                    raise WhitelistError(400, "INVALID_PARAMS", "請提供單一 temperature 整數參數")
                temp = p.get("temperature")
                if isinstance(temp, bool) or not isinstance(temp, int):
                    raise WhitelistError(400, "INVALID_PARAMS", "冷氣溫度須為整數")
                if temp < spec.min_temp or temp > spec.max_temp:
                    raise WhitelistError(
                        400,
                        "TEMP_OUT_OF_RANGE",
                        f"冷氣溫度僅接受 {spec.min_temp} 到 {spec.max_temp}°C",
                    )
                validated["temperature"] = temp
            elif action == "set_mode":
                allowed_modes = set(spec.allowed_modes or ALLOWED_CLIMATE_MODES)
                if set(p.keys()) != {"mode"} or p.get("mode") not in allowed_modes:
                    raise WhitelistError(400, "INVALID_PARAMS", "冷氣模式不在允許清單內")
                validated["mode"] = p["mode"]

        elif spec.kind == "cover":
            if p:
                raise WhitelistError(400, "INVALID_PARAMS", "窗簾操作不接受額外參數")

        elif spec.kind == "media_player":
            if action == "power":
                if not p:
                    validated["state"] = "toggle"
                elif set(p.keys()) == {"state"} and p.get("state") in {"on", "off", "toggle"}:
                    validated["state"] = p["state"]
                else:
                    raise WhitelistError(400, "INVALID_PARAMS", "電視電源參數僅接受 on、off 或 toggle")
            else:
                if p:
                    raise WhitelistError(400, "INVALID_PARAMS", "此電視操作不接受額外參數")

        elif spec.kind == "vacuum":
            if p:
                raise WhitelistError(400, "INVALID_PARAMS", "掃地機操作不接受額外參數")

        elif spec.kind == "gate":
            if p:
                raise WhitelistError(400, "INVALID_PARAMS", "鐵門操作不接受額外參數")

        else:
            raise WhitelistError(403, "DEVICE_NOT_ALLOWED", "不支援的設備類型")

        return spec, action, validated

    def sanitize_device_for_nova(self, spec: DeviceSpec, raw_state: dict[str, Any]) -> dict[str, Any]:
        """Strictly convert raw HA/mock state to closed Chinese vocabulary & bounded ints."""
        raw_status = str(raw_state.get("status", "")).strip().lower()
        status_zh = NOVA_STATUS_VOCAB.get(raw_status, "其他")

        out: dict[str, Any] = {
            "device_id": spec.device_id,
            "name": spec.name,  # Always our own fixed name, never HA friendly_name
            "status": status_zh,
        }

        if spec.kind == "climate":
            raw_mode = str(raw_state.get("mode", "")).strip().lower()
            out["mode"] = NOVA_MODE_VOCAB.get(raw_mode, "其他")
            temp = raw_state.get("temperature")
            if isinstance(temp, int) and not isinstance(temp, bool) and 18 <= temp <= 30:
                out["temperature"] = temp

        elif spec.kind == "vacuum":
            bat = raw_state.get("battery")
            if isinstance(bat, int) and not isinstance(bat, bool) and 0 <= bat <= 100:
                out["battery"] = bat

        elif spec.kind == "sensor_washer":
            rem = raw_state.get("remaining_min")
            if isinstance(rem, int) and not isinstance(rem, bool) and 0 <= rem <= 600:
                out["remaining_min"] = rem

        return out
