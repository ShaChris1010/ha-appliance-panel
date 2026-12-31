from __future__ import annotations

import hashlib
import logging
import queue
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

import httpx

from app.database import (
    GATE_NOT_SENT,
    GATE_SENT_UNKNOWN,
    GATE_TRIGGERED,
    Database,
    taipei_now_str,
    taipei_str,
)

LINK_PATTERN = re.compile(r"(https?://|tg://|www\.)", re.IGNORECASE)

ROLE_ZH = {
    "owner": "站主",
    "family": "家人",
    "nova": "Nova",
}

CHANNEL_ZH = {
    "web": "主控網頁",
    "private_link": "私有內線",
    "system": "系統",
}

GATE_RESULT_ZH = {
    GATE_SENT_UNKNOWN: "已送出、結果不明，請用攝影機確認",
    GATE_NOT_SENT: "沒有送出",
}

# 補發時當初的程式可能中途就停了，只能說「可能已送出」
GATE_BACKFILL_ZH = {
    GATE_SENT_UNKNOWN: "可能已送出、結果不明，請用攝影機確認",
    GATE_TRIGGERED: "已送出，繼電器有動作，請用攝影機確認",
}

log = logging.getLogger("home_hub")

TESTED_SETUP_KEY = "notify_tested_setup"  # 上次測試成功的通知設定（雜湊）

# Telegram 會把純文字裡的網域、@帳號、#標籤、/指令、email、卡號自動變成可點的東西（含全形寫法）
_DANGER = {".": "·", "/": " ", "\\": " ", "@": " ", "#": " ", "$": " "}
_LONG_DIGITS = re.compile(r"\d(?:[ -]*\d){12,}")
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_+\-]{24,}")


def quiet_http_loggers() -> None:
    """httpx 的 INFO 記錄會印出完整網址（含 Telegram 權杖），一律壓到 WARNING。"""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def strip_links(text: str) -> str:
    """通知必須是純文字：去掉連結，並拆掉會被 Telegram 自動變成連結的寫法。"""
    out: list[str] = []
    for ch in LINK_PATTERN.sub("[連結已移除]", text):
        if unicodedata.category(ch) == "Cf":  # 看不見的格式字元
            continue
        norm = unicodedata.normalize("NFKC", ch)
        if norm in _DANGER:
            out.append(_DANGER[norm])
        elif norm.isascii() and norm.isalnum():
            out.append(norm)
        else:
            out.append(ch)
    cleaned = _LONG_DIGITS.sub("[數字已移除]", "".join(out))
    return _LONG_TOKEN.sub(lambda m: " ".join(re.findall(".{1,20}", m.group())), cleaned)


def _safe_field(raw: str) -> str:
    """帳號、裝置名稱等可由人輸入的欄位：只留中文、英數與空白，再去掉像電話的長數字。"""
    kept = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9 ]", " ", unicodedata.normalize("NFKC", raw))
    kept = re.sub(r"\d(?: *\d){6,}", " ", kept)
    return re.sub(r" +", " ", kept).strip()[:32] or "未具名"


@dataclass(frozen=True)
class NotifyResult:
    delivered: bool
    attempts: int
    error_code: str
    text: str


class TelegramNotifier:
    """Dedicated Telegram alert bot notifier (plain text only, retry on failure, logged to DB)."""

    def __init__(
        self,
        *,
        db: Database,
        mode: str = "mock",
        bot_token: str = "",
        chat_id: str = "",
        max_retries: int = 3,
        retry_backoff: float = 0.2,
        http_post: Callable[..., httpx.Response] | None = None,
    ) -> None:
        self.db = db
        self.mode = mode.lower()
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.max_retries = max(1, max_retries)
        self.retry_backoff = retry_backoff
        self._http_post = http_post
        self._queue: queue.Queue[tuple[int | None, str, str, Callable[[NotifyResult], None] | None] | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._worker_lock = threading.Lock()
        quiet_http_loggers()

    # -- 傳送 ------------------------------------------------------------
    def _post(self, method: str, payload: dict[str, object]) -> httpx.Response:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        return (self._http_post or httpx.post)(url, json=payload, timeout=5.0)

    def _deliver(self, safe_text: str, max_attempts: int | None = None) -> NotifyResult:
        if self.mode != "live":
            # 模擬模式沒有真的送出，不得記成已送達
            return NotifyResult(delivered=False, attempts=0, error_code="MOCK_NOT_SENT", text=safe_text)
        if not self.bot_token or not self.chat_id:
            return NotifyResult(
                delivered=False, attempts=0, error_code="TELEGRAM_NOT_CONFIGURED", text=safe_text
            )

        payload = {"chat_id": self.chat_id, "text": safe_text, "disable_web_page_preview": True}
        last_error = "TELEGRAM_SEND_FAILED"
        max_attempts = max_attempts or self.max_retries
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self._post("sendMessage", payload)
                if 200 <= resp.status_code < 300:
                    return NotifyResult(delivered=True, attempts=attempt, error_code="OK", text=safe_text)
                last_error = f"TELEGRAM_HTTP_{resp.status_code}"
            except Exception:  # 例外文字可能含權杖網址，不記錄
                last_error = "TELEGRAM_NETWORK_ERROR"
            if attempt < max_attempts and self.retry_backoff > 0:
                time.sleep(self.retry_backoff * attempt)
        return NotifyResult(
            delivered=False, attempts=max_attempts, error_code=last_error, text=safe_text
        )

    def check_setup(self) -> str:
        """通知設定是否有效，回 OK 或錯誤代碼。平常只查 bot（getMe），不送訊息；

        權杖或聊天代號和上次測過的不同，才送一則測試訊息，送到了才記下來。
        """
        if self.mode != "live":
            return "NOTIFY_MOCK"
        if not self.bot_token or not self.chat_id:
            return "TELEGRAM_NOT_CONFIGURED"
        try:
            status = self._post("getMe", {}).status_code
        except Exception:  # 例外文字可能含權杖網址，不記錄
            return "TELEGRAM_NETWORK_ERROR"
        if not 200 <= status < 300:
            return f"TELEGRAM_HTTP_{status}"
        fingerprint = hashlib.sha256(f"{self.bot_token}\n{self.chat_id}".encode("utf-8")).hexdigest()
        try:
            if self.db.get_setting(TESTED_SETUP_KEY) == fingerprint:
                return "OK"
            res = self.send_plain(
                "notify_test", f"【居家主控板】通知設定測試，收到這則代表通知送得到。時間：{taipei_now_str()}。"
            )
            if not res.delivered:
                return res.error_code
            self.db.set_setting(TESTED_SETUP_KEY, fingerprint)
        except sqlite3.Error:
            log.error("通知設定測試的紀錄寫不進資料庫")
        return "OK"

    def send_plain(self, event_type: str, text: str) -> NotifyResult:
        """同步送出並記錄結果。"""
        res = self._deliver(strip_links(text).strip())
        self._log_result(None, event_type, res)
        return res

    def send_confirmed(self, event_type: str, text: str, *, limit_seconds: float) -> NotifyResult:
        """只送一次，最多等 limit_seconds；期限內沒確認送達就算沒送達，之後才送到也不會改變結果。

        httpx 的 timeout 是分階段計時，加起來可能更久，所以在另一個執行緒送、由這裡計總時間。
        """
        safe_text = strip_links(text).strip()
        box: queue.Queue[NotifyResult] = queue.Queue()
        threading.Thread(
            target=lambda: box.put(self._deliver(safe_text, 1)), name="telegram-confirmed", daemon=True
        ).start()
        try:
            res = box.get(timeout=limit_seconds)
        except queue.Empty:
            res = NotifyResult(delivered=False, attempts=1, error_code="TELEGRAM_TIMEOUT", text=safe_text)
        self._log_result(None, event_type, res)
        return res

    def _log_result(self, log_id: int | None, event_type: str, res: NotifyResult) -> None:
        """寫不進資料庫只記日誌：通知本身已經送過了。"""
        try:
            if log_id is None:
                self.db.write_notification_log(
                    event_type=event_type,
                    text=res.text,
                    delivered=res.delivered,
                    attempts=res.attempts,
                    error_code=res.error_code,
                )
            else:
                self.db.update_notification_log(
                    log_id, delivered=res.delivered, attempts=res.attempts, error_code=res.error_code
                )
        except sqlite3.Error:
            log.error("通知結果寫不進資料庫（不含內容）")

    def enqueue(
        self,
        event_type: str,
        text: str,
        *,
        log_first: bool = True,
        on_result: Callable[[NotifyResult], None] | None = None,
    ) -> None:
        """先記一筆 PENDING 再交給背景執行緒送，不讓呼叫端等 Telegram。

        紀錄寫不進資料庫也照送。log_first=False：呼叫端已知資料庫有問題，不先等它，送完再試著記。
        on_result 在背景執行緒呼叫，一定會呼叫一次。
        """
        safe_text = strip_links(text).strip()
        log_id: int | None = None
        if log_first:
            try:
                log_id = self.db.write_notification_log(
                    event_type=event_type, text=safe_text, delivered=False, attempts=0, error_code="PENDING"
                )
            except sqlite3.Error:
                log.error("通知紀錄寫不進資料庫，仍照常送出（不含內容）")
        with self._worker_lock:
            if self._worker is None:
                self._worker = threading.Thread(target=self._run, name="telegram-notifier", daemon=True)
                self._worker.start()
        self._queue.put((log_id, event_type, safe_text, on_result))

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                log_id, event_type, text, on_result = item
                res = self._deliver(text)
                try:
                    if on_result is not None:
                        on_result(res)
                finally:
                    self._log_result(log_id, event_type, res)
            except Exception:
                log.error("通知背景工作失敗（不含內容）")
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 5.0) -> bool:
        """等背景佇列送完；逾時回 False。"""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.005)
        return True

    def close(self, timeout: float = 5.0) -> None:
        with self._worker_lock:
            worker, self._worker = self._worker, None
        if worker is not None:
            self._queue.put(None)
            worker.join(timeout)

    def status(self) -> dict[str, object]:
        """給主控板：模式、近 24 小時失敗筆數、最近一次失敗。"""
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        failed, last = self.db.notification_failures(since_iso=since.strftime("%Y-%m-%dT%H:%M:%SZ"))
        if self.mode != "live":
            code = "NOTIFY_MOCK"
        else:
            code = "NOTIFY_FAILED" if failed else "OK"
        return {"code": code, "failed_24h": failed, "last_failure": last}

    # -- 訊息 ------------------------------------------------------------
    def notify_gate_command(
        self,
        *,
        actor: str,
        role: str,
        channel: str,
        result: str,
        sent_at: float,
        backfill: bool = False,
        log_first: bool = True,
        on_result: Callable[[NotifyResult], None] | None = None,
    ) -> None:
        """backfill：當時沒通知成功、之後才補的，要寫明是補發與原本的時間。"""
        if backfill:
            head = f"【居家鐵門通知（補發）】先前的鐵門切換指令{GATE_BACKFILL_ZH[result]}。"
            when = f"原本時間：{taipei_str(sent_at)}。這是補發，不是新的動作，可能和之前收到的重複。"
        else:
            head = f"【居家鐵門通知】鐵門切換指令{GATE_RESULT_ZH[result]}。"
            when = f"時間：{taipei_str(sent_at)}。"
        self.enqueue(
            "gate_action",
            f"{head}操作者：{_safe_field(actor)}（身分：{ROLE_ZH.get(role, '未知')}），"
            f"路徑：{CHANNEL_ZH.get(channel, '未知')}，{when}",
            log_first=log_first,
            on_result=on_result,
        )

    def notify_gate_external_trigger(
        self,
        triggered_at: float,
        *,
        backfill: bool = False,
        log_first: bool = True,
        on_result: Callable[[NotifyResult], None] | None = None,
    ) -> None:
        head, tail = "【居家鐵門提醒】", ""
        if backfill:
            head = "【居家鐵門提醒（補發）】"
            tail = "這是補發，不是新的動作，可能和之前收到的重複。"
        self.enqueue(
            "gate_external",
            f"{head}鐵門繼電器在 {taipei_str(triggered_at)} 動作過，不是主控板剛送出的指令。"
            f"來源不明，可能是稍早送出的指令晚到，或有人用其他方式操作。請用攝影機確認。{tail}",
            log_first=log_first,
            on_result=on_result,
        )

    def confirm_gate_remote_opening(
        self, *, actor: str, role: str, device_label: str, limit_seconds: float
    ) -> NotifyResult:
        return self.send_confirmed(
            "gate_remote_opening",
            f"【居家鐵門提醒】鐵門遠端總開關即將開啟。操作者：{_safe_field(actor)}（身分：{ROLE_ZH.get(role, '未知')}），"
            f"裝置「{_safe_field(device_label)}」，時間：{taipei_now_str()}。"
            "若非本人操作請立即於管理頁關閉總開關並撤銷裝置。",
            limit_seconds=limit_seconds,
        )

    def notify_new_device_login(self, *, username: str, role: str, device_label: str) -> None:
        self.enqueue(
            "new_device_login",
            f"【居家帳號登入通知】帳號 {_safe_field(username)}（{ROLE_ZH.get(role, '未知')}）"
            f"於裝置「{_safe_field(device_label)}」登入主控網頁，時間：{taipei_now_str()}。"
            "若非本人操作請立即於管理頁撤銷裝置。",
        )
