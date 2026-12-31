"""site_config：App 選項裡那一段 JSON，放所有不是機密的家中資料。

啟動守衛與離線檢查指令（app.check_site_config）共用這裡的 parse_site_config。
錯誤訊息只說哪一欄錯，不帶內容。格式範例：config/site_config.example.json。
"""
from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.config import MAX_OWNER_SOURCES, OwnerDevice, parse_ip
from app.source import hostname
from app.whitelist import (
    ALLOWED_CLIMATE_MODES,
    ALLOWED_SCENES,
    KIND_DOMAINS,
    ROOM_IDS,
    TITLED_ROOMS,
    WhitelistRegistry,
)

COMMENT_PREFIX = "_"  # 底線開頭的鍵是說明，程式不讀
REQUIRED_KEYS = ("owner_username", "owner_display_name", "telegram_chat_id", "room_titles", "devices")
# 開啟 tailscale_enabled 才必填
TAILSCALE_KEYS = ("node_name", "owner_tailscale_login", "owner_devices", "mac_ipv4", "mac_ipv6")
OPTIONAL_KEYS = ("scenes",)

TAILSCALE_IPV4 = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_IPV6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")

_CODE_RE = re.compile(r"[a-z0-9_]{1,40}")
_USERNAME_RE = re.compile(r"[a-z0-9_]{2,24}")
_NODE_RE = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")
_LOGIN_RE = re.compile(r"[!-~]{3,254}")
_CHAT_RE = re.compile(r"-?[0-9]{1,20}")

_KIND_ACTIONS: dict[str, frozenset[str]] = {
    "climate": frozenset({"power", "set_temperature", "set_mode"}),
    "cover": frozenset({"open", "stop", "close"}),
    "media_player": frozenset({"power", "vol_up", "vol_down", "mute"}),
    "vacuum": frozenset({"start", "pause", "dock"}),
    "gate": frozenset({"toggle"}),
}
_DEVICE_REQUIRED = ("name", "room", "room_label", "kind", "ha_entity_id")
_DEVICE_TEXT = (*_DEVICE_REQUIRED, "integration", "hint", "evidence_entity_id")
_DEVICE_BOOL = ("read_only", "one_way_ir")
_DEVICE_LIST = ("allowed_actions", "allowed_modes")
_DEVICE_INT = ("min_temp", "max_temp")
_DEVICE_KEYS = {*_DEVICE_TEXT, *_DEVICE_BOOL, *_DEVICE_LIST, *_DEVICE_INT, "extra_entities"}
_SCENE_REQUIRED = ("name", "ha_entity_id")


class SiteConfigError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("；".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class SiteConfig:
    owner_username: str
    owner_display_name: str
    telegram_chat_id: str
    node_name: str
    owner_tailscale_login: str
    owner_devices: tuple[OwnerDevice, ...]
    mac_ipv4: str
    mac_ipv6: str
    table: Mapping[str, Any]  # devices、scenes、room_titles，格式同 devices.json


def strict_json(raw: str) -> Any:
    """重複的鍵一律拒絕：後面的會默默蓋掉前面的，看不出哪個生效。"""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out = dict(items)
        if len(out) != len(items):
            raise ValueError("重複的鍵")
        return out

    return json.loads(raw, object_pairs_hook=pairs)


def _text_ok(value: Any, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) and len(value) <= limit and value.isprintable()


def _tailscale_ip(value: Any, network: ipaddress.IPv4Network | ipaddress.IPv6Network) -> str:
    # 區域代號（結尾 %1）會讓同一個位址看起來不同，一律不收
    ip = parse_ip(value) if isinstance(value, str) and "%" not in value else None
    # 對映寫法（::ffff:a.b.c.d）兩欄都不收
    return str(ip) if ip and ip in network and (":" in value) == (network.version == 6) else ""


def _check_devices(devices: Any, bad: list[str]) -> None:
    if not isinstance(devices, dict) or not devices:
        bad.append("devices：必須是物件，而且至少一台")
        return
    for n, (dev_id, item) in enumerate(devices.items(), 1):
        if not _CODE_RE.fullmatch(dev_id):
            bad.append(f"devices 第 {n} 台：設備代號只能用小寫英數與底線，最多 40 字")
            continue
        where = f"devices.{dev_id}"
        if not isinstance(item, dict):
            bad.append(f"{where}：必須是物件")
            continue
        if any(k not in _DEVICE_KEYS and not k.startswith(COMMENT_PREFIX) for k in item):
            bad.append(f"{where}：有不認得的欄位")
        bad.extend(f"{where}.{k}：必填" for k in _DEVICE_REQUIRED if k not in item)
        for k in _DEVICE_TEXT:
            optional_blank = k not in _DEVICE_REQUIRED and item.get(k) == ""
            if k in item and not optional_blank and not _text_ok(item[k], 255 if k.endswith("entity_id") else 40):
                bad.append(f"{where}.{k}：必須是文字，不可空白或過長")
        bad.extend(f"{where}.{k}：必須是 true 或 false" for k in _DEVICE_BOOL if not isinstance(item.get(k, False), bool))
        for k in _DEVICE_LIST:
            value = item.get(k, [])
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                bad.append(f"{where}.{k}：必須是文字清單")
                continue
            kind = item.get("kind")
            allowed = ALLOWED_CLIMATE_MODES if k == "allowed_modes" else _KIND_ACTIONS.get(str(kind), frozenset())
            if not set(value) <= allowed:
                bad.append(f"{where}.{k}：有這類設備不支援的項目")
        temps = [item.get("min_temp", 18), item.get("max_temp", 30)]
        if any(isinstance(t, bool) or not isinstance(t, int) for t in temps) or not 10 <= temps[0] < temps[1] <= 35:
            bad.append(f"{where}.min_temp／max_temp：必須是 10 到 35 的整數，而且下限小於上限")
        extra = item.get("extra_entities", {})
        if not isinstance(extra, dict) or not all(
            _CODE_RE.fullmatch(k) and _text_ok(v, 255) for k, v in extra.items()
        ):
            bad.append(f"{where}.extra_entities：必須是「欄位代號: 實體名稱」")
        if item.get("kind") not in tuple(KIND_DOMAINS):
            bad.append(f"{where}.kind：不支援的設備類型")
        if item.get("room") not in ROOM_IDS:
            bad.append(f"{where}.room：房間代號只能是 {'、'.join(ROOM_IDS)}")
        if dev_id.startswith("camera"):
            bad.append(f"{where}：攝影機不可納入")


def _check_scenes(scenes: Any, bad: list[str]) -> None:
    if not isinstance(scenes, dict):
        bad.append("scenes：必須是物件")
        return
    for n, (sc_id, item) in enumerate(scenes.items(), 1):
        if sc_id not in ALLOWED_SCENES:
            bad.append(f"scenes 第 {n} 個：代號只能是 {'、'.join(sorted(ALLOWED_SCENES))}")
        elif (
            not isinstance(item, dict)
            or any(k not in (*_SCENE_REQUIRED, "description") and not k.startswith(COMMENT_PREFIX) for k in item)
            or not all(_text_ok(item.get(k), 255) for k in _SCENE_REQUIRED)
            or not isinstance(item.get("description", ""), str)
        ):
            bad.append(f"scenes.{sc_id}：格式錯誤")


def _check_owner_devices(raw: Any, bad: list[str]) -> tuple[OwnerDevice, ...]:
    if not isinstance(raw, dict) or len(raw) > MAX_OWNER_SOURCES:
        bad.append(f"owner_devices：必須是物件，最多 {MAX_OWNER_SOURCES} 台")
        return ()
    out: list[OwnerDevice] = []
    for n, (code, item) in enumerate(raw.items(), 1):
        where = f"owner_devices 第 {n} 台"
        if not _CODE_RE.fullmatch(code):
            bad.append(f"{where}：裝置代號只能用小寫英數與底線")
            continue
        if not isinstance(item, dict) or set(item) != {"ipv4", "ipv6"}:
            bad.append(f"{where}：必須剛好有 ipv4、ipv6 兩欄")
            continue
        v4, v6 = _tailscale_ip(item["ipv4"], TAILSCALE_IPV4), _tailscale_ip(item["ipv6"], TAILSCALE_IPV6)
        if not v4:
            bad.append(f"{where}.ipv4：不是 Tailscale 的 IPv4 位址")
        if not v6:
            bad.append(f"{where}.ipv6：不是 Tailscale 的 IPv6 位址")
        out.append(OwnerDevice(code=code, ipv4=v4, ipv6=v6))
    ips = [parse_ip(ip) for d in out for ip in (d.ipv4, d.ipv6) if ip]
    if len(set(ips)) != len(ips):
        bad.append("owner_devices：兩台裝置的位址不可相同")
    return tuple(out)


def parse_site_config(raw: str) -> SiteConfig:
    """格式不對就丟 SiteConfigError（列出全部有問題的欄位，不含內容）。"""
    try:
        data = strict_json(raw)
    except (ValueError, RecursionError):
        raise SiteConfigError(["site_config：不是合法的 JSON（或有重複的鍵）"]) from None
    if not isinstance(data, dict):
        raise SiteConfigError(["site_config：最外層必須是物件"])
    data = {k: v for k, v in data.items() if not k.startswith(COMMENT_PREFIX)}

    bad: list[str] = []
    if any(k not in (*REQUIRED_KEYS, *TAILSCALE_KEYS, *OPTIONAL_KEYS) for k in data):
        bad.append("site_config：有不認得的欄位")
    bad.extend(f"{k}：必填" for k in REQUIRED_KEYS if k not in data)

    def text(key: str, pattern: re.Pattern[str], rule: str) -> str:
        value = data.get(key, "")
        if value == "" and key in TAILSCALE_KEYS:
            return ""
        if key in data and not (isinstance(value, str) and pattern.fullmatch(value)):
            bad.append(f"{key}：{rule}")
            return ""
        return value

    username = text("owner_username", _USERNAME_RE, "只能用小寫英數與底線，2 到 24 字")
    chat_id = text("telegram_chat_id", _CHAT_RE, "必須是用引號包起來的數字代號")
    login = text("owner_tailscale_login", _LOGIN_RE, "格式錯誤")
    display_name = data.get("owner_display_name", "")
    if "owner_display_name" in data and not _text_ok(display_name, 20):
        bad.append("owner_display_name：必須是文字，1 到 20 字")

    node = data.get("node_name", "")
    if node != "":
        node = hostname("//" + node) if isinstance(node, str) and _NODE_RE.fullmatch(node.lower().rstrip(".")) else ""
        if not node:
            bad.append("node_name：必須是完整的節點名稱（含點、不含 https 與埠）")

    titles = data.get("room_titles", {})
    if "room_titles" in data and (
        not isinstance(titles, dict)
        or set(titles) != set(TITLED_ROOMS)
        or not all(_text_ok(v, 20) for v in titles.values())
    ):
        bad.append(f"room_titles：必須剛好有 {'、'.join(TITLED_ROOMS)} 兩個標題，各 1 到 20 字")

    macs = {}
    for key, network in (("mac_ipv4", TAILSCALE_IPV4), ("mac_ipv6", TAILSCALE_IPV6)):
        macs[key] = ""
        if data.get(key, "") != "":
            macs[key] = _tailscale_ip(data[key], network)
            if not macs[key]:
                bad.append(f"{key}：不是 Tailscale 的 IPv{network.version} 位址")
    owner_devices = _check_owner_devices(data.get("owner_devices", {}), bad)
    device_ips = {parse_ip(ip) for d in owner_devices for ip in (d.ipv4, d.ipv6) if ip}
    if device_ips & {parse_ip(ip) for ip in macs.values() if ip}:
        bad.append("owner_devices：不可包含這台主機（跑虛擬機的那台電腦）的位址")

    if "devices" in data:
        _check_devices(data["devices"], bad)
    _check_scenes(data.get("scenes", {}), bad)
    if bad:
        raise SiteConfigError(bad)

    table = {k: data.get(k, {}) for k in ("devices", "scenes", "room_titles")}
    bad.extend(WhitelistRegistry(table=table).config_problems())  # 實體類型、鐵門規則
    if bad:
        raise SiteConfigError(bad)
    return SiteConfig(
        owner_username=username,
        owner_display_name=display_name.strip(),
        telegram_chat_id=chat_id,
        node_name=node,
        owner_tailscale_login=login,
        owner_devices=owner_devices,
        mac_ipv4=macs["mac_ipv4"],
        mac_ipv6=macs["mac_ipv6"],
        table=table,
    )
