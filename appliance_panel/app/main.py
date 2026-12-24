from __future__ import annotations

import logging
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from app.config import SERVE_MODE, normalize_ip
from app.deps import AppContext, get_client_ip
from app.routes import admin, auth, devices, nova
from app.security import SlidingWindowRateLimiter, current_source_ip
from app.source import header_values, hostname, qualify_serve_source

STATIC_DIR = Path(__file__).resolve().parent / "static"

log = logging.getLogger("home_hub")


def is_cross_site_write(request: Request, host_header: str = "host") -> bool:
    """改變狀態的請求若由別的網站發起就回 True。沒有這兩種標頭的（非瀏覽器、舊瀏覽器）照舊放行。

    Origin 只比主機名稱，不比協定：前面有 Tailscale Serve 做 HTTPS 時，瀏覽器送的 Origin 是
    https，轉到這裡卻是 http，比協定會把自己的畫面擋掉。Serve 轉到 Unix socket 時會把 Host 改成
    localhost，所以正式模式改拿 X-Forwarded-Host 比（呼叫前已確認它等於設定的節點名稱）。
    同主機不同埠由 Sec-Fetch-Site: same-site 擋下。
    """
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return False
    sites = {v.strip().lower() for v in request.headers.getlist("sec-fetch-site")}
    if sites & {"cross-site", "same-site"}:
        return True
    host = hostname("//" + request.headers.get(host_header, ""))
    # Origin: null（沙箱頁面、本機檔案）沒有主機名稱，一樣算外站
    return any(not host or hostname(o.strip()) != host for o in request.headers.getlist("origin"))


def create_app(ctx: AppContext, *, background: bool = True) -> FastAPI:
    """把已建好的 context 包成 app。匯入本模組不會啟動任何東西；正式執行只走 `python -m app.serve`。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background:
            ctx.gate.start()
        try:
            yield
        finally:
            ctx.gate.stop()
            ctx.notifier.close()
            ctx.db.close()

    app = FastAPI(
        title="全屋家電主控板與白名單閘道",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.ctx = ctx
    serve_mode = ctx.settings.source_mode == SERVE_MODE
    blocked_audits = SlidingWindowRateLimiter(window_seconds=60, per_actor=5, global_limit=5)

    def audit_blocked_source() -> None:
        """被擋的請求也留稽核；有上限，免得有人一直打把資料庫灌大。"""
        if not blocked_audits.check_and_record("blocked").allowed:
            return
        try:
            ctx.db.write_audit(
                actor="blocked_source",
                role="anonymous",
                channel="web",
                device_id="-",
                action="web_access",
                params={},
                ok=False,
                code="WEB_SOURCE_FORBIDDEN",
            )
        except sqlite3.Error:
            log.error("來源被擋的稽核寫不進資料庫")

    # 這是最外層中介層：正式模式的來源不合格，任何路徑（首頁、靜態檔、/healthz、登出）都到不了
    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        source = None
        if serve_mode:
            headers = request.scope["headers"]
            source = qualify_serve_source(headers, ctx.settings)
            request.scope["hub_source"] = source
        current_source_ip.set(get_client_ip(request))
        path = request.url.path
        if serve_mode and source is None:
            seen = header_values(headers, "x-forwarded-for")
            current_source_ip.set(normalize_ip(seen[0]) if len(seen) == 1 else "")
            await run_in_threadpool(audit_blocked_source)
            response = JSONResponse(
                status_code=403,
                content={"ok": False, "code": "WEB_SOURCE_FORBIDDEN", "message": "此來源不允許使用主控板"},
            )
        elif not ctx.settings.nova_enabled and (path == "/api/nova" or path.startswith("/api/nova/")):
            response = JSONResponse(status_code=403, content={"ok": False, "code": "NOVA_DISABLED"})
        elif is_cross_site_write(request, "x-forwarded-host" if serve_mode else "host"):
            response = JSONResponse(
                status_code=403,
                content={"ok": False, "code": "CROSS_SITE_FORBIDDEN", "message": "不接受從其他網站發起的操作"},
            )
        else:
            response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        detail = exc.detail
        is_nova = request.url.path.startswith("/api/nova/")
        if isinstance(detail, dict):
            code = str(detail.get("code", "ERROR"))
            body = {"ok": False, "code": code}
            if not is_nova and "message" in detail:
                body["message"] = str(detail["message"])
                body.update(detail.get("extra") or {})
        else:
            body = {"ok": False, "code": "ERROR"}
            if not is_nova:
                body["message"] = "請求無法處理"
        return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        is_nova = request.url.path.startswith("/api/nova/")
        body = {"ok": False, "code": "INVALID_PARAMS"}
        if not is_nova:
            body["message"] = "請求參數格式錯誤或包含不允許的欄位"
        return JSONResponse(status_code=400, content=body)

    app.include_router(auth.router)
    app.include_router(devices.router)
    app.include_router(nova.router)
    app.include_router(admin.router)

    @app.get("/healthz")
    def healthz() -> dict:
        # ha_ok 只反映最近一次結果，這裡不會觸發 HA 請求
        return {"ok": True, "code": "OK", "ha_ok": ctx.adapter.ha_ok}

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def index():
        return FileResponse(str(STATIC_DIR / "index.html"))

    return app
