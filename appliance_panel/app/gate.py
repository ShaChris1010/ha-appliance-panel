from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.adapters.base import HAAdapter, HAAdapterError, HANotSentError, ha_read_code
from app.database import GATE_NOT_SENT, GATE_SENT_UNKNOWN, Database
from app.notifier import NotifyResult, TelegramNotifier
from app.whitelist import DeviceSpec

# 冷卻秒數只設在這裡；不可短於 HA 腳本自己的 60 秒
GATE_COOLDOWN_SECONDS = 65
# last_triggered 落在送出後這段時間內，才算是這次指令觸發的
GATE_CONFIRM_SECONDS = 15
GATE_POLL_SECONDS = 5
# last_triggered 比現在晚這麼多就是時鐘有問題，不採信（否則會蓋掉之後真正的動作）。
# HA 與主控板在同一台虛擬機、共用同一個時鐘，讀到時動作一定已經發生，正常差距是 0；
# 留 2 秒只為了容許對時微調。被擋下的不會遺失：時鐘追上後，下一次輪詢就會處理。
MAX_CLOCK_SKEW_SECONDS = 2
# 補發通知的間隔：第一次 60 秒，之後每次加倍，最長 1 小時一次，直到 Telegram 收下為止
NOTIFY_RETRY_SECONDS = 60
NOTIFY_RETRY_MAX_SECONDS = 3600
# 一次對帳最多補發幾則，避免久未連線後塞住其他通知
NOTIFY_BACKFILL_BATCH = 5

log = logging.getLogger("home_hub")

# 通知的代號：鐵門指令用指令編號；來源不明的動作用 ("external", 動作時間)
NoticeKey = int | tuple[str, float]

NOT_SENT_MESSAGES = {
    "GATE_REMOTE_DISABLED": "鐵門遠端控制目前是關的，沒有送出",
    "GATE_COOLDOWN": "鐵門冷卻中，沒有送出",
    "GATE_SCRIPT_UNAVAILABLE": "找不到鐵門腳本或無法使用，沒有送出",
    "HA_AUTH_INVALID": "HA 憑證失效，沒有送出",
    "HA_TOKEN_MISSING": "沒有讀到 HA 權杖，沒有送出",
    "HA_REJECTED": "Home Assistant 拒絕了指令，沒有送出",
    "UNAUTHORIZED": "請先登入，或此裝置已被撤銷，沒有送出",
}


@dataclass(frozen=True)
class GateOutcome:
    result: str  # NOT_SENT | SENT_UNKNOWN（TRIGGERED 只會由輪詢更新）
    code: str
    message: str
    command_id: int | None = None
    cooldown_remaining_sec: int = 0


class GateService:
    """鐵門唯一的送出口與動作證據輪詢。任何結果都不自動重試。"""

    def __init__(
        self,
        *,
        db: Database,
        adapter: HAAdapter,
        notifier: TelegramNotifier,
        spec: DeviceSpec | None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.adapter = adapter
        self.notifier = notifier
        self.spec = spec
        self._clock = clock
        self._evidence = "UNKNOWN"
        # 以下只在記憶體：資料庫寫不進去時，靠它們避免重複通知或把「沒送出」說成「已送出」
        self._mem = threading.Lock()
        self._inflight: set[str] = set()  # 正在送的（claim），對帳不得插手
        self._not_sent_ids: dict[int, str] = {}  # 確定沒送出、但還沒寫進資料庫
        self._queued: set[NoticeKey] = set()  # 通知已交給背景執行緒，還沒有結果
        self._delivered: set[NoticeKey] = set()  # Telegram 已收下
        self._retry: dict[NoticeKey, tuple[int, float]] = {}  # 已補發次數、下次可補發的時間
        self._external_notified_at: float | None = None
        self.on_poll: Callable[[], None] | None = None  # 每次輪詢後呼叫（自檢摘要用），不可卡住
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # 送出
    # ------------------------------------------------------------------
    def cooldown_remaining_sec(self) -> int:
        return math.ceil(
            self.db.gate_cooldown_remaining(now=self._clock(), cooldown=GATE_COOLDOWN_SECONDS)
        )

    def _not_sent(self, code: str, command_id: int | None = None) -> GateOutcome:
        return GateOutcome(
            result=GATE_NOT_SENT,
            code=code,
            message=NOT_SENT_MESSAGES.get(code, "連不上 Home Assistant，沒有送出"),
            command_id=command_id,
            cooldown_remaining_sec=self.cooldown_remaining_sec(),
        )

    def toggle(
        self, spec: DeviceSpec, *, actor: str, role: str, channel: str, session_id: int | None = None
    ) -> GateOutcome:
        """送一次。command_id 不是 None 的結果，稽核與通知都由這裡和 reconcile 負責。"""
        if channel == "web" and session_id is None:  # 網頁來的一定要能在交易內重查工作階段
            return self._not_sent("UNAUTHORIZED")
        # 先用便宜的檢查擋掉大多數；真正的把關是下面 gate_reserve 的同一個交易
        if not self.db.is_gate_remote_enabled():
            return self._not_sent("GATE_REMOTE_DISABLED")
        if self.cooldown_remaining_sec() > 0:
            return self._not_sent("GATE_COOLDOWN")
        try:
            script_state = self.adapter.gate_script_state(spec)
        except HAAdapterError as exc:
            # 這裡只是讀取失敗，指令還沒送
            return self._not_sent(ha_read_code(exc))
        if script_state == "running":
            return self._not_sent("GATE_COOLDOWN")
        if script_state != "idle":
            return self._not_sent("GATE_SCRIPT_UNAVAILABLE")

        claim = uuid.uuid4().hex
        with self._mem:
            self._inflight.add(claim)
        try:
            sent_at = self._clock()
            code, command_id = self.db.gate_reserve(
                actor=actor,
                role=role,
                channel=channel,
                now=sent_at,
                cooldown=GATE_COOLDOWN_SECONDS,
                session_id=session_id,
                device_id=spec.device_id,
                claim=claim,
            )
            if code != "OK":
                return self._not_sent(code)

            reason = ""
            try:
                self.adapter.gate_send(spec)
            except HANotSentError as exc:
                reason = exc.code or "HA_UNAVAILABLE"
            except Exception:  # 逾時、中斷、5xx、任何沒預料到的錯：都當成可能已送出
                pass
            result = GATE_NOT_SENT if reason else GATE_SENT_UNKNOWN
            saved = self._finalize(command_id, reason)
            # 稽核寫不進去也照樣通知；沒寫成的由 reconcile 補
            self._notify(
                command_id, actor=actor, role=role, channel=channel, result=result, sent_at=sent_at, log_first=saved
            )
        finally:
            with self._mem:
                self._inflight.discard(claim)
        if reason:
            return self._not_sent(reason, command_id)
        return GateOutcome(
            result=GATE_SENT_UNKNOWN,
            code="GATE_SENT_UNKNOWN",
            message="已送出、結果不明，請用攝影機確認",
            command_id=command_id,
            cooldown_remaining_sec=self.cooldown_remaining_sec(),
        )

    # ------------------------------------------------------------------
    # 稽核與通知：gate_reserve 已先記下「待稽核、待通知」，這裡負責做完並劃掉
    # ------------------------------------------------------------------
    def _finalize(self, command_id: int, not_sent_reason: str = "", *, backfill: bool = False) -> bool:
        if not_sent_reason:
            with self._mem:
                self._not_sent_ids[command_id] = not_sent_reason
        try:
            self.db.gate_finalize(command_id, not_sent_reason=not_sent_reason, backfill=backfill)
        except sqlite3.Error as exc:
            log.error("鐵門稽核寫不進資料庫，之後會補：%s", type(exc).__name__)
            return False
        with self._mem:
            self._not_sent_ids.pop(command_id, None)
        return True

    def _notify(self, command_id: int, *, result: str, sent_at: float, backfill: bool = False, **who: Any) -> None:
        self._enqueue(
            command_id,
            lambda on_result: self.notifier.notify_gate_command(
                result=result, sent_at=sent_at, backfill=backfill, on_result=on_result, **who
            ),
            retry=result != GATE_NOT_SENT and not backfill,
        )

    def _notify_external(self, triggered_at: float, *, backfill: bool = False, log_first: bool = True) -> None:
        self._enqueue(
            ("external", triggered_at),
            lambda on_result: self.notifier.notify_gate_external_trigger(
                triggered_at, backfill=backfill, log_first=log_first, on_result=on_result
            ),
            retry=not backfill,
        )

    def _enqueue(
        self, key: NoticeKey, send: Callable[[Callable[[NotifyResult], None]], None], *, retry: bool
    ) -> None:
        """retry：第一次就失敗時排定補發；補發本身在送之前就已排好下一次。"""

        def on_result(res: NotifyResult) -> None:
            # 模擬模式沒有可以補送的對象，不重試
            done = res.delivered or res.error_code == "MOCK_NOT_SENT"
            with self._mem:
                self._queued.discard(key)
                if done:
                    self._delivered.add(key)
            if done:
                self._save_notify(key, pending=False)
            elif retry:
                self._schedule_retry(key, attempts=1)

        with self._mem:
            self._queued.add(key)
        try:
            send(on_result)
        except Exception as exc:
            with self._mem:
                self._queued.discard(key)
            log.error("鐵門通知排不進去，之後會補：%s", type(exc).__name__)

    def _save_notify(self, key: NoticeKey, **values: Any) -> bool:
        try:
            if isinstance(key, tuple):
                self.db.gate_set_external_notify(key[1], **values)
            else:
                self.db.gate_set_notify(key, **values)
            return True
        except sqlite3.Error as exc:
            log.error("鐵門通知狀態寫不進資料庫：%s", type(exc).__name__)
            return False

    def _schedule_retry(self, key: NoticeKey, *, attempts: int) -> bool:
        delay = min(NOTIFY_RETRY_SECONDS * 2 ** min(attempts - 1, 10), NOTIFY_RETRY_MAX_SECONDS)
        next_at = self._clock() + delay
        with self._mem:
            self._retry[key] = (attempts, next_at)
        return self._save_notify(key, pending=True, attempts=attempts, next_at=next_at)

    def reconcile(self) -> None:
        """對帳：補上當掉、寫不進資料庫或 Telegram 失敗而缺的稽核與通知。只補紀錄，絕不送鐵門指令。"""
        with self._mem:
            not_sent = dict(self._not_sent_ids)
        for command_id, reason in not_sent.items():
            self._finalize(command_id, reason, backfill=True)

        budget = NOTIFY_BACKFILL_BATCH
        with self._mem:
            sending = set(self._inflight)
        for row in self.db.gate_unfinished():
            command_id = row["id"]
            with self._mem:
                if row["claim"] and (row["claim"] in sending or row["claim"] in self._inflight):
                    continue
                if command_id in self._not_sent_ids:
                    continue
                queued, delivered = command_id in self._queued, command_id in self._delivered
                attempts, next_at = self._retry.get(command_id, (row["notify_attempts"], row["notify_next_at"]))
            if not row["audited"]:
                self._finalize(command_id, backfill=True)
            if not row["notify_pending"] or row["result"] == GATE_NOT_SENT or queued:
                continue
            if delivered:  # 已經收到了，只是當時沒寫進資料庫
                self._save_notify(command_id, pending=False)
                continue
            # 超過最長間隔的等待只可能是時鐘被調過，不理它
            if budget <= 0 or 0 < next_at - self._clock() <= NOTIFY_RETRY_MAX_SECONDS:
                continue
            # 上面那份清單可能已經舊了（指令剛好在這之間送完）：以現在的紀錄為準
            row = next((r for r in self.db.gate_unfinished() if r["id"] == command_id), None)
            if row is None or not row["notify_pending"]:
                continue
            budget -= 1
            # 先記下次時間再送：就算反覆當掉重啟，也不會每次啟動都補發
            saved = self._schedule_retry(command_id, attempts=attempts + 1)
            self._notify(
                command_id,
                actor=row["actor"],
                role=row["role"],
                channel=row["channel"],
                result=row["result"],
                sent_at=row["sent_at"],
                backfill=True,
                log_first=saved,
            )

        for row in self.db.gate_external_unfinished():
            triggered_at = row["triggered_at"]
            key = ("external", triggered_at)
            with self._mem:
                queued, delivered = key in self._queued, key in self._delivered
                attempts, next_at = self._retry.get(key, (row["notify_attempts"], row["notify_next_at"]))
            if delivered:
                self._save_notify(key, pending=False)
                continue
            if queued or budget <= 0 or 0 < next_at - self._clock() <= NOTIFY_RETRY_MAX_SECONDS:
                continue
            budget -= 1
            saved = self._schedule_retry(key, attempts=attempts + 1)
            self._notify_external(triggered_at, backfill=True, log_first=saved)

    # ------------------------------------------------------------------
    # 給 /api/state 的鐵門欄位（不含、也不推測門的位置）
    # ------------------------------------------------------------------
    def public_state(self, script_state: str | None) -> dict[str, Any]:
        """script_state 為 None 代表 HA 讀不到。"""
        now = self._clock()
        cooldown = self.cooldown_remaining_sec()
        if not self.db.is_gate_remote_enabled():
            availability = "DISABLED"
        elif cooldown > 0 or script_state == "running":
            availability = "COOLDOWN"
        elif script_state == "idle":
            availability = "READY"
        else:
            availability = "UNAVAILABLE"

        last = self.db.gate_last_command()
        last_out = None
        if last is not None:
            wait = 0
            # 時鐘往回調過時，等待與經過時間改從發現那刻起算，畫面才不會一直停在「等候中」
            since = last["sent_at"]
            if since > now and last["cooldown_anchor"] is not None:
                since = last["cooldown_anchor"]
            if last["result"] == GATE_SENT_UNKNOWN:
                left = math.ceil(since + GATE_CONFIRM_SECONDS - now)
                wait = min(GATE_CONFIRM_SECONDS, max(0, left))
            last_out = {
                "command_id": last["id"],
                "result": last["result"],
                "sent_at": datetime.fromtimestamp(last["sent_at"], timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "age_sec": max(0, int(now - since)),
                "confirm_remaining_sec": wait,
            }
        return {
            "status": "not_tracked",
            "availability": availability,
            "cooldown_remaining_sec": cooldown,
            "evidence": self._evidence,
            "last_command": last_out,
        }

    # ------------------------------------------------------------------
    # 動作證據輪詢
    # 抓不到的：HA 離線期間、牆上按鈕與遙控器、短脈衝漏報、剛好落在自己送出後 15 秒內的外部觸發、
    # 自己送出前一個輪詢間隔（5 秒）內的外部觸發（HA 只留最後一次 last_triggered，前一次被自己的蓋掉）、
    # 時鐘往回調之後、還沒追上「上次處理的動作時間」以前的外部觸發。
    # 比對用 HA 的 last_triggered 與本機送出時間，前提是兩邊共用同一個時鐘（同一台虛擬機）。
    # ------------------------------------------------------------------
    def poll_once(self) -> None:
        # 對帳與冷卻檢查不能因為 HA 讀不到就不做，反過來也一樣
        try:
            self.reconcile()
            self.cooldown_remaining_sec()  # 沒人開頁面時也能盡早發現時鐘往回調
        except Exception as exc:
            log.error("鐵門對帳失敗：%s", type(exc).__name__)
        if self.spec is None:
            try:
                self.adapter.ping()
            except HAAdapterError:
                pass
            return
        try:
            triggered_at = self.adapter.gate_last_triggered(self.spec)
        except HAAdapterError:
            self._evidence = "UNAVAILABLE"
            return
        if triggered_at > self._clock() + MAX_CLOCK_SKEW_SECONDS:
            self._evidence = "UNAVAILABLE"
            return
        self._evidence = "OK"

        last = self.db.gate_last_processed_trigger()
        if last is not None and triggered_at <= last:
            return
        own = self.db.gate_find_trigger_command(triggered_at, GATE_CONFIRM_SECONDS)
        code = None
        if own is not None:
            code = "GATE_TRIGGERED"
        elif last is not None:
            code = "GATE_EXTERNAL_TRIGGER"
            if triggered_at != self._external_notified_at:  # 資料庫寫不進去時，不要每 5 秒重發同一次
                self._external_notified_at = triggered_at
                self._notify_external(triggered_at)
        # 最後才更新：中途當掉寧可重複通知，不要漏
        self.db.gate_record_trigger(
            triggered_at,
            command_id=own,
            device_id=self.spec.device_id,
            audit_code=code,
            external=code == "GATE_EXTERNAL_TRIGGER",
        )

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="gate-poller", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # 輪詢不能因為單次錯誤就停掉
                self._evidence = "UNAVAILABLE"
                log.error("鐵門輪詢失敗：%s", type(exc).__name__)
            try:
                if self.on_poll is not None:
                    self.on_poll()
            except Exception as exc:
                log.error("自檢排程失敗：%s", type(exc).__name__)
            self._stop.wait(GATE_POLL_SECONDS)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(10)
