"""自檢：由主控板程式自己量、自己印到標準輸出。

每行一項，格式固定為「[自檢] 項目：結果」，不印位址、帳號、實體名稱、權杖。
"""
from __future__ import annotations

import json
import logging
import math
import os
import socket
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from app.adapters.base import HAAdapterError, ha_read_code
from app.deps import AppContext

# 每幾次輪詢讀一次全部狀態（輪詢間隔 5 秒）；HA 讀不讀得到一有變化就立刻讀
FULL_READ_EVERY = 6
# 通知檢查：失敗後與成功後各隔多久重查
NOTIFY_RETRY_SECONDS = 5 * 60
NOTIFY_RECHECK_SECONDS = 24 * 60 * 60

log = logging.getLogger("home_hub")


def say(line: str) -> None:
    print(line, flush=True)


def yes_no(ok: bool, code: str = "") -> str:
    return "是" if ok else f"否（{code}）" if code else "否"


def not_root() -> bool:
    return os.getuid() != 0 and os.geteuid() != 0


def folder_writable(folder: Path) -> bool:
    try:
        with tempfile.TemporaryFile(dir=folder):
            return True
    except OSError:
        return False


def tcp_listening() -> bool:
    """主控板程式自己有沒有在聽 TCP。逐一看自己開著的檔案代號，不看容器裡其他程式。"""
    for name in os.listdir("/dev/fd"):
        try:
            fd = int(name)
            if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                continue
            sock = socket.socket(fileno=os.dup(fd))
        except (OSError, ValueError):  # 列目錄用的代號看完就關了
            continue
        with sock:
            if sock.family in (socket.AF_INET, socket.AF_INET6) and sock.type == socket.SOCK_STREAM:
                if _is_listening(sock):
                    return True
    return False


def _is_listening(sock: socket.socket) -> bool:
    try:
        return bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
    except OSError:
        pass
    # macOS 不給查這個選項（只有本機開發會走到）：綁了埠、又沒有連到對方，就當作在聽
    try:
        sock.getpeername()
        return False
    except OSError:
        return sock.getsockname()[1] != 0


def tailscaled_report(path: Path | None) -> Mapping[str, object]:
    """入口程式量到的 {"not_root": bool, "env_clean": bool}；讀不到就是未知。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class HomeSnapshot:
    ha_code: str  # OK／HA_UNAVAILABLE／HA_AUTH_INVALID／HA_TOKEN_MISSING
    not_found: tuple[str, ...] = ()
    unavailable: tuple[str, ...] = ()


class SelfCheck:
    """啟動後印一次摘要；之後只有「HA 讀不讀得到」「找到哪幾台」或「通知 bot 有沒有效」變了才再印。

    tick 由鐵門輪詢呼叫，只決定要不要讀；讀 HA、查 Telegram、印出都在自己的執行緒，不拖慢輪詢。
    """

    def __init__(
        self,
        ctx: AppContext,
        out: Callable[[str], None] = say,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ctx = ctx
        self._out = out
        self._clock = clock
        self._last: HomeSnapshot | None = None
        self._notify_code = ""
        self._notify_due = -math.inf
        self._ticks = 0
        self._due = threading.Event()
        self._stopping = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """開始監聽之後才呼叫，「沒有 TCP 監聽」才量得準。"""
        self._due.set()
        self._thread = threading.Thread(target=self._run, name="selfcheck", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stopping = True
        self._due.set()
        if self._thread is not None:
            self._thread.join(10)

    def tick(self) -> None:
        self._ticks += 1
        readable = self._last is not None and self._last.ha_code == "OK"
        changed = self._ctx.adapter.ha_ok != readable
        if changed or self._ticks % FULL_READ_EVERY == 0 or self._clock() >= self._notify_due:
            self._due.set()

    def _run(self) -> None:
        while True:
            self._due.wait()
            self._due.clear()
            if self._stopping:
                return
            try:
                self.observe()
            except Exception as exc:
                log.error("自檢失敗：%s", type(exc).__name__)

    def observe(self) -> None:
        now = self._read()
        before, self._last = self._last, now
        notify_changed = self._check_notify()
        if (now != before or notify_changed) and not self._stopping:
            self._print(before, now)

    def _check_notify(self) -> bool:
        """時間到了才查；回傳結果有沒有變。"""
        if self._clock() < self._notify_due:
            return False
        before, self._notify_code = self._notify_code, self._ctx.notifier.check_setup()
        wait = NOTIFY_RECHECK_SECONDS if self._notify_code == "OK" else NOTIFY_RETRY_SECONDS
        self._notify_due = self._clock() + wait
        return self._notify_code != before

    def _read(self) -> HomeSnapshot:
        try:
            not_found, unavailable = self._ctx.adapter.missing_devices()
        except HAAdapterError as exc:
            return HomeSnapshot(ha_read_code(exc))
        return HomeSnapshot("OK", tuple(not_found), tuple(unavailable))

    def _database_writable(self) -> bool:
        try:
            self._ctx.db.set_setting("selfcheck_at", str(int(time.time())))
            return True
        except sqlite3.Error:
            return False

    def _print(self, before: HomeSnapshot | None, now: HomeSnapshot) -> None:
        settings = self._ctx.settings
        total = len(self._ctx.registry.devices)
        if now.ha_code == "OK":
            recovered = before is not None and before.ha_code != "OK"
            ha = "是（恢復）" if recovered else "是"
            found = f"找到 {total - len(now.not_found) - len(now.unavailable)}／{total} 台"
            missing, offline = "、".join(now.not_found) or "無", "、".join(now.unavailable) or "無"
        else:
            ha = f"否（讀不到，{now.ha_code}）"
            found = f"讀不到／{total} 台"
            missing = offline = "讀不到"

        if settings.tailscale_enabled:
            report = tailscaled_report(settings.tailscaled_report_path)
            words = {True: "是", False: "否"}
            ts_root, ts_env = (
                words[report[k]] if isinstance(report.get(k), bool) else "未知" for k in ("not_root", "env_clean")
            )
        else:
            ts_root = ts_env = "未啟用"

        for line in (
            f"摘要開始：{'啟動' if before is None else '狀態變化'}",
            f"HA 可讀：{ha}",
            f"設備：{found}",
            f"設備不存在：{missing}",
            f"設備暫時無法使用：{offline}",
            f"資料庫可寫：{yes_no(self._database_writable())}",
            f"沒有 TCP 監聽：{yes_no(not tcp_listening())}",
            f"主控板程式不是 root：{yes_no(not_root())}",
            f"tailscaled 不是 root：{ts_root}",
            f"tailscaled 環境沒有權杖：{ts_env}",
            f"通知 bot 有效（未試送）：{yes_no(self._notify_code == 'OK', self._notify_code)}",
            "摘要結束",
        ):
            self._out(f"[自檢] {line}")
