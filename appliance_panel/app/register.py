"""登記模式：不開網頁、不需要其他設定。印精簡自檢，讀一次 HA，只列實體名稱與顯示名稱，然後停在原地。"""
from __future__ import annotations

import os
import signal
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from app.adapters.base import HAAdapterError, ha_read_code
from app.adapters.ha_client import HAClient
from app.config import SUPERVISOR_HA_URL
from app.options import DB_ENV, TOKEN_ENV
from app.selfcheck import folder_writable, not_root, say, yes_no
from app.whitelist import ENTITY_ID_RE

# 感測類很多，只留可能用得到的；寧可多列幾個無關的，也不要漏掉
_WASHER_CLASSES = {"enum", "duration", "timestamp"}
_WASHER_WORDS = ("wash", "remain", "洗衣", "剩餘")
_OPENING_CLASSES = {"door", "window", "opening", "garage_door"}
_OPENING_WORDS = ("door", "window", "contact", "magnet", "門", "窗")


def _classify(entity_id: str, name: str, device_class: Any) -> str | None:
    domain = entity_id.split(".", 1)[0]
    simple = {
        "climate": "冷氣",
        "cover": "窗簾",
        "media_player": "電視",
        "script": "腳本",
        "automation": "自動化",
    }
    if domain in simple:
        return simple[domain]
    words = f"{entity_id} {name}".lower()
    kind = device_class if isinstance(device_class, str) else ""
    if domain == "sensor" and (kind in _WASHER_CLASSES or any(w in words for w in _WASHER_WORDS)):
        return "洗衣機感測"
    if domain == "binary_sensor" and (kind in _OPENING_CLASSES or any(w in words for w in _OPENING_WORDS)):
        return "門窗感應"
    return None


def list_entities(states: list[Any]) -> list[str]:
    """只取實體名稱與顯示名稱；狀態值與其他屬性一律不帶出來。"""
    rows: list[tuple[str, str, str]] = []
    for item in states:
        if not isinstance(item, dict):
            continue
        entity_id, attrs = item.get("entity_id"), item.get("attributes")
        if not isinstance(entity_id, str) or not ENTITY_ID_RE.fullmatch(entity_id):
            continue
        attrs = attrs if isinstance(attrs, dict) else {}
        raw_name = attrs.get("friendly_name")
        name = "".join(c if c.isprintable() else " " for c in raw_name)[:80] if isinstance(raw_name, str) else ""
        group = _classify(entity_id, name, attrs.get("device_class"))
        if group:
            rows.append((group, entity_id, name or "（沒有顯示名稱）"))
    return [f"[登記] {group}｜{entity_id}｜{name}" for group, entity_id, name in sorted(rows)]


def _wait_for_stop() -> None:
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.wait(3600):
        pass


def run_register(
    env: Mapping[str, str] | None = None,
    *,
    out: Callable[[str], None] = say,
    wait: Callable[[], None] = _wait_for_stop,
    transport: httpx.BaseTransport | None = None,
) -> int:
    env = os.environ if env is None else env
    db_path = env.get(DB_ENV, "").strip()
    token = env.get(TOKEN_ENV, "").strip()
    states: list[Any] = []
    code = "OK"
    try:
        states = HAClient(SUPERVISOR_HA_URL, token, transport).get_states()
    except HAAdapterError as exc:
        code = ha_read_code(exc)

    out("[自檢] 精簡自檢開始")
    out(f"[自檢] 主控板程式不是 root：{yes_no(not_root())}")
    out(f"[自檢] 資料庫資料夾可寫：{yes_no(bool(db_path) and folder_writable(Path(db_path).parent))}")
    out(f"[自檢] 有讀到權杖：{yes_no(bool(token))}")
    out(f"[自檢] HA 可讀：{yes_no(code == 'OK', code)}")
    out("[自檢] tailscaled：未啟用")
    out("[自檢] 精簡自檢結束")
    for line in list_entities(states):
        out(line)
    out("[登記] 結束。程式停在這裡；抄完後關掉 register_mode 再重新啟動")
    wait()
    return 0
