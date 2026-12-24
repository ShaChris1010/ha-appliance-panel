"""唯一的啟動入口：`python -m app.serve`（正式、登記與展示模式都走這裡）。

- 環境變數 HUB_OPTIONS_FILE 有設定＝正式模式：只聽 Unix socket，設定只從那個選項檔來。
  選項 register_mode 開著時改跑登記模式，不開任何監聽。
- 沒有設定＝展示模式（DEMO_MODE=1），聽指定的單一位址。

設定、設備表、資料庫任何一項不安全就印出理由並以代碼 2 結束，不會開始監聽。
"""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from typing import Any

import uvicorn

from app.config import OPTIONS_ENV, SERVE_MODE, Settings, StartupRefused, check_listen_host
from app.deps import build_context
from app.main import create_app
from app.options import load_options, settings_from_options
from app.register import run_register
from app.selfcheck import SelfCheck


class HubServer(uvicorn.Server):
    """開始監聽之後才啟動自檢；關閉時先停自檢，再關資料庫。"""

    selfcheck: SelfCheck | None = None

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.started and self.selfcheck is not None:
            self.selfcheck.start()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        if self.selfcheck is not None:
            self.selfcheck.close()
        await super().shutdown(sockets)


def build_server(settings: Settings) -> uvicorn.Server:
    serve_mode = settings.source_mode == SERVE_MODE
    listen: dict[str, Any]
    if serve_mode:
        # 只聽 Unix socket，沒有任何 TCP 埠；存取紀錄每 5 秒一筆會蓋掉自檢摘要，操作另有稽核
        listen = {"uds": str(settings.socket_path), "ws": "none", "access_log": False}
    else:
        listen = {"host": check_listen_host(settings.listen_host), "port": settings.listen_port}
    ctx = build_context(settings)
    server = HubServer(
        uvicorn.Config(
            create_app(ctx),
            workers=1,
            proxy_headers=False,  # 不讓 uvicorn 採信 X-Forwarded-*；正式模式由 app.source 判斷
            forwarded_allow_ips=[],
            server_header=False,
            timeout_graceful_shutdown=10,
            **listen,
        )
    )
    if serve_mode:
        server.selfcheck = SelfCheck(ctx)
        ctx.gate.on_poll = server.selfcheck.tick
    return server


def main() -> int:
    try:
        if OPTIONS_ENV in os.environ:
            options = load_options(Path(os.environ[OPTIONS_ENV]))
            if options.register_mode:
                return run_register()
            settings = settings_from_options(options)
        else:
            settings = Settings.from_env()
        server = build_server(settings)
    except StartupRefused as exc:
        print(f"拒絕啟動：{exc}", file=sys.stderr)
        return 2
    server.run()
    return 0 if server.started else 1


if __name__ == "__main__":
    sys.exit(main())
