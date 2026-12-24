"""離線檢查 site_config：`python -m app.check_site_config <檔案>`

和啟動守衛用同一段程式。只說哪一欄錯，不印內容；不連線、不寫檔。格式正確回 0，有錯回 1。
"""
from __future__ import annotations

import sys
from pathlib import Path

from app.config import tailscale_problems
from app.options import serve_settings
from app.site_config import SiteConfigError, parse_site_config


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("用法：python -m app.check_site_config <檔案>", file=sys.stderr)
        return 2
    try:
        site = parse_site_config(Path(args[0]).read_text(encoding="utf-8"))
    except SiteConfigError as exc:
        for problem in exc.problems:
            print(f"錯誤：{problem}")
        return 1
    except (OSError, UnicodeDecodeError):
        print("錯誤：檔案讀不到或不是 UTF-8 文字")
        return 1
    print("site_config 格式正確")
    for problem in tailscale_problems(serve_settings(site)):
        print(f"開啟 tailscale_enabled 前要先補：{problem}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
