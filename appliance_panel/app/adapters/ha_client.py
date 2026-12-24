from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote

import httpx

from app.adapters.base import HANotSentError, HAResultUnknownError

CONNECT_TIMEOUT = 3.0
SLOT_WAIT_SECONDS = 5.0


class HAClient:
    """所有對 HA 的請求都走這裡。

    - 第一次回 401／403 就鎖住，之後一律不再送出，直到程式重新啟動。
    - 還沒成功過之前一次只放一個請求；成功後一般 2 個、鐵門 1 個。
      權杖失效的瞬間最多只有這幾個在途請求會失敗，不會把自己送進 HA 封鎖名單。
    - 不重試、不跟隨轉址、不走環境變數裡的代理。
    """

    def __init__(self, base_url: str, token: str, transport: httpx.BaseTransport | None = None) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._transport = transport
        self._auth_failed = threading.Event()
        self._verified = False
        self._probe = threading.Lock()
        self._general_slots = threading.BoundedSemaphore(2)
        self._gate_slot = threading.BoundedSemaphore(1)
        self.last_ok = False

    def _check_auth_latch(self) -> None:
        if not self._token:
            raise HANotSentError("HA_TOKEN_MISSING", "沒有讀到 HA 權杖，沒有送出")
        if self._auth_failed.is_set():
            raise HANotSentError("HA_AUTH_INVALID", "HA 憑證失效，已停止所有家電連線，需更新憑證並重新啟動")

    @contextmanager
    def _slot(self, gate: bool) -> Iterator[None]:
        busy = HANotSentError("HA_UNAVAILABLE", "Home Assistant 忙碌中，沒有送出")
        slot = self._gate_slot if gate else self._general_slots
        self._check_auth_latch()
        if not slot.acquire(timeout=SLOT_WAIT_SECONDS):
            raise busy
        try:
            if self._verified:
                self._check_auth_latch()
                yield
                return
            if not self._probe.acquire(timeout=SLOT_WAIT_SECONDS):
                raise busy
            try:
                self._check_auth_latch()
                yield
            finally:
                self._probe.release()
        finally:
            slot.release()

    def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        timeout: float = 8.0,
        gate: bool = False,
    ) -> httpx.Response:
        """回傳 401／403 以外的任何回應；連線問題轉成「沒送出」或「結果不明」。"""
        with self._slot(gate):
            try:
                with httpx.Client(
                    transport=self._transport,
                    timeout=httpx.Timeout(timeout, connect=CONNECT_TIMEOUT),
                    trust_env=False,
                    follow_redirects=False,
                ) as client:
                    resp = client.request(
                        method,
                        self._base_url + path,
                        headers={"Authorization": f"Bearer {self._token}"},
                        json=json,
                    )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                self.last_ok = False
                raise HANotSentError("HA_UNAVAILABLE", "無法連線至 Home Assistant") from None
            except Exception:  # 例外文字可能含權杖，不往外帶
                self.last_ok = False
                raise HAResultUnknownError("HA_RESULT_UNKNOWN", "Home Assistant 沒有回應，結果不明") from None

            if resp.status_code in (401, 403):
                self._auth_failed.set()
                self.last_ok = False
                self._check_auth_latch()
            self.last_ok = resp.status_code < 500
            if self.last_ok:
                self._verified = True
            return resp

    def get_state(self, entity_id: str, *, timeout: float = 8.0, gate: bool = False) -> dict[str, Any] | None:
        """單一實體狀態；不存在回 None，其他讀不到的情況丟 HAAdapterError。"""
        resp = self.request("GET", f"/api/states/{quote(entity_id, safe='.')}", timeout=timeout, gate=gate)
        if resp.status_code == 404:
            return None
        return self._json(resp, dict)

    def get_states(self) -> list[Any]:
        return self._json(self.request("GET", "/api/states"), list)

    @staticmethod
    def _json(resp: httpx.Response, expected: type) -> Any:
        try:
            data = resp.json() if resp.status_code == 200 else None
        except (ValueError, RecursionError):  # 極深的巢狀 JSON 會丟 RecursionError
            data = None
        if not isinstance(data, expected):
            raise HAResultUnknownError("HA_UNAVAILABLE", "無法讀取 Home Assistant 狀態")
        return data
