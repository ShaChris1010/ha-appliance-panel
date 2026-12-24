"""判斷請求來源。正式模式（tailscale_serve）的來源資格只在這裡判斷。

正式模式只聽 Unix socket，連得進來的只有 tailscaled；下面三個標頭由 Tailscale Serve 覆寫，
瀏覽器自己帶的同名標頭會被蓋掉。含底線的寫法（X_Forwarded_For）名稱不同，一律不看。
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.config import SERVE_MODE, Settings, normalize_ip

_HOST_RE = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")


@dataclass(frozen=True)
class Source:
    ip: str  # 真實位址，寫稽核用
    key: str  # 站主比對、限流、鎖定、工作階段用；正式模式是裝置代號，direct 模式就是位址


def hostname(netloc_url: str) -> str:
    try:
        return (urlsplit(netloc_url).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def header_values(headers: Iterable[tuple[bytes, bytes]], name: str) -> list[str]:
    wanted = name.lower().encode("ascii")
    return [v.decode("latin-1") for k, v in headers if k.lower() == wanted]


def qualify_serve_source(headers: Iterable[tuple[bytes, bytes]], settings: Settings) -> Source | None:
    """正式模式：全部條件成立才回傳來源，否則回 None；不丟例外。"""
    headers = list(headers)
    if settings.source_mode != SERVE_MODE or not settings.tailscale_enabled:
        return None
    if not settings.node_name or not settings.owner_tailscale_login:
        return None
    if header_values(headers, "tailscale-funnel-request"):
        return None

    logins = header_values(headers, "tailscale-user-login")
    if len(logins) != 1 or logins[0].strip().lower() != settings.owner_tailscale_login.lower():
        return None

    hosts = header_values(headers, "x-forwarded-host")
    if len(hosts) != 1 or not _HOST_RE.fullmatch(hosts[0]) or hostname("//" + hosts[0]) != settings.node_name:
        return None

    forwarded = header_values(headers, "x-forwarded-for")
    ip = normalize_ip(forwarded[0]) if len(forwarded) == 1 else ""
    device = settings.device_for_ip(ip)
    return Source(ip=ip, key=device.code) if device else None
