"""本地多用户认证存储：SQLite 用户表 + 令牌表（PBKDF2-SHA256 加盐哈希）。

不依赖外部包，仅使用标准库；数据库文件位于用户家目录 ~/.cedar/auth.sqlite（可用环境变量 TRACE_AUTH_DB 覆盖）。
"""
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
from backend.config import CEDAR_HOME
DB_PATH = Path(os.getenv("TRACE_AUTH_DB", str(CEDAR_HOME / "auth.sqlite")))

PBKDF2_ITERATIONS = 200_000
TOKEN_TTL_SECONDS = 30 * 24 * 3600  # 30 天有效期，剩余不足一半时自动续期

# 支持中文、字母、数字、下划线、点、连字符，长度 2~32
USERNAME_RE = re.compile(r"^[\w\u4e00-\u9fa5][\w\u4e00-\u9fa5._-]{1,31}$")


@contextmanager
def _conn():
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(DB_PATH), timeout=15)) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
    with _conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                salt TEXT NOT NULL,
                pw_hash TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tokens (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tokens_user ON tokens(user_id)")


def _hash_password(password: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), PBKDF2_ITERATIONS
    ).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _row_to_user(row) -> dict:
    return {"id": row["id"], "username": row["username"], "created_at": row["created_at"]}


def validate_credentials(username: str, password: str):
    """返回 (normalized_username, error_message)；error_message 为空则校验通过。"""
    u = (username or "").strip()
    if not USERNAME_RE.match(u):
        return "", "用户名需为 2–32 位，支持中英文、数字、下划线、点或连字符"
    if not password or len(password) < 6:
        return u, "密码长度至少 6 位"
    if len(password) > 128:
        return u, "密码长度不能超过 128 位"
    return u, ""


def create_user(username: str, password: str) -> Optional[dict]:
    u = (username or "").strip()
    salt = secrets.token_hex(16)
    pw_hash = _hash_password(password, salt)
    now = int(time.time())
    try:
        with _conn() as conn:
            cur = conn.execute(
                "INSERT INTO users(username, salt, pw_hash, created_at) VALUES(?,?,?,?)",
                (u, salt, pw_hash, now),
            )
            row = conn.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
            return _row_to_user(row)
    except sqlite3.IntegrityError:
        return None


def verify_user(username: str, password: str) -> Optional[dict]:
    u = (username or "").strip()
    with _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (u,)).fetchone()
    if not row:
        # 对齐耗时，降低用户名探测时序差异
        _hash_password(password or "", secrets.token_hex(16))
        return None
    calc = _hash_password(password or "", row["salt"])
    if not hmac.compare_digest(calc, row["pw_hash"]):
        return None
    return _row_to_user(row)


def issue_token(user_id: int) -> str:
    raw = secrets.token_urlsafe(32)
    now = int(time.time())
    with _conn() as conn:
        conn.execute("DELETE FROM tokens WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT INTO tokens(token_hash, user_id, created_at, expires_at) VALUES(?,?,?,?)",
            (_token_hash(raw), user_id, now, now + TOKEN_TTL_SECONDS),
        )
    return raw


def resolve_token(token: str) -> Optional[dict]:
    if not token or len(token) < 20:
        return None
    now = int(time.time())
    th = _token_hash(token)
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.username, u.created_at, t.expires_at
            FROM tokens t JOIN users u ON u.id = t.user_id
            WHERE t.token_hash = ?
            """,
            (th,),
        ).fetchone()
        if not row or row["expires_at"] <= now:
            return None
        # 剩余有效期不足一半时滑动续期
        if row["expires_at"] - now < TOKEN_TTL_SECONDS // 2:
            conn.execute(
                "UPDATE tokens SET expires_at=? WHERE token_hash=?",
                (now + TOKEN_TTL_SECONDS, th),
            )
        return {"id": row["id"], "username": row["username"], "created_at": row["created_at"]}


def revoke_token(token: str) -> None:
    if not token:
        return
    with _conn() as conn:
        conn.execute("DELETE FROM tokens WHERE token_hash=?", (_token_hash(token),))


init_db()
