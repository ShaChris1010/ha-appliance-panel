"""把主控板接上 Tailscale：登入、設定 Serve、定時回報狀態。由入口程式（root）在監看迴圈裡推著走。

tailscale 的輸出含登入網址、帳號、節點名稱與裝置位址，一律由這裡攔下，日誌只有這裡寫死的句型；
唯一的例外是登入網址本身（沒有它就無法登入）。
任何一步失敗都只印代碼、延後重試，不會讓主控板或 tailscaled 結束。
tick 不會卡住：輸出由各自的執行緒讀，等待都用「下次再看」。
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Protocol

from app.source import hostname

READY_SECONDS = 30
UP_SECONDS = 15 * 60  # 等人登入；到了就重來一次，不影響還沒用掉的登入網址
SERVE_SECONDS = 60
STATUS_SECONDS = 20
RETRY_SECONDS = (60, 5 * 60, 15 * 60)  # 之後一直用最後一個
REPORT_SECONDS = 5 * 60
DRAIN_SECONDS = 2  # 程序結束後，最多再等這麼久把輸出讀完
NOT_STARTED = 1000  # 指令根本沒跑起來；真的結束代碼不會這麼大
UNREADABLE = object()  # 和 JSON 的 null（完全沒有設定）分開

MAX_LOGIN_URLS = 5
MAX_JSON_BYTES = 1 << 20
MAX_LINE_BYTES = 4096

LOGIN_URL_RE = re.compile(r"https://login\.tailscale\.com/a/[A-Za-z0-9_-]{1,64}")
ANY_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
STATES = frozenset(
    {"NoState", "InUseOtherUser", "NeedsLogin", "NeedsMachineAuth", "Stopped", "Starting", "Running"}
)

CODES_ZH = {
    "TS_NOT_READY": "tailscaled 還沒有準備好",
    "TS_UP_FAILED": "登入或連線設定沒有成功",
    "TS_UP_TIMEOUT": "一直沒有完成登入",
    "TS_SERVE_NOT_SET": "HTTPS 入口沒有設好，HTTPS 功能可能沒開",
    "TS_SERVE_UNKNOWN": "讀不到 HTTPS 入口的設定",
    "TS_CLI_UNAVAILABLE": "tailscale 指令無法執行",
    "TS_INTERNAL": "設定途中發生未預期的錯誤",
}


class CliProcess(Protocol):
    stdout: IO[bytes] | None

    def poll(self) -> int | None: ...
    def wait(self, timeout: float | None = None) -> int: ...
    def kill(self) -> None: ...


class UrlFilter:
    """從輸出裡只挑出登入網址；其他網址換成固定代碼，其餘內容丟棄。佔用的記憶體有上限。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._told: set[str] = set()
        self._lines: list[str] = []

    def new_attempt(self) -> None:
        with self._lock:
            self._told.clear()

    def _tell_once(self, line: str) -> None:
        if line not in self._told:
            self._told.add(line)
            self._lines.append(line)

    def feed(self, text: str) -> None:
        with self._lock:
            for url in ANY_URL_RE.findall(text):
                if not LOGIN_URL_RE.fullmatch(url):
                    self._tell_once("Tailscale：TS_NEEDS_ADMIN（可能需要到 Tailscale 後台核准裝置或開啟功能）")
                elif url in self._seen:
                    continue
                elif len(self._seen) >= MAX_LOGIN_URLS:
                    self._tell_once("Tailscale：TS_LOGIN_URL_LIMIT（登入網址已印滿，要新的請重新啟動 App）")
                else:
                    self._seen.add(url)
                    self._lines.append(f"請在手機打開這個網址登入：{url}")

    def take(self) -> list[str]:
        with self._lock:
            lines, self._lines = self._lines, []
        return lines


class _Reader:
    """在自己的執行緒讀到結束，程序才不會因為管線寫滿而卡住。keep 才留內容，超過上限的部分照讀但不留。"""

    def __init__(self, stream: IO[bytes] | None, *, keep: bool, feed: Callable[[str], None] | None) -> None:
        self._stream, self._keep, self._feed = stream, keep, feed
        self._data = bytearray()
        self._thread = threading.Thread(target=self._run, name="tailscale-output", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        if self._stream is None:
            return
        try:
            with self._stream:
                while line := self._stream.readline(MAX_LINE_BYTES):
                    if self._keep and len(self._data) <= MAX_JSON_BYTES:
                        self._data += line
                    if self._feed is not None:
                        self._feed(line.decode("utf-8", "replace"))
        except (OSError, ValueError):
            pass

    @property
    def done(self) -> bool:
        return not self._thread.is_alive()

    def json(self) -> Any:
        """讀不懂就回 UNREADABLE。"""
        if not self.done or len(self._data) > MAX_JSON_BYTES:
            return UNREADABLE
        try:
            return json.loads(bytes(self._data))
        except (ValueError, RecursionError):
            return UNREADABLE


@dataclass(frozen=True)
class CliResult:
    code: int | None  # None＝逾時
    data: Any = None


@dataclass(frozen=True)
class NodeStatus:
    state: str
    same_name: bool
    cert: bool
    serve: bool | None  # None＝讀不到
    warnings: int

    def line(self) -> str:
        serve = {True: "已設好", False: "沒設好", None: "讀不到"}[self.serve]
        return (
            f"Tailscale 狀態：{self.state}；節點名稱與設定相同：{'是' if self.same_name else '否'}；"
            f"憑證網域：{'有' if self.cert else '沒有'}；Serve：{serve}；健康警告：{self.warnings} 則"
        )


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def dns_name(status: Any) -> str:
    name = _dict(_dict(status).get("Self")).get("DNSName")
    return hostname("//" + name) if isinstance(name, str) else ""


def serve_is_set(config: Any, target: str, node: str) -> bool | None:
    """443 是不是真的用 HTTPS 接到主控板的 socket。node 是目前的節點名稱：改名後，舊名稱的設定不算數。"""
    if config is not None and not isinstance(config, dict):
        return None
    config = _dict(config)
    if _dict(_dict(config.get("TCP")).get("443")).get("HTTPS") is not True:
        return False
    for host, site in _dict(config.get("Web")).items():
        name, _, port = host.rpartition(":")
        if port == "443" and (not node or hostname("//" + name) == node):
            if _dict(_dict(_dict(site).get("Handlers")).get("/")).get("Proxy") == target:
                return True
    return False


Steps = Generator[None, None, Any]


class TailscaleNode:
    def __init__(
        self,
        *,
        cli: Sequence[str],
        node_name: str,
        serve_target: str,
        ready: Callable[[], bool],
        spawn: Callable[[Sequence[str], int], CliProcess],  # (指令, 錯誤輸出要接到哪)
        say: Callable[[str], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cli = list(cli)
        self._node_name = node_name
        self._target = serve_target
        self._ready = ready
        self._spawn = spawn
        self._say = say
        self._clock = clock
        self._urls = UrlFilter()
        self._running: list[CliProcess] = []
        self._report_now = False
        self._jobs: list[Steps] = [self._setup_loop(), self._report_loop()]

    def tick(self) -> None:
        for job in self._jobs:
            next(job, None)
        for line in self._urls.take():
            self._say(line)

    def close(self) -> list[CliProcess]:
        """要求停止時不等它們收尾；回傳還要收屍的程序。"""
        for proc in self._running:
            proc.kill()
        return list(self._running)

    # ---------- 指令 ----------

    def _run(self, args: Sequence[str], timeout: float, *, keep: bool = False) -> Steps:
        feed = None if keep else self._urls.feed
        try:
            # 要讀 JSON 的指令，錯誤輸出直接丟掉，免得混進去
            proc = self._spawn([*self._cli, *args], subprocess.DEVNULL if keep else subprocess.STDOUT)
        except OSError:
            return CliResult(NOT_STARTED)
        self._running.append(proc)
        try:
            reader = _Reader(proc.stdout, keep=keep, feed=feed)
            deadline = self._clock() + timeout
            timed_out = False
            while (code := proc.poll()) is None:
                if not timed_out and self._clock() >= deadline:
                    timed_out = True
                    proc.kill()
                yield
            deadline = self._clock() + DRAIN_SECONDS
            while not reader.done and self._clock() < deadline:
                yield
            return CliResult(None if timed_out else code, reader.json() if keep else None)
        finally:
            if proc.poll() is None:
                proc.kill()
            self._running.remove(proc)

    def _sleep(self, seconds: float, wake: Callable[[], bool] = lambda: False) -> Steps:
        until = self._clock() + seconds
        while self._clock() < until and not wake():
            yield

    # ---------- 登入與 Serve ----------

    def up_args(self) -> list[str]:
        return ["up", f"--hostname={self._node_name.split('.', 1)[0]}"]

    def serve_args(self) -> list[str]:
        return ["serve", "--bg", "--yes", "--https=443", self._target]

    def _setup_loop(self) -> Steps:
        failures = 0
        while True:
            self._urls.new_attempt()
            try:
                problem = yield from self._setup_once()
            except Exception:  # 例外文字可能帶出內容，只印代碼
                problem = "TS_INTERNAL"
            self._report_now = True
            if not problem:
                self._say("Tailscale 設定完成")
                return
            delay = RETRY_SECONDS[min(failures, len(RETRY_SECONDS) - 1)]
            failures += 1
            self._say(f"Tailscale：{problem}（{CODES_ZH[problem]}），{delay // 60} 分鐘後重試")
            yield from self._sleep(delay)

    def _setup_once(self) -> Steps:
        """回空字串表示設好了，否則回代碼。"""
        yield from self._sleep(READY_SECONDS, self._ready)
        if not self._ready():
            return "TS_NOT_READY"
        up: CliResult = yield from self._run(self.up_args(), UP_SECONDS)
        if up.code != 0:
            return {None: "TS_UP_TIMEOUT", NOT_STARTED: "TS_CLI_UNAVAILABLE"}.get(up.code, "TS_UP_FAILED")
        # 結束代碼不可信（沒設好也可能是 0），只看實際設定
        yield from self._run(self.serve_args(), SERVE_SECONDS)
        status: CliResult = yield from self._run(["status", "--json", "--peers=false"], STATUS_SECONDS, keep=True)
        serve = yield from self._serve_status(dns_name(status.data))
        return {True: "", False: "TS_SERVE_NOT_SET", None: "TS_SERVE_UNKNOWN"}[serve]

    def _serve_status(self, node: str) -> Steps:
        res: CliResult = yield from self._run(["serve", "status", "--json"], STATUS_SECONDS, keep=True)
        if res.code != 0:
            return None
        return serve_is_set(res.data, self._target, node)

    # ---------- 狀態回報 ----------

    def _report_loop(self) -> Steps:
        last = None
        while not self._ready():
            yield
        while True:
            self._report_now = False
            try:
                line = yield from self._read_status()
            except Exception:
                line = "Tailscale 狀態：TS_INTERNAL（讀取途中發生未預期的錯誤）"
            if line != last:
                self._say(line)
                last = line
            yield from self._sleep(REPORT_SECONDS, lambda: self._report_now)

    def _read_status(self) -> Steps:
        res: CliResult = yield from self._run(["status", "--json", "--peers=false"], STATUS_SECONDS, keep=True)
        if not isinstance(res.data, dict):
            return "Tailscale 狀態：TS_STATUS_UNREADABLE（讀不到）"
        name = dns_name(res.data)
        state = res.data.get("BackendState")
        status = NodeStatus(
            state=state if isinstance(state, str) and state in STATES else "其他",
            same_name=bool(name) and name == self._node_name,
            cert=bool(_list(res.data.get("CertDomains"))),
            serve=(yield from self._serve_status(name)),
            warnings=len(_list(res.data.get("Health"))),
        )
        return status.line()
