from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from app.whitelist import DeviceSpec, SceneSpec


class HAAdapterError(Exception):
    def __init__(self, code: str = "HA_UNAVAILABLE", message: str = "家電後端暫時無法連線") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class HANotSentError(HAAdapterError):
    """確定沒有送達 HA（連線沒建立、HTTP 4xx、或本機就擋下）。只有這一種可以視為「沒送出」。"""


class HAResultUnknownError(HAAdapterError):
    """請求可能已送達、結果不明（讀取逾時、連線中斷、5xx、看不懂的回應）。"""


# 重新啟動前都不會好的憑證問題；其他讀不到的原因一律算「HA 連不上」
_CREDENTIAL_CODES = frozenset({"HA_AUTH_INVALID", "HA_TOKEN_MISSING"})


def ha_read_code(exc: HAAdapterError) -> str:
    return exc.code if exc.code in _CREDENTIAL_CODES else "HA_UNAVAILABLE"


class HAAdapter(ABC):
    """Pluggable Home Assistant backend interface."""

    adapter_name: str = "base"

    @property
    def ha_ok(self) -> bool:
        """最近一次對 HA 的請求是否成功；讀這個值不會觸發請求。"""
        return False

    def ping(self) -> None:
        """沒有鐵門可輪詢時，用來更新 ha_ok。"""

    def missing_devices(self) -> tuple[list[str], list[str]]:
        """（實體不存在的設備代號, 暫時無法使用的設備代號）；讀不到 HA 丟 HAAdapterError。"""
        return [], []

    # 鐵門只能經 app.gate.GateService 呼叫，不可直接從路由呼叫
    @abstractmethod
    def gate_script_state(self, spec: DeviceSpec) -> str:
        """送前檢查：idle / running / unavailable / not_found。"""

    @abstractmethod
    def gate_send(self, spec: DeviceSpec) -> None:
        """送一次，絕不重試。確定沒送出丟 HANotSentError；其他任何例外都視為結果不明。"""

    @abstractmethod
    def gate_last_triggered(self, spec: DeviceSpec) -> float:
        """動作證據自動化的 last_triggered（epoch 秒）；從未觸發回 0.0；讀不到丟 HAAdapterError。"""

    @abstractmethod
    def get_all_states(self) -> dict[str, dict[str, Any]]:
        """Return raw normalized state dict keyed by device_id for all whitelisted devices.

        鐵門只回 {"script_state": idle / running / unavailable / not_found}，不含門的位置。
        """

    @abstractmethod
    def execute_action(
        self,
        spec: DeviceSpec,
        action: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute a validated whitelist action on a non-gate device and return its updated state."""

    @abstractmethod
    def execute_scene(self, scene: SceneSpec) -> dict[str, dict[str, Any]]:
        """Execute a validated scene and return updated states of all devices."""
