"""App 容器的入口：`python -m app.addon_entry`，以 root 執行。

以 root 做完交接才啟動兩個降權的程式，任一個結束就整個結束，不在裡面重開：
- tailscaled（只有 tailscale_enabled 開著、而且不是登記模式才啟動）：清空的環境，不含任何權杖。
- 主控板（app.serve）：設定從 /run 下只有它讀得到的檔案拿。
登入 Tailscale 與設定 Serve 在 app.tailnode，由 root 下指令（tailscale 只准 root 把 Serve 指向 Unix socket）；
這部分失敗只延後重試，不會結束 App。

改擁有者、切換使用者、啟動程序都經過 System，測試可以換掉它。
"""
from __future__ import annotations

import json
import os
import pwd
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO, Protocol

from app.config import BASE_DIR, OPTIONS_ENV, StartupRefused
from app.options import DB_ENV, SOCKET_ENV, TAILSCALED_REPORT_ENV, TOKEN_ENV, HubOptions, load_options
from app.site_config import SiteConfigError, parse_site_config
from app.tailnode import TailscaleNode

HUB_USER = "hub"
TAILSCALE_USER = "tailscale"
TOKEN_NAMES = (TOKEN_ENV, "HASSIO_TOKEN")
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
CHECK_ENV_FLAG = "--check-env"

STOP_GRACE_SECONDS = 8  # Supervisor 預設等 10 秒就強制結束


class EntryRefused(Exception):
    pass


@dataclass(frozen=True)
class Layout:
    options_file: Path = Path("/data/options.json")
    hub_data: Path = Path("/data/hub")
    tailscale_state: Path = Path("/data/tailscale")
    hub_run: Path = Path("/run/hub")  # 主控板的 socket；群組只含 tailscaled
    hub_handoff: Path = Path("/run/hub-handoff")  # 只有 root 能寫，主控板能讀
    tailscale_run: Path = Path("/run/tailscale")  # tailscaled 的控制 socket；主控板進不去
    code_dir: Path = BASE_DIR
    tailscale_bin: Path = Path("/usr/local/bin/tailscale")
    tailscaled_bin: Path = Path("/usr/local/bin/tailscaled")
    proc: Path = Path("/proc")

    @property
    def hub_socket(self) -> Path:
        return self.hub_run / "hub.sock"

    @property
    def tailscaled_socket(self) -> Path:
        return self.tailscale_run / "tailscaled.sock"


@dataclass(frozen=True)
class Account:
    uid: int
    gid: int


class Process(Protocol):
    pid: int
    stdout: IO[bytes] | None

    def poll(self) -> int | None: ...
    def wait(self, timeout: float | None = None) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


class System:
    """會用到 root 權限的三個動作。"""

    def account(self, name: str) -> Account:
        entry = pwd.getpwnam(name)
        if entry.pw_uid == 0 or entry.pw_gid == 0:
            raise EntryRefused(f"{name} 不可以是 root")
        return Account(entry.pw_uid, entry.pw_gid)

    def chown(self, path: Path, uid: int, gid: int) -> None:
        os.chown(path, uid, gid, follow_symlinks=False)

    def spawn(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        account: Account | None,
        stdout: int | None = None,
        stderr: int | None = None,
    ) -> Process:
        """account 是 None 就維持 root；env 就是程序拿到的全部環境變數，不會繼承。

        stdout、stderr 是 None 就直接進 App 日誌：只有自己寫的程式可以這樣。
        """
        drop = {"user": account.uid, "group": account.gid, "extra_groups": []} if account else {}
        return subprocess.Popen(
            list(argv), env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
            umask=0o077, **drop
        )


def say(line: str) -> None:
    print(f"[入口] {line}", flush=True)


def clean_env(home: Path) -> dict[str, str]:
    return {
        "PATH": SAFE_PATH,
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def hub_env(layout: Layout, source: Mapping[str, str], *, tailscale: bool) -> dict[str, str]:
    env = clean_env(layout.hub_data)
    env[OPTIONS_ENV] = str(layout.hub_handoff / "options.json")
    env[SOCKET_ENV] = str(layout.hub_socket)
    env[DB_ENV] = str(layout.hub_data / "hub.db")
    if source.get(TOKEN_ENV):
        env[TOKEN_ENV] = source[TOKEN_ENV]
    if tailscale:
        env[TAILSCALED_REPORT_ENV] = str(layout.hub_handoff / "tailscaled.json")
    return env


def tailscaled_argv(layout: Layout) -> list[str]:
    return [
        str(layout.tailscaled_bin),
        "--tun=userspace-networking",
        f"--statedir={layout.tailscale_state}",
        f"--socket={layout.tailscaled_socket}",
        "--no-logs-no-support",
    ]


def node_name(options: HubOptions) -> str:
    """設定有錯或沒填就回空字串：主控板會自己列出原因並拒絕啟動，這裡不重複說。"""
    try:
        return parse_site_config(options.site_config).node_name
    except SiteConfigError:
        return ""


def has_token(environ: bytes) -> bool:
    """/proc/<pid>/environ 的內容裡有沒有權杖的變數名稱。"""
    names = {item.split(b"=", 1)[0] for item in environ.split(b"\0")}
    return any(name.encode() in names for name in TOKEN_NAMES)


def check_env(pid: str, proc: Path = Path("/proc")) -> int:
    """以 tailscaled 的使用者執行（容器裡的 root 沒有權限看別人的環境）：0 乾淨、1 有權杖、2 讀不到。"""
    try:
        data = (proc / str(int(pid)) / "environ").read_bytes()
    except (OSError, ValueError):
        return 2
    if not data:
        return 2
    return 1 if has_token(data) else 0


def runs_as_root(pid: int, proc: Path) -> bool | None:
    """四種使用者編號有任何一個是 0 就算 root；讀不到回 None。"""
    try:
        for line in (proc / str(pid) / "status").read_text(encoding="utf-8").splitlines():
            if line.startswith("Uid:"):
                uids = [int(v) for v in line.split()[1:]]
                return 0 in uids if uids else None
    except (OSError, ValueError):
        pass
    return None


class Entry:
    def __init__(
        self,
        layout: Layout,
        system: System,
        environ: Mapping[str, str],
        *,
        tick: float = 0.2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._layout = layout
        self._system = system
        self._environ = environ
        self._tick = tick
        self._stop = False
        self._running: dict[str, Process] = {}
        self._clock = clock  # 只給 Tailscale 的重試與逾時用
        self._node: TailscaleNode | None = None

    def request_stop(self, *_: object) -> None:
        self._stop = True

    def run(self) -> int:
        try:
            self._start()
            return self._watch()
        finally:
            self._stop_all()

    # ---------- 交接 ----------

    def _own_dir(self, path: Path, uid: int, gid: int, mode: int) -> None:
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink():
            raise EntryRefused(f"{path} 不可以是連結")
        path.chmod(mode)
        self._system.chown(path, uid, gid)

    def _hand_over(self, name: str, data: object, reader: Account) -> None:
        path = self._layout.hub_handoff / name
        path.unlink(missing_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        self._system.chown(path, reader.uid, reader.gid)

    def _start(self) -> None:
        layout = self._layout
        options = load_options(layout.options_file)
        tailscale = options.tailscale_enabled and not options.register_mode
        hub, ts = self._system.account(HUB_USER), self._system.account(TAILSCALE_USER)
        if hub.uid == ts.uid or hub.gid == ts.gid:
            raise EntryRefused("兩個程式不可以共用使用者或群組")

        self._own_dir(layout.hub_data, hub.uid, hub.gid, 0o700)
        self._own_dir(layout.tailscale_state, ts.uid, ts.gid, 0o700)
        self._own_dir(layout.hub_run, hub.uid, ts.gid, 0o750)
        self._own_dir(layout.tailscale_run, ts.uid, ts.gid, 0o700)
        self._own_dir(layout.hub_handoff, 0, hub.gid, 0o750)
        self._hand_over("options.json", asdict(options), hub)

        if tailscale:
            layout.tailscaled_socket.unlink(missing_ok=True)
            proc = self._system.spawn(
                tailscaled_argv(layout),
                env=clean_env(layout.tailscale_state),
                cwd=layout.tailscale_state,
                account=ts,
                # 內容有帳號與位址，不進日誌；不接管線，免得沒人讀而卡住
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._running["tailscaled"] = proc
            self._hand_over("tailscaled.json", self._measure(proc.pid, ts), hub)
            if name := node_name(options):
                self._node = TailscaleNode(
                    cli=[str(layout.tailscale_bin), f"--socket={layout.tailscaled_socket}"],
                    node_name=name,
                    serve_target=f"unix:{layout.hub_socket}",
                    ready=layout.tailscaled_socket.exists,
                    spawn=self._spawn_cli,
                    say=say,
                    clock=self._clock,
                )

        # 主控板不等 Serve 設好：還沒登入 Tailscale 時，鐵門通知照樣要運作
        self._running["主控板"] = self._system.spawn(
            [sys.executable, "-m", "app.serve"],
            env=hub_env(layout, self._environ, tailscale=tailscale),
            cwd=layout.code_dir,
            account=hub,
        )

    def _spawn_cli(self, argv: Sequence[str], stderr: int) -> Process:
        return self._system.spawn(
            argv, env=clean_env(Path("/root")), cwd=Path("/"), account=None, stdout=subprocess.PIPE, stderr=stderr
        )

    def _measure(self, pid: int, ts: Account) -> dict[str, bool]:
        """量不到的項目不寫，主控板的摘要會標「未知」。"""
        report: dict[str, bool] = {}
        root = runs_as_root(pid, self._layout.proc)
        if root is not None:
            report["not_root"] = not root
        checker = self._system.spawn(
            [sys.executable, "-m", "app.addon_entry", CHECK_ENV_FLAG, str(pid)],
            env=clean_env(self._layout.tailscale_state),
            cwd=self._layout.code_dir,
            account=ts,
        )
        try:
            code = checker.wait(timeout=10)
        except subprocess.TimeoutExpired:
            checker.kill()
            checker.wait()
            return report
        if code in (0, 1):
            report["env_clean"] = code == 0
        return report

    # ---------- 監看 ----------

    def _watch(self) -> int:
        while not self._stop:
            for name, proc in self._running.items():
                code = proc.poll()
                if code is not None:
                    say(f"{name}結束了（代碼 {code}），整個 App 跟著結束")
                    return exit_code(code)
            if self._node is not None:
                self._node.tick()
            time.sleep(self._tick)
        return 0

    def _stop_all(self) -> None:
        cli = self._node.close() if self._node is not None else []  # 已強制結束，不佔用下面的等待時間
        procs = [p for p in self._running.values() if p.poll() is None]
        for p in procs:
            p.terminate()
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        for p in procs:
            try:
                p.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        for p in cli:
            p.wait()


def exit_code(code: int) -> int:
    """沒有人要求停止卻結束，一律回非零。"""
    return 128 - code if code < 0 else code or 1


def main(argv: Sequence[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) == 2 and args[0] == CHECK_ENV_FLAG:
        return check_env(args[1])
    if args:
        return 2
    if os.geteuid() != 0:
        say("拒絕啟動：入口必須以 root 執行，才能降權")
        return 2
    entry = Entry(Layout(), System(), os.environ)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, entry.request_stop)
    try:
        return entry.run()
    except (StartupRefused, EntryRefused) as exc:
        say(f"拒絕啟動：{exc}")
    except (OSError, KeyError, subprocess.SubprocessError) as exc:
        say(f"拒絕啟動：交接失敗（{type(exc).__name__}）")
    except Exception as exc:  # 例外文字與堆疊可能帶出選項內容，只印型別
        say(f"入口發生未預期的錯誤，整個 App 結束（{type(exc).__name__}）")
    return 2


if __name__ == "__main__":
    sys.exit(main())
