from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass

PBKDF2_ITERATIONS = 600_000  # OWASP 對 PBKDF2-HMAC-SHA256 的建議值
SAFE_DEVICE_LABEL_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9 _\-().]")
SAFE_AUDIT_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]")

# 目前請求的來源位址：由 app 中介層用 get_client_ip 設定，稽核寫入時一律帶上（背景工作為空字串）
current_source_ip: ContextVar[str] = ContextVar("current_source_ip", default="")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iter_s, salt_hex, hash_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def password_hash_is_outdated(stored_hash: str) -> bool:
    try:
        return int(stored_hash.split("$")[1]) < PBKDF2_ITERATIONS
    except (IndexError, ValueError):
        return True


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_api_key(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def sanitize_device_label(raw: str | None) -> str:
    cleaned = SAFE_DEVICE_LABEL_RE.sub("", (raw or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return "手機裝置"
    return cleaned[:32]


def sanitize_audit_token(raw: str | None, default: str = "invalid") -> str:
    if not raw:
        return default
    cleaned = SAFE_AUDIT_TOKEN_RE.sub("_", raw.strip())[:40]
    return cleaned or default


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    code: str
    retry_after: int = 0


class SlidingWindowRateLimiter:
    """In-memory thread-safe sliding-window rate limiter (per-actor + global aggregate)."""

    def __init__(self, window_seconds: int = 60, per_actor: int = 30, global_limit: int = 80) -> None:
        self.window_seconds = max(1, window_seconds)
        self.per_actor = max(1, per_actor)
        self.global_limit = max(1, global_limit)
        self._lock = threading.Lock()
        self._actor_hits: dict[str, deque[float]] = {}
        self._global_hits: deque[float] = deque()

    def _prune(self, dq: deque[float], cutoff: float) -> None:
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def check_and_record(self, actor: str, now: float | None = None) -> RateLimitResult:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self.window_seconds
        with self._lock:
            self._prune(self._global_hits, cutoff)
            if len(self._global_hits) >= self.global_limit:
                retry = max(1, int(self._global_hits[0] + self.window_seconds - ts) + 1)
                return RateLimitResult(allowed=False, code="RATE_LIMITED_GLOBAL", retry_after=retry)

            dq = self._actor_hits.setdefault(actor, deque())
            self._prune(dq, cutoff)
            if len(dq) >= self.per_actor:
                retry = max(1, int(dq[0] + self.window_seconds - ts) + 1)
                return RateLimitResult(allowed=False, code="RATE_LIMITED_ACTOR", retry_after=retry)

            dq.append(ts)
            self._global_hits.append(ts)
            return RateLimitResult(allowed=True, code="OK", retry_after=0)

    def reset(self) -> None:
        with self._lock:
            self._actor_hits.clear()
            self._global_hits.clear()
