from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.security import (
    current_source_ip,
    generate_session_token,
    hash_password,
    hash_session_token,
    password_hash_is_outdated,
    sanitize_audit_token,
    sanitize_device_label,
    verify_password,
)

# 鐵門指令的三種結果
GATE_NOT_SENT = "NOT_SENT"
GATE_SENT_UNKNOWN = "SENT_UNKNOWN"
GATE_TRIGGERED = "TRIGGERED"

# 鐵門指令後來加的欄位。預設值＝「已處理過」：升級前的舊指令不補稽核、不補通知
_GATE_COMMAND_COLUMNS = {
    "source_ip": "TEXT NOT NULL DEFAULT ''",
    "device_id": "TEXT NOT NULL DEFAULT '-'",
    "claim": "TEXT NOT NULL DEFAULT ''",  # 哪一次按下；用來分辨「還在送」和「當掉留下的」
    "audited": "INTEGER NOT NULL DEFAULT 1",
    "notify_pending": "INTEGER NOT NULL DEFAULT 0",
    "notify_attempts": "INTEGER NOT NULL DEFAULT 0",
    "notify_next_at": "REAL NOT NULL DEFAULT 0",
    "cooldown_anchor": "REAL",  # 發現時鐘往回調的時刻；冷卻改從這裡起算
}

# 每次關閉鐵門遠端總開關就加一：打開前先記下，寫入時不同就代表等待期間有人按了關閉
_GATE_CLOSE_COUNT_KEY = "gate_remote_close_count"

_COOLDOWN_SERVED = 0.0  # cooldown_anchor 的特別值：時鐘往回調那次的冷卻已經擋滿

TZ_TAIPEI = timezone(timedelta(hours=8))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def taipei_now_str() -> str:
    return datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def taipei_str(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, TZ_TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # (指令編號, 時刻)：寫不進資料庫時，冷卻起算點仍以記憶體為準
        self._cooldown_anchor: tuple[int, float] | None = None
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """所有寫入都包在這裡：正常結束就 commit，任何例外都 rollback。

        少了 rollback，一次鎖定逾時就會讓連線卡在舊交易，之後每次寫入都失敗，直到重新啟動。
        """
        with self._lock:
            try:
                yield
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('owner', 'family')),
                password_hash TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('owner', 'family')),
                device_label TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT,
                source_ip TEXT NOT NULL DEFAULT '',
                device_code TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_token_hash ON sessions(token_hash);

            CREATE TABLE IF NOT EXISTS login_failures (
                key TEXT PRIMARY KEY,
                failures INTEGER NOT NULL DEFAULT 0,
                locked_until REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                actor TEXT NOT NULL,
                role TEXT NOT NULL,
                channel TEXT NOT NULL,
                device_id TEXT NOT NULL,
                action TEXT NOT NULL,
                params_json TEXT NOT NULL,
                ok INTEGER NOT NULL,
                code TEXT NOT NULL,
                source_ip TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(id DESC);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS notification_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                event_type TEXT NOT NULL,
                text TEXT NOT NULL,
                delivered INTEGER NOT NULL,
                attempts INTEGER NOT NULL,
                error_code TEXT NOT NULL
            );

            -- 鐵門指令：先寫入（預設「結果不明」）才送；冷卻由最近一筆不是 NOT_SENT 的 sent_at 推算
            CREATE TABLE IF NOT EXISTS gate_commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sent_at REAL NOT NULL,
                actor TEXT NOT NULL,
                role TEXT NOT NULL,
                channel TEXT NOT NULL,
                result TEXT NOT NULL CHECK(result IN ('NOT_SENT', 'SENT_UNKNOWN', 'TRIGGERED')),
                reason TEXT NOT NULL DEFAULT '',
                triggered_at REAL
            );

            -- 來源不明的鐵門動作：通知還沒送到的留在這裡，補發間隔與鐵門指令相同
            CREATE TABLE IF NOT EXISTS gate_external_notices (
                triggered_at REAL PRIMARY KEY,
                notify_pending INTEGER NOT NULL DEFAULT 1,
                notify_attempts INTEGER NOT NULL DEFAULT 0,
                notify_next_at REAL NOT NULL DEFAULT 0
            );
            """
        )
        for table in ("sessions", "audit_logs"):  # 舊資料庫補欄位
            cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if "source_ip" not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN source_ip TEXT NOT NULL DEFAULT ''")
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(sessions)")}
        if "device_code" not in cols:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN device_code TEXT NOT NULL DEFAULT ''")
        # 沒記下裝置的是升級前的登入，一律失效
        self._conn.execute(
            "UPDATE sessions SET revoked_at = ? WHERE device_code = '' AND revoked_at IS NULL", (utc_now_iso(),)
        )
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(gate_commands)")}
        for name, definition in _GATE_COMMAND_COLUMNS.items():
            if name not in cols:
                self._conn.execute(f"ALTER TABLE gate_commands ADD COLUMN {name} {definition}")
        # 鐵門遠端總開關預設「關」
        self._conn.execute(
            "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES('gate_remote_enabled', '0', ?)",
            (utc_now_iso(),),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Seed & Users
    # ------------------------------------------------------------------
    def has_active_user_with_password(self, candidates: tuple[str, ...]) -> bool:
        with self._lock:
            rows = self._conn.execute("SELECT password_hash FROM users WHERE active = 1").fetchall()
        return any(verify_password(c, r["password_hash"]) for r in rows for c in candidates)

    def seed_demo_family_user(self, username: str, display_name: str, password: str) -> None:
        """只在全新資料庫（還沒有任何帳號）時建立。"""
        with self._tx():
            if self._conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                return
            self._conn.execute(
                "INSERT INTO users(username, display_name, role, password_hash, active, created_at) "
                "VALUES(?, ?, 'family', ?, 1, ?)",
                (username, display_name, hash_password(password), utc_now_iso()),
            )

    def sync_owner(self, *, username: str, display_name: str, password: str) -> str:
        """讓資料庫的站主帳號與設定一致。回傳 created / updated / unchanged / conflict。

        密碼不符 → 更新雜湊並撤銷站主全部工作階段；設定以外的其他站主帳號一律停用。
        """
        now = utc_now_iso()
        with self._tx():
            row = self._conn.execute(
                "SELECT id, role, password_hash, active FROM users WHERE username = ?", (username,)
            ).fetchone()
            if row and row["role"] != "owner":
                return "conflict"
            self._conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE revoked_at IS NULL AND user_id IN "
                "(SELECT id FROM users WHERE role = 'owner' AND username <> ?)",
                (now, username),
            )
            self._conn.execute(
                "UPDATE users SET active = 0 WHERE role = 'owner' AND username <> ?", (username,)
            )
            if row is None:
                self._conn.execute(
                    "INSERT INTO users(username, display_name, role, password_hash, active, created_at) "
                    "VALUES(?, ?, 'owner', ?, 1, ?)",
                    (username, display_name, hash_password(password), now),
                )
                result = "created"
            elif verify_password(password, row["password_hash"]) and row["active"]:
                result = "unchanged"
            else:
                self._conn.execute(
                    "UPDATE users SET password_hash = ?, active = 1 WHERE id = ?",
                    (hash_password(password), row["id"]),
                )
                self._conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                    (now, row["id"]),
                )
                result = "updated"
            return result

    def upgrade_password_hash(self, user_id: int, password: str, stored_hash: str) -> bool:
        """密碼剛驗證成功且雜湊次數過低時，用現行次數重算。"""
        if not password_hash_is_outdated(stored_hash):
            return False
        with self._tx():
            self._conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ? AND password_hash = ?",
                (hash_password(password), user_id, stored_hash),
            )
        return True

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, display_name, role, password_hash, active, created_at "
                "FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            return dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, display_name, role, active, created_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, username, display_name, role, active, created_at FROM users ORDER BY id ASC"
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "username": r["username"],
                    "display_name": r["display_name"],
                    "role": r["role"],
                    "active": bool(r["active"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def create_family_user(self, username: str, display_name: str, password: str) -> dict[str, Any]:
        now = utc_now_iso()
        clean_name = sanitize_device_label(display_name)[:20] or username
        with self._tx():
            cur = self._conn.execute(
                """
                INSERT INTO users(username, display_name, role, password_hash, active, created_at)
                VALUES(?, ?, 'family', ?, 1, ?)
                """,
                (username, clean_name, hash_password(password), now),
            )
            uid = cur.lastrowid
        return {
            "id": uid,
            "username": username,
            "display_name": clean_name,
            "role": "family",
            "active": True,
            "created_at": now,
        }

    def set_user_active(self, user_id: int, active: bool) -> bool:
        now = utc_now_iso()
        with self._tx():
            row = self._conn.execute("SELECT id, role FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row or row["role"] == "owner":
                return False
            self._conn.execute("UPDATE users SET active = ? WHERE id = ?", (1 if active else 0, user_id))
            if not active:
                self._conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                    (now, user_id),
                )
            return True

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def create_session(
        self,
        *,
        user_id: int,
        username: str,
        role: str,
        device_label: str,
        ttl_days: int,
        source_ip: str = "",
        device_code: str = "",
        replace_same_source: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        raw_token = generate_session_token()
        token_hash = hash_session_token(raw_token)
        now_dt = datetime.now(timezone.utc)
        now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires = (now_dt + timedelta(days=max(1, ttl_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
        safe_label = sanitize_device_label(device_label)
        with self._tx():
            if replace_same_source:
                self._conn.execute(
                    "UPDATE sessions SET revoked_at = ? "
                    "WHERE user_id = ? AND source_ip = ? AND revoked_at IS NULL",
                    (now, user_id, source_ip),
                )
            cur = self._conn.execute(
                """
                INSERT INTO sessions(token_hash, user_id, username, role, device_label, created_at, last_seen_at, expires_at, revoked_at, source_ip, device_code)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (token_hash, user_id, username, role, safe_label, now, now, expires, source_ip, device_code),
            )
            sid = cur.lastrowid
        return raw_token, {
            "id": sid,
            "user_id": user_id,
            "username": username,
            "role": role,
            "device_label": safe_label,
            "created_at": now,
            "last_seen_at": now,
            "expires_at": expires,
            "revoked_at": None,
        }

    def get_active_session(self, raw_token: str, *, device_code: str) -> dict[str, Any] | None:
        """站主的登入綁裝置：這次的 device_code 和登入時記下的不同，same_device 就是 False，

        呼叫端必須當作沒有登入；這種請求也不更新最近活動時間。
        """
        if not raw_token:
            return None
        token_hash = hash_session_token(raw_token)
        now = utc_now_iso()
        with self._tx():
            row = self._conn.execute(
                """
                SELECT s.id, s.user_id, s.username, s.role, s.device_label,
                       s.created_at, s.last_seen_at, s.expires_at, s.revoked_at, s.device_code,
                       u.display_name, u.active AS user_active
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if not row:
                return None
            if row["revoked_at"] is not None:
                return None
            if not row["user_active"]:
                return None
            if row["expires_at"] <= now:
                return None
            same_device = row["role"] != "owner" or bool(device_code) and row["device_code"] == device_code
            if same_device:
                self._conn.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now, row["id"]))
            return {
                "id": row["id"],
                "user_id": row["user_id"],
                "username": row["username"],
                "display_name": row["display_name"],
                "role": row["role"],
                "device_label": row["device_label"],
                "created_at": row["created_at"],
                "last_seen_at": now if same_device else row["last_seen_at"],
                "expires_at": row["expires_at"],
                "same_device": same_device,
            }

    def revoke_session_by_token(self, raw_token: str) -> bool:
        token_hash = hash_session_token(raw_token)
        now = utc_now_iso()
        with self._tx():
            cur = self._conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
                (now, token_hash),
            )
            return cur.rowcount > 0

    def revoke_session_by_id(self, session_id: int) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self._tx():
            row = self._conn.execute(
                "SELECT id, username, role, device_label, revoked_at FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if not row:
                return None
            if row["revoked_at"] is None:
                self._conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE id = ?",
                    (now, session_id),
                )
            return {
                "id": row["id"],
                "username": row["username"],
                "role": row["role"],
                "device_label": row["device_label"],
                "revoked_at": row["revoked_at"] or now,
            }

    def list_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        now = utc_now_iso()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.id, s.user_id, s.username, u.display_name, s.role, s.device_label,
                       s.created_at, s.last_seen_at, s.expires_at, s.revoked_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                ORDER BY s.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            result = []
            for r in rows:
                is_active = r["revoked_at"] is None and r["expires_at"] > now
                result.append(
                    {
                        "id": r["id"],
                        "user_id": r["user_id"],
                        "username": r["username"],
                        "display_name": r["display_name"],
                        "role": r["role"],
                        "device_label": r["device_label"],
                        "created_at": r["created_at"],
                        "last_seen_at": r["last_seen_at"],
                        "expires_at": r["expires_at"],
                        "revoked_at": r["revoked_at"],
                        "active": is_active,
                    }
                )
            return result

    # ------------------------------------------------------------------
    # Login Failure Lockout
    # ------------------------------------------------------------------
    def check_login_locked(self, keys: list[str], now: float | None = None) -> int:
        """Returns remaining lockout seconds (>0 if locked), else 0."""
        ts = time.time() if now is None else now
        remaining = 0
        with self._lock:
            for k in keys:
                row = self._conn.execute(
                    "SELECT locked_until FROM login_failures WHERE key = ?",
                    (k,),
                ).fetchone()
                if row and row["locked_until"] > ts:
                    remaining = max(remaining, int(row["locked_until"] - ts) + 1)
        return remaining

    def record_login_failure(
        self,
        keys: list[str],
        *,
        max_failures: int,
        lockout_seconds: int,
        now: float | None = None,
    ) -> int:
        """Increments failure count for keys; returns lockout seconds if newly locked."""
        ts = time.time() if now is None else now
        locked_for = 0
        with self._tx():
            for k in keys:
                row = self._conn.execute(
                    "SELECT failures, locked_until FROM login_failures WHERE key = ?",
                    (k,),
                ).fetchone()
                if row:
                    # Reset count if previous lock expired
                    failures = 1 if (row["locked_until"] > 0 and row["locked_until"] <= ts) else (row["failures"] + 1)
                else:
                    failures = 1
                locked_until = ts + lockout_seconds if failures >= max_failures else 0.0
                if locked_until > ts:
                    locked_for = max(locked_for, lockout_seconds)
                self._conn.execute(
                    """
                    INSERT INTO login_failures(key, failures, locked_until, updated_at)
                    VALUES(?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        failures = excluded.failures,
                        locked_until = excluded.locked_until,
                        updated_at = excluded.updated_at
                    """,
                    (k, failures, locked_until, ts),
                )
        return locked_for

    def clear_login_failures(self, keys: list[str]) -> None:
        with self._tx():
            for k in keys:
                self._conn.execute("DELETE FROM login_failures WHERE key = ?", (k,))

    # ------------------------------------------------------------------
    # Global Settings (Gate Remote Master Switch)
    # ------------------------------------------------------------------
    def is_gate_remote_enabled(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'gate_remote_enabled'"
            ).fetchone()
            return row is not None and row["value"] == "1"

    def set_gate_remote_enabled(self, enabled: bool) -> bool:
        now = utc_now_iso()
        val = "1" if enabled else "0"
        with self._tx():
            self._conn.execute(
                """
                INSERT INTO settings(key, value, updated_at) VALUES('gate_remote_enabled', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (val, now),
            )
            if not enabled:
                self._conn.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES(?, '1', ?) ON CONFLICT(key) "
                    "DO UPDATE SET value = CAST(value AS INTEGER) + 1, updated_at = excluded.updated_at",
                    (_GATE_CLOSE_COUNT_KEY, now),
                )
        return enabled

    def gate_remote_close_count(self) -> int:
        return int(self.get_setting(_GATE_CLOSE_COUNT_KEY) or 0)

    def open_gate_remote(self, *, session_id: int, close_count: int) -> str:
        """通知送達之後才呼叫。同一個交易內重查登入，並確認等待期間沒有人按過關閉；回 OK 才是真的打開。"""
        with self._tx():
            self._conn.execute("BEGIN IMMEDIATE")
            if not self._session_is_valid_locked(session_id):
                return "UNAUTHORIZED"
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (_GATE_CLOSE_COUNT_KEY,)
            ).fetchone()
            if int(row["value"] if row else 0) != close_count:
                return "GATE_REMOTE_CANCELLED"
            self._conn.execute(
                "UPDATE settings SET value = '1', updated_at = ? WHERE key = 'gate_remote_enabled'",
                (utc_now_iso(),),
            )
        return "OK"

    def get_setting(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._tx():
            self._conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, utc_now_iso()),
            )

    # ------------------------------------------------------------------
    # Gate commands（冷卻、結果、上次處理的動作時間）
    # ------------------------------------------------------------------
    def _gate_cooldown_remaining_locked(self, now: float, cooldown: float) -> float:
        """剩餘冷卻秒數，一定在 0 到 cooldown 之間。

        送出時間比現在晚＝時鐘往回調過，算不出真正過了多久：從第一次發現的時刻重新擋滿 cooldown 秒，
        並把這個時刻記下來，之後的查詢沿用、不重新起算。送出時間本身不改（稽核要看原值）。
        """
        row = self._conn.execute(
            "SELECT id, sent_at, cooldown_anchor FROM gate_commands WHERE result <> ? "
            "ORDER BY id DESC LIMIT 1",
            (GATE_NOT_SENT,),
        ).fetchone()
        if row is None:
            return 0.0
        saved = row["cooldown_anchor"]
        memory = self._cooldown_anchor
        anchor = memory[1] if memory and memory[0] == row["id"] else saved
        if anchor == _COOLDOWN_SERVED:
            return 0.0
        if row["sent_at"] > now and (anchor is None or anchor > now):
            anchor = now
            self._cooldown_anchor = (row["id"], anchor)
        # 兩個起算點都看：時鐘若又調回來，仍以真正的送出時間擋滿（寧可擋久一點）
        starts = [t for t in (row["sent_at"], anchor) if t is not None and t <= now]
        remaining = min(cooldown, max(0.0, max(starts) + cooldown - now))
        if remaining == 0 and anchor is not None:
            # 已經擋滿：記下來，之後時鐘追上原本的送出時間時，不要再擋一次
            anchor = _COOLDOWN_SERVED
            self._cooldown_anchor = (row["id"], anchor)
        if anchor != saved:
            self._save_cooldown_anchor(row["id"], anchor)
        return remaining

    def _save_cooldown_anchor(self, command_id: int, anchor: float) -> None:
        """呼叫端已持有鎖。寫不進去不影響這次判斷，下次查詢再試。"""
        nested = self._conn.in_transaction  # gate_reserve 的交易由它自己 commit
        try:
            self._conn.execute(
                "UPDATE gate_commands SET cooldown_anchor = ? WHERE id = ?", (anchor, command_id)
            )
            if not nested:
                self._conn.commit()
        except sqlite3.Error:
            if nested:
                raise
            self._conn.rollback()

    def gate_cooldown_remaining(self, *, now: float, cooldown: float) -> float:
        with self._lock:
            return self._gate_cooldown_remaining_locked(now, cooldown)

    def gate_reserve(
        self,
        *,
        actor: str,
        role: str,
        channel: str,
        now: float,
        cooldown: float,
        session_id: int | None = None,
        device_id: str = "-",
        claim: str = "",
    ) -> tuple[str, int]:
        """同一個交易內檢查工作階段、總開關與冷卻，並寫入送出時間與「待稽核、待通知」。

        回傳 (code, command_id)；只有 code == "OK" 才可以送。
        寫入時結果先記「結果不明」：之後就算程式當掉，也仍在冷卻、不會重送，
        而且留下的待稽核、待通知會由 GateService.reconcile 補上。
        """
        with self._tx():
            self._conn.execute("BEGIN IMMEDIATE")
            if session_id is not None and not self._session_is_valid_locked(session_id):
                return "UNAUTHORIZED", 0
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'gate_remote_enabled'"
            ).fetchone()
            if row is None or row["value"] != "1":
                return "GATE_REMOTE_DISABLED", 0
            if self._gate_cooldown_remaining_locked(now, cooldown) > 0:
                return "GATE_COOLDOWN", 0
            cur = self._conn.execute(
                "INSERT INTO gate_commands(sent_at, actor, role, channel, result, source_ip, device_id, "
                "claim, audited, notify_pending) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, 1)",
                (now, actor, role, channel, GATE_SENT_UNKNOWN, current_source_ip.get(), device_id, claim),
            )
            command_id = int(cur.lastrowid)
        return "OK", command_id

    def _session_is_valid_locked(self, session_id: int) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.id = ? AND s.revoked_at IS NULL AND s.expires_at > ? AND u.active = 1",
                (session_id, utc_now_iso()),
            ).fetchone()
            is not None
        )

    def gate_finalize(self, command_id: int, *, not_sent_reason: str = "", backfill: bool = False) -> None:
        """同一個交易內記下結果與稽核；重複呼叫只會有一筆稽核。

        not_sent_reason 只有「確定沒送出」才給：會釋放冷卻，也取消待通知（不得再補發「可能已送出」）。
        """
        with self._tx():
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT * FROM gate_commands WHERE id = ?", (command_id,)).fetchone()
            if row is None:
                return
            if not_sent_reason:
                self._conn.execute(
                    "UPDATE gate_commands SET result = ?, reason = ?, notify_pending = 0 "
                    "WHERE id = ? AND result = ?",
                    (GATE_NOT_SENT, not_sent_reason[:40], command_id, GATE_SENT_UNKNOWN),
                )
            if row["audited"]:
                return
            params: dict[str, Any] = {"command_id": command_id}
            if backfill:
                sent = datetime.fromtimestamp(row["sent_at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                params.update(backfill=True, sent_at=sent)
            self._insert_audit_locked(
                actor=row["actor"],
                role=row["role"],
                channel=row["channel"],
                device_id=row["device_id"],
                action="toggle",
                params=params,
                ok=not not_sent_reason,
                code=not_sent_reason or "GATE_SENT_UNKNOWN",
                source_ip=row["source_ip"],
            )
            self._conn.execute("UPDATE gate_commands SET audited = 1 WHERE id = ?", (command_id,))

    def gate_unfinished(self) -> list[dict[str, Any]]:
        """還沒稽核、或可能送出過卻還沒通知成功的指令。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM gate_commands WHERE audited = 0 OR (notify_pending = 1 AND result <> ?) "
                "ORDER BY id",
                (GATE_NOT_SENT,),
            ).fetchall()
            return [dict(r) for r in rows]

    def gate_set_notify(self, command_id: int, *, pending: bool, attempts: int = 0, next_at: float = 0.0) -> None:
        with self._tx():
            self._conn.execute(
                "UPDATE gate_commands SET notify_pending = ?, notify_attempts = ?, notify_next_at = ? WHERE id = ?",
                (1 if pending else 0, attempts, next_at, command_id),
            )

    def gate_find_trigger_command(self, triggered_at: float, window: float) -> int | None:
        """「送出後 window 秒內」的自家指令編號；沒有就回 None。只讀，資料庫寫不進去時也能判斷。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM gate_commands "
                "WHERE result <> ? AND sent_at < ? AND sent_at + ? >= ? ORDER BY id DESC LIMIT 1",
                (GATE_NOT_SENT, triggered_at, window, triggered_at),
            ).fetchone()
            return int(row["id"]) if row else None

    def gate_record_trigger(
        self,
        triggered_at: float,
        *,
        command_id: int | None,
        device_id: str,
        audit_code: str | None,
        external: bool = False,
    ) -> None:
        """同一個交易內標記指令、寫稽核、更新上次處理的動作時間。audit_code 為 None 只記基準。

        external：來源不明的動作，一併記下「待通知」，沒送到時由 GateService.reconcile 補發。
        """
        with self._tx():
            if external:
                self._conn.execute(
                    "INSERT OR IGNORE INTO gate_external_notices(triggered_at) VALUES(?)", (triggered_at,)
                )
            if command_id is not None:
                self._conn.execute(
                    "UPDATE gate_commands SET result = ?, triggered_at = ? WHERE id = ? AND result = ?",
                    (GATE_TRIGGERED, triggered_at, command_id, GATE_SENT_UNKNOWN),
                )
            if audit_code is not None:
                self._insert_audit_locked(
                    actor="system",
                    role="system",
                    channel="system",
                    device_id=device_id,
                    action="toggle",
                    params={},
                    ok=True,
                    code=audit_code,
                    source_ip="",
                )
            self._conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES('gate_last_processed_trigger', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (repr(triggered_at), utc_now_iso()),
            )

    def gate_external_unfinished(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM gate_external_notices WHERE notify_pending = 1 ORDER BY triggered_at"
            ).fetchall()
            return [dict(r) for r in rows]

    def gate_set_external_notify(
        self, triggered_at: float, *, pending: bool, attempts: int = 0, next_at: float = 0.0
    ) -> None:
        with self._tx():
            self._conn.execute(
                "UPDATE gate_external_notices SET notify_pending = ?, notify_attempts = ?, notify_next_at = ? "
                "WHERE triggered_at = ?",
                (1 if pending else 0, attempts, next_at, triggered_at),
            )

    def gate_last_command(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, sent_at, result, reason, triggered_at, cooldown_anchor "
                "FROM gate_commands ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def gate_last_processed_trigger(self) -> float | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'gate_last_processed_trigger'"
            ).fetchone()
            return float(row["value"]) if row else None

    # ------------------------------------------------------------------
    # Audit Logs (Fixed columns only; never store User-Agent or arbitrary raw strings)
    # ------------------------------------------------------------------
    def write_audit(
        self,
        *,
        actor: str,
        role: str,
        channel: str,
        device_id: str,
        action: str,
        params: dict[str, Any] | None,
        ok: bool,
        code: str,
    ) -> int:
        with self._tx():
            return self._insert_audit_locked(
                actor=actor,
                role=role,
                channel=channel,
                device_id=device_id,
                action=action,
                params=params,
                ok=ok,
                code=code,
                source_ip=current_source_ip.get(),
            )

    def _insert_audit_locked(
        self,
        *,
        actor: str,
        role: str,
        channel: str,
        device_id: str,
        action: str,
        params: dict[str, Any] | None,
        ok: bool,
        code: str,
        source_ip: str,
    ) -> int:
        """呼叫端已在交易內。"""
        cur = self._conn.execute(
            """
            INSERT INTO audit_logs(ts, actor, role, channel, device_id, action, params_json, ok, code, source_ip)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                sanitize_audit_token(actor, "anonymous"),
                role if role in {"owner", "family", "nova", "system", "anonymous"} else "anonymous",
                channel if channel in {"web", "private_link", "system"} else "web",
                sanitize_audit_token(device_id, "-"),
                sanitize_audit_token(action, "-"),
                json.dumps(params or {}, ensure_ascii=False, separators=(",", ":"))[:256],
                1 if ok else 0,
                sanitize_audit_token(code, "UNKNOWN"),
                source_ip,
            ),
        )
        return int(cur.lastrowid)

    def list_audit_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, ts, actor, role, channel, device_id, action, params_json, ok, code, source_ip
                FROM audit_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "actor": r["actor"],
                    "role": r["role"],
                    "channel": r["channel"],
                    "device_id": r["device_id"],
                    "action": r["action"],
                    "params_json": r["params_json"],
                    "ok": bool(r["ok"]),
                    "code": r["code"],
                    "source_ip": r["source_ip"],
                }
                for r in rows
            ]

    # ------------------------------------------------------------------
    # Notification Logs
    # ------------------------------------------------------------------
    def write_notification_log(
        self,
        *,
        event_type: str,
        text: str,
        delivered: bool,
        attempts: int,
        error_code: str,
    ) -> int:
        ts = utc_now_iso()
        with self._tx():
            cur = self._conn.execute(
                """
                INSERT INTO notification_logs(ts, event_type, text, delivered, attempts, error_code)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (ts, event_type[:32], text[:500], 1 if delivered else 0, attempts, error_code[:40]),
            )
            return int(cur.lastrowid)

    def update_notification_log(
        self, log_id: int, *, delivered: bool, attempts: int, error_code: str
    ) -> None:
        with self._tx():
            self._conn.execute(
                "UPDATE notification_logs SET delivered = ?, attempts = ?, error_code = ? WHERE id = ?",
                (1 if delivered else 0, attempts, error_code[:40], log_id),
            )

    def fail_interrupted_notifications(self) -> None:
        """上次關閉時還沒送完的通知：標成失敗，讓主控板看得到。"""
        with self._tx():
            self._conn.execute(
                "UPDATE notification_logs SET error_code = 'TELEGRAM_INTERRUPTED' WHERE error_code = 'PENDING'"
            )

    def notification_failures(self, *, since_iso: str) -> tuple[int, dict[str, Any] | None]:
        """回傳 (since_iso 之後的失敗筆數, 最近一筆失敗)。模擬模式與送出中不算失敗。"""
        cond = "delivered = 0 AND error_code NOT IN ('PENDING', 'MOCK_NOT_SENT') AND ts >= ?"
        with self._lock:
            count = self._conn.execute(
                f"SELECT COUNT(*) AS n FROM notification_logs WHERE {cond}", (since_iso,)
            ).fetchone()["n"]
            row = self._conn.execute(
                f"SELECT ts, event_type, error_code FROM notification_logs WHERE {cond} "
                "ORDER BY id DESC LIMIT 1",
                (since_iso,),
            ).fetchone()
        return int(count), dict(row) if row else None

    def list_notification_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, ts, event_type, text, delivered, attempts, error_code
                FROM notification_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "event_type": r["event_type"],
                    "text": r["text"],
                    "delivered": bool(r["delivered"]),
                    "attempts": r["attempts"],
                    "error_code": r["error_code"],
                }
                for r in rows
            ]
