"""正式模式的設定：入口程式交接過來的 App 選項檔（HUB_OPTIONS_FILE），加上三個環境變數。

不讀 .env，也不看其他環境變數。錯誤訊息只含欄位名稱。
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import (
    OPTIONS_ENV,
    SERVE_MODE,
    SUPERVISOR_HA_URL,
    Settings,
    StartupRefused,
    check_startup_settings,
)
from app.site_config import SiteConfig, SiteConfigError, parse_site_config, strict_json

SOCKET_ENV = "HUB_SOCKET_PATH"
DB_ENV = "HUB_DB_PATH"
TOKEN_ENV = "SUPERVISOR_TOKEN"
# 選填：入口程式（root）量到的 tailscaled 狀態；主控板使用者看不到別人的環境變數，只能由它代報
TAILSCALED_REPORT_ENV = "HUB_TAILSCALED_REPORT"

_BOOL_FIELDS = ("register_mode", "tailscale_enabled")
_TEXT_FIELDS = ("site_config", "owner_password", "telegram_token")
MAX_SOCKET_PATH_BYTES = 100  # Linux 上限 108、macOS 104，含結尾


@dataclass(frozen=True)
class HubOptions:
    register_mode: bool = False
    tailscale_enabled: bool = False
    site_config: str = field(default="", repr=False)
    owner_password: str = field(default="", repr=False)
    telegram_token: str = field(default="", repr=False)


def _encodable(text: str) -> bool:
    """落單的代理字元（JSON 裡的 \\ud800）讀得進來，卻寫不出去。"""
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def load_options(path: Path) -> HubOptions:
    try:
        raw = strict_json(path.read_text(encoding="utf-8"))
    except OSError:
        raise StartupRefused(f"{OPTIONS_ENV}：選項檔讀不到") from None
    except (ValueError, RecursionError):
        raise StartupRefused(f"{OPTIONS_ENV}：選項檔不是合法的 JSON") from None
    if not isinstance(raw, dict):
        raise StartupRefused(f"{OPTIONS_ENV}：選項檔最外層必須是物件")
    bad: list[str] = []
    if any(k not in (*_BOOL_FIELDS, *_TEXT_FIELDS) for k in raw):
        bad.append(f"{OPTIONS_ENV}：有不認得的選項")
    values: dict[str, Any] = {k: v for k, v in raw.items() if v is not None}  # 沒填的選填欄位
    bad.extend(f"{k}：必須是開或關" for k in _BOOL_FIELDS if not isinstance(values.get(k, False), bool))
    for k in _TEXT_FIELDS:
        value = values.get(k, "")
        if not isinstance(value, str):
            bad.append(f"{k}：必須是文字")
        elif not _encodable(value):
            bad.append(f"{k}：含有無法編碼的字元")
    if bad:
        raise StartupRefused("；".join(bad))
    return HubOptions(**values)


def serve_settings(site: SiteConfig, **values: Any) -> Settings:
    return Settings(
        demo_mode=False,
        source_mode=SERVE_MODE,
        ha_adapter="ha",
        ha_base_url=SUPERVISOR_HA_URL,
        telegram_mode="live",
        cookie_secure=True,
        seed_demo_family=False,
        nova_enabled=False,
        owner_username=site.owner_username,
        owner_display_name=site.owner_display_name,
        telegram_chat_id=site.telegram_chat_id,
        node_name=site.node_name,
        owner_tailscale_login=site.owner_tailscale_login,
        owner_devices=site.owner_devices,
        mac_ipv4=site.mac_ipv4,
        mac_ipv6=site.mac_ipv6,
        site_table=site.table,
        **values,
    )


def _absolute_path(env: Mapping[str, str], name: str, bad: list[str]) -> Path:
    path = Path(env.get(name, "").strip())
    if not path.is_absolute() or not path.parent.is_dir():
        bad.append(f"{name}：必須是絕對路徑，而且所在資料夾要存在")
    return path


def settings_from_options(options: HubOptions, env: Mapping[str, str] | None = None) -> Settings:
    """正式模式唯一的設定來源；不安全就丟 StartupRefused。"""
    env = os.environ if env is None else env
    bad: list[str] = []
    socket_path = _absolute_path(env, SOCKET_ENV, bad)
    if len(os.fsencode(socket_path)) > MAX_SOCKET_PATH_BYTES:
        bad.append(f"{SOCKET_ENV}：路徑太長")
    db_path = _absolute_path(env, DB_ENV, bad)
    site = None
    if not options.site_config.strip():
        bad.append("site_config：未設定")
    else:
        try:
            site = parse_site_config(options.site_config)
        except SiteConfigError as exc:
            bad.extend(exc.problems)
    if site is None or bad:
        raise StartupRefused("；".join(bad))
    report = env.get(TAILSCALED_REPORT_ENV, "").strip()
    settings = serve_settings(
        site,
        tailscale_enabled=options.tailscale_enabled,
        socket_path=socket_path,
        db_path=db_path,
        ha_token=env.get(TOKEN_ENV, "").strip(),  # 缺了照常啟動，自檢摘要會寫 HA_TOKEN_MISSING
        owner_password=options.owner_password,
        telegram_bot_token=options.telegram_token.strip(),
        tailscaled_report_path=Path(report) if report else None,
    )
    check_startup_settings(settings)
    return settings
