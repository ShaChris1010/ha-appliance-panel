from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

BASE_DIR = Path(__file__).resolve().parent.parent

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(val: str | None, default: int) -> int:
    if val is None or not val.strip():
        return default
    return int(val.strip())


_MAPPED_RANGE = ipaddress.IPv6Network("::ffff:0:0/96")


def _normalize_network(net: IPNetwork) -> IPNetwork:
    """IPv4 對映的 IPv6 網段還原成 IPv4，和 normalize_ip 對來源位址做的一致；否則封鎖會形同虛設。

    比對映範圍更大的 IPv6 網段（例如 ::/0）看起來涵蓋 IPv4 來源、實際上比對不到，直接拒絕。
    """
    if isinstance(net, ipaddress.IPv4Network):
        return net
    if net.subnet_of(_MAPPED_RANGE):
        base = int(net.network_address) & 0xFFFFFFFF
        return ipaddress.IPv4Network((base, net.prefixlen - _MAPPED_RANGE.prefixlen))
    if net.overlaps(_MAPPED_RANGE):
        raise ValueError("IPv6 網段涵蓋了 IPv4 對映範圍，請分開寫 IPv4 與 IPv6 網段")
    return net


def parse_cidrs(raw: str | Sequence[str] | None) -> tuple[IPNetwork, ...]:
    if not raw:
        return ()
    parts = raw.split(",") if isinstance(raw, str) else list(raw)
    nets: list[IPNetwork] = []
    for part in parts:
        item = part.strip()
        if not item:
            continue
        nets.append(_normalize_network(ipaddress.ip_network(item, strict=False)))
    return tuple(nets)


def ip_in_networks(ip_str: str | None, networks: Sequence[IPNetwork]) -> bool:
    if not ip_str or not networks:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    return any(addr in net for net in networks)


def is_loopback_ip(ip_str: str | None) -> bool:
    if not ip_str:
        return False
    try:
        return ipaddress.ip_address(ip_str.strip()).is_loopback
    except ValueError:
        return False


def _read_dotenv(env_path: Path) -> dict[str, str]:
    """Minimal .env reader. Returns values only; never writes secrets into os.environ."""
    if not env_path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip():
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


DEMO_NOVA_KEY = "demo-nova-key-change-in-production"
DEMO_OWNER_PASSWORD = "demo-owner-password"
DEMO_FAMILY_PASSWORD = "demo-family-password"

# 內建展示值＋.env.example 的四個範本值：正式模式一律視為「沒設定」
KNOWN_WEAK_SECRETS: tuple[str, ...] = (
    DEMO_NOVA_KEY,
    DEMO_OWNER_PASSWORD,
    DEMO_FAMILY_PASSWORD,
    "replace-with-ha-long-lived-token",
    "change-me-strong-nova-api-key",
    "change-me-owner-password",
    "change-me-family-password",
)

# .env.example 與 site_config.example.json 的示意位址（不是任何真實設備）
EXAMPLE_SOURCE_NETWORKS: tuple[IPNetwork, ...] = parse_cidrs(
    "100.64.0.10/32,100.64.0.21/32,100.64.0.22/32,"
    "fd7a:115c:a1e0::10/128,fd7a:115c:a1e0::21/128,fd7a:115c:a1e0::22/128"
)

DEFAULT_PRIVATE_LINK_CIDR = "192.0.2.1/32"  # 文件用網段的示意位址
MAX_OWNER_SOURCES = 2

DIRECT_MODE = "direct"  # 只看直接連線的對端位址；只限展示與預覽
SERVE_MODE = "tailscale_serve"  # 正式模式唯一可用：只聽 Unix socket，來源由 app.source 判斷
OPTIONS_ENV = "HUB_OPTIONS_FILE"
SUPERVISOR_HA_URL = "http://supervisor/core"


@dataclass(frozen=True)
class OwnerDevice:
    """站主的一台裝置。兩個位址算同一台：限流、鎖定、工作階段都用 code。"""

    code: str
    ipv4: str
    ipv6: str


class StartupRefused(RuntimeError):
    """設定不安全，拒絕啟動。訊息只含設定名稱，不含設定值。"""


@dataclass(frozen=True)
class Settings:
    demo_mode: bool = False
    source_mode: str = DIRECT_MODE
    db_path: Path = field(default_factory=lambda: BASE_DIR / "data" / "hub.db")
    devices_config_path: Path = field(default_factory=lambda: BASE_DIR / "config" / "devices.json")

    # Home Assistant adapter
    ha_adapter: str = "mock"  # "mock" | "ha"
    ha_base_url: str = "http://127.0.0.1:8123"
    ha_token: str = field(default="", repr=False)

    # Identity & Source binding
    # 正式部署時 NOVA_ALLOWED_CIDRS 必須【只放】這台主機（跑虛擬機的那台電腦）↔ VM 私有內線 IP
    # 本機預覽（DEMO_MODE=1）時預設自動加上 127.0.0.1/32,::1/128 方便測試
    nova_enabled: bool = False
    nova_api_key: str = field(default="", repr=False)
    nova_allowed_cidrs: tuple[IPNetwork, ...] = field(default_factory=tuple)
    mac_blocked_web_cidrs: tuple[IPNetwork, ...] = field(default_factory=tuple)
    web_allowed_cidrs: tuple[IPNetwork, ...] = field(default_factory=tuple)
    # 站主只能從這幾個單一位址（手機、iPad）登入與操作；空白＝站主無法登入
    owner_allowed_ips: tuple[IPNetwork, ...] = field(default_factory=tuple)

    # 監聽位址：沒有預設值，啟動入口會拒絕空白與「所有介面」
    listen_host: str = ""
    listen_port: int = 8080

    # 以下只在 tailscale_serve 使用。允許來源就是 owner_devices，不看上面的網段設定；
    # 日後開放家人帳號前，要把獨立的封鎖清單加回來
    tailscale_enabled: bool = False  # 關著時所有網頁請求一律 403
    socket_path: Path | None = None
    node_name: str = field(default="", repr=False)
    owner_tailscale_login: str = field(default="", repr=False)
    owner_devices: tuple[OwnerDevice, ...] = field(default=(), repr=False)
    mac_ipv4: str = field(default="", repr=False)
    mac_ipv6: str = field(default="", repr=False)
    site_table: Mapping[str, Any] | None = field(default=None, repr=False)  # 整張取代 devices.json
    tailscaled_report_path: Path | None = None

    # Cookie & Session
    cookie_name: str = "home_hub_session"
    cookie_secure: bool = False
    session_ttl_days: int = 30

    # Login protection & Rate limiting
    login_max_failures: int = 5
    login_lockout_seconds: int = 900
    # 每個限流視窗內的登入嘗試次數；站主已登記的來源不佔用、也不受限於前兩項
    login_rate_limit_global: int = 10
    login_rate_limit_per_source: int = 5
    login_rate_limit_owner: int = 5  # 站主每個已登記來源各自的額度
    rate_limit_window_seconds: int = 60
    rate_limit_per_actor: int = 30
    rate_limit_global: int = 80

    # Telegram Notifier (independent bot, plain text no links)
    telegram_mode: str = "mock"  # "mock" | "live"
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = field(default="", repr=False)
    telegram_max_retries: int = 3

    # Seed accounts (only used when users table is empty)
    owner_username: str = "demo"
    owner_display_name: str = "屋主"
    owner_password: str = field(default=DEMO_OWNER_PASSWORD, repr=False)
    seed_demo_family: bool = True
    demo_family_username: str = "member"
    demo_family_display_name: str = "成員"
    demo_family_password: str = field(default=DEMO_FAMILY_PASSWORD, repr=False)

    @property
    def effective_web_blocked_cidrs(self) -> tuple[IPNetwork, ...]:
        """CIDRs forbidden from logging in or using owner/family web sessions.

        In production (DEMO_MODE=0): EVERY CIDR in NOVA_ALLOWED_CIDRS AND MAC_BLOCKED_WEB_CIDRS
        is strictly blocked from owner/family web endpoints (身分綁來源).
        In local preview (DEMO_MODE=1): non-loopback NOVA_ALLOWED_CIDRS and all
        MAC_BLOCKED_WEB_CIDRS remain blocked, while 127.0.0.1/::1 may preview the web UI
        unless explicitly listed in MAC_BLOCKED_WEB_CIDRS.
        """
        blocked: list[IPNetwork] = list(self.mac_blocked_web_cidrs)
        for net in self.nova_allowed_cidrs:
            if self.demo_mode and net.is_loopback:
                continue
            if net not in blocked:
                blocked.append(net)
        return tuple(blocked)

    def is_nova_ip_allowed(self, client_ip: str | None) -> bool:
        return ip_in_networks(client_ip, self.nova_allowed_cidrs)

    def is_web_ip_allowed(self, client_ip: str | None) -> bool:
        if not client_ip:
            return False
        try:
            ipaddress.ip_address(client_ip.strip())
        except ValueError:
            return False
        if ip_in_networks(client_ip, self.effective_web_blocked_cidrs):
            return False
        if self.web_allowed_cidrs and not ip_in_networks(client_ip, self.web_allowed_cidrs):
            return False
        return True

    def is_owner_ip_allowed(self, client_ip: str | None) -> bool:
        return ip_in_networks(client_ip, self.owner_allowed_ips)

    def device_for_ip(self, ip: str) -> OwnerDevice | None:
        addr = parse_ip(ip)
        if addr is None:
            return None
        return next((d for d in self.owner_devices if addr in (parse_ip(d.ipv4), parse_ip(d.ipv6))), None)

    @property
    def owner_source_count(self) -> int:
        return len(self.owner_devices if self.source_mode == SERVE_MODE else self.owner_allowed_ips)

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "Settings":
        """讀 .env 與環境變數（只給展示模式用）；不安全就丟 StartupRefused。正式模式走 app.options。"""
        env: Mapping[str, str] = {
            **_read_dotenv(env_file if env_file is not None else BASE_DIR / ".env"),
            **os.environ,
        }
        try:
            settings = cls._parse(env)
        except ValueError:
            raise StartupRefused("設定格式錯誤（位址、網段或數字欄位無法解析）") from None
        check_startup_settings(settings)
        return settings

    @classmethod
    def _parse(cls, env: Mapping[str, str]) -> "Settings":
        def text(name: str, default: str = "") -> str:
            return env.get(name, default).strip()

        def path(name: str, default: Path) -> Path:
            p = Path(text(name) or default)
            return p if p.is_absolute() else (BASE_DIR / p).resolve()

        demo = _parse_bool(env.get("DEMO_MODE"), default=False)
        nova_enabled = _parse_bool(env.get("NOVA_ENABLED"), default=False)
        seed_family = _parse_bool(env.get("SEED_DEMO_FAMILY"), default=demo)
        loopback = "127.0.0.1/32,::1/128"

        return cls(
            demo_mode=demo,
            db_path=path("DB_PATH", BASE_DIR / "data" / "hub.db"),
            devices_config_path=path("DEVICES_CONFIG_PATH", BASE_DIR / "config" / "devices.json"),
            ha_adapter=text("HA_ADAPTER", "mock").lower(),
            ha_base_url=text("HA_BASE_URL", "http://127.0.0.1:8123").rstrip("/"),
            ha_token=text("HA_TOKEN"),
            nova_enabled=nova_enabled,
            # Nova 關著就不載入金鑰
            nova_api_key=(text("NOVA_API_KEY", DEMO_NOVA_KEY if demo else "") if nova_enabled else ""),
            nova_allowed_cidrs=parse_cidrs(
                text(
                    "NOVA_ALLOWED_CIDRS",
                    f"{loopback},{DEFAULT_PRIVATE_LINK_CIDR}" if demo else DEFAULT_PRIVATE_LINK_CIDR,
                )
            ),
            mac_blocked_web_cidrs=parse_cidrs(
                text("MAC_BLOCKED_WEB_CIDRS", DEFAULT_PRIVATE_LINK_CIDR if demo else "")
            ),
            web_allowed_cidrs=parse_cidrs(text("WEB_ALLOWED_CIDRS")),
            owner_allowed_ips=parse_cidrs(text("OWNER_ALLOWED_IPS", loopback if demo else "")),
            listen_host=text("LISTEN_HOST"),
            listen_port=_parse_int(env.get("LISTEN_PORT"), 8080),
            cookie_secure=_parse_bool(env.get("COOKIE_SECURE"), default=False),
            session_ttl_days=_parse_int(env.get("SESSION_TTL_DAYS"), 30),
            login_max_failures=_parse_int(env.get("LOGIN_MAX_FAILURES"), 5),
            login_lockout_seconds=_parse_int(env.get("LOGIN_LOCKOUT_SECONDS"), 900),
            login_rate_limit_global=_parse_int(env.get("LOGIN_RATE_LIMIT_GLOBAL"), 10),
            login_rate_limit_per_source=_parse_int(env.get("LOGIN_RATE_LIMIT_PER_SOURCE"), 5),
            login_rate_limit_owner=_parse_int(env.get("LOGIN_RATE_LIMIT_OWNER"), 5),
            rate_limit_window_seconds=_parse_int(env.get("RATE_LIMIT_WINDOW_SECONDS"), 60),
            rate_limit_per_actor=_parse_int(env.get("RATE_LIMIT_PER_ACTOR"), 30),
            rate_limit_global=_parse_int(env.get("RATE_LIMIT_GLOBAL"), 80),
            telegram_mode=text("TELEGRAM_MODE", "mock").lower(),
            telegram_bot_token=text("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=text("TELEGRAM_CHAT_ID"),
            telegram_max_retries=_parse_int(env.get("TELEGRAM_MAX_RETRIES"), 3),
            owner_username=text("OWNER_USERNAME", "demo").lower(),
            owner_display_name=text("OWNER_DISPLAY_NAME", "屋主"),
            owner_password=env.get("OWNER_PASSWORD", DEMO_OWNER_PASSWORD if demo else ""),
            seed_demo_family=seed_family,
            demo_family_username=text("DEMO_FAMILY_USERNAME", "member").lower(),
            demo_family_display_name=text("DEMO_FAMILY_DISPLAY_NAME", "成員"),
            demo_family_password=(
                env.get("DEMO_FAMILY_PASSWORD", DEMO_FAMILY_PASSWORD if demo else "") if seed_family else ""
            ),
        )


def _is_weak_secret(value: str) -> bool:
    v = value.strip().casefold()
    return not v or v in {w.casefold() for w in KNOWN_WEAK_SECRETS}


def _is_unset_or_example(nets: Sequence[IPNetwork]) -> bool:
    return not nets or any(net in EXAMPLE_SOURCE_NETWORKS for net in nets)


def tailscale_problems(s: Settings) -> list[str]:
    """開啟 Tailscale 前必須齊全的項目。範例位址等於沒填：封鎖這台主機會形同虛設。"""
    bad = [f"{name}：未設定" for name in ("node_name", "owner_tailscale_login") if not getattr(s, name)]
    if not s.owner_devices:
        bad.append("owner_devices：至少要一台裝置")
    elif _is_unset_or_example(parse_cidrs([ip for d in s.owner_devices for ip in (d.ipv4, d.ipv6)])):
        bad.append("owner_devices：仍是範例值")
    for name in ("mac_ipv4", "mac_ipv6"):
        if _is_unset_or_example(parse_cidrs(getattr(s, name))):
            bad.append(f"{name}：未設定或仍是範例值")
    return bad


def _serve_problems(s: Settings) -> list[str]:
    """正式模式（tailscale_serve）。名稱用 App 選項與 site_config 的欄位名。"""
    bad: list[str] = []
    if s.demo_mode or s.seed_demo_family:
        bad.append("DEMO_MODE：正式模式不可開展示功能")
    if s.ha_adapter != "ha" or s.ha_base_url != SUPERVISOR_HA_URL:
        bad.append("HA_BASE_URL：正式模式只能走內建連線")
    if s.telegram_mode != "live":
        bad.append("TELEGRAM_MODE：正式模式必須是 live")
    if s.socket_path is None or s.listen_host:
        bad.append("HUB_SOCKET_PATH：正式模式只能聽 Unix socket")
    if not s.cookie_secure:
        bad.append("COOKIE_SECURE：正式模式必須是 1")
    if s.nova_enabled:
        bad.append("NOVA_ENABLED：正式模式必須關閉")
    if s.site_table is None:
        bad.append("site_config：未設定")
    if _is_weak_secret(s.owner_password):
        bad.append("owner_password：空白、展示值或範本值")
    if _is_weak_secret(s.telegram_bot_token):
        bad.append("telegram_token：未設定")
    if _is_weak_secret(s.telegram_chat_id):
        bad.append("telegram_chat_id：未設定")
    if s.tailscale_enabled:
        bad.extend(tailscale_problems(s))
    return bad


def startup_problems(s: Settings) -> list[str]:
    """所有拒絕啟動的理由（只寫設定名稱，不寫值）。"""
    if s.source_mode == SERVE_MODE:
        return _serve_problems(s)
    bad: list[str] = []
    if s.source_mode != DIRECT_MODE:
        bad.append("SOURCE_MODE：不認得的來源模式")
    if not s.owner_username:
        bad.append("OWNER_USERNAME：不可空白")

    if s.demo_mode:
        if s.ha_adapter != "mock":
            bad.append("HA_ADAPTER：展示模式只能用 mock")
        if s.telegram_mode != "mock":
            bad.append("TELEGRAM_MODE：展示模式只能用 mock")
        if s.ha_token:
            bad.append("HA_TOKEN：展示模式不可填 HA 權杖")
        return bad

    bad.append(f"DEMO_MODE：這種啟動方式只限展示；正式模式必須由 {OPTIONS_ENV} 提供設定")
    if s.ha_adapter != "ha":
        bad.append("HA_ADAPTER：正式模式必須是 ha")
    if s.telegram_mode != "live":
        bad.append("TELEGRAM_MODE：正式模式必須是 live")
    if _is_weak_secret(s.telegram_bot_token):
        bad.append("TELEGRAM_BOT_TOKEN：未設定")
    if _is_weak_secret(s.telegram_chat_id):
        bad.append("TELEGRAM_CHAT_ID：未設定")
    if not s.cookie_secure:
        bad.append("COOKIE_SECURE：正式模式必須是 1")
    if s.seed_demo_family:
        bad.append("SEED_DEMO_FAMILY：正式模式必須關閉")
    if _is_weak_secret(s.owner_password):
        bad.append("OWNER_PASSWORD：空白、預設值或範本值")
    if _is_weak_secret(s.ha_token):
        bad.append("HA_TOKEN：空白、預設值或範本值")
    if s.nova_enabled and _is_weak_secret(s.nova_api_key):
        bad.append("NOVA_API_KEY：空白、預設值或範本值")
    if not s.web_allowed_cidrs:
        bad.append("WEB_ALLOWED_CIDRS：不可空白")
    if _is_unset_or_example(s.mac_blocked_web_cidrs):
        bad.append("MAC_BLOCKED_WEB_CIDRS：未設定或仍是範例值")
    if _is_unset_or_example(s.owner_allowed_ips):
        bad.append("OWNER_ALLOWED_IPS：未設定或仍是範例值")
    elif len(s.owner_allowed_ips) > MAX_OWNER_SOURCES or any(
        net.num_addresses != 1 for net in s.owner_allowed_ips
    ):
        bad.append(f"OWNER_ALLOWED_IPS：只接受最多 {MAX_OWNER_SOURCES} 個單一位址，不可填網段")
    return bad


def check_startup_settings(s: Settings) -> None:
    bad = startup_problems(s)
    if bad:
        raise StartupRefused("；".join(bad))


def parse_ip(raw: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """判斷「是不是同一個位址」一律比這個物件，不比字串。

    IPv4 對映的 IPv6（::ffff:a.b.c.d）還原成 IPv4；不是 IP 就回 None。
    """
    try:
        addr = ipaddress.ip_address((raw or "").strip())
    except ValueError:
        return None
    return getattr(addr, "ipv4_mapped", None) or addr


def normalize_ip(raw: str | None) -> str:
    """parse_ip 的文字版，給紀錄與顯示用；不是 IP 就回空字串。"""
    return str(parse_ip(raw) or "")


def check_listen_host(host: str) -> str:
    ip = normalize_ip(host)
    if not ip:
        raise StartupRefused("LISTEN_HOST：必須明確指定單一 IP 位址")
    if ipaddress.ip_address(ip).is_unspecified:
        raise StartupRefused("LISTEN_HOST：不可監聽所有介面")
    return ip
