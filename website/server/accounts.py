"""官网账号存储：邮箱 + 密码、一次性授权码与应用会话。

所有令牌只以 SHA-256 摘要落库；密码使用 scrypt。授权码绑定 PKCE 质询，只能兑换一次。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path

CODE_TTL = 120
SESSION_TTL = 30 * 24 * 3600
SCRYPT = {"n": 2**14, "r": 8, "p": 1}
EMAIL_PATTERN = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s.]{2,63}$")
STATE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
CHALLENGE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")
VERIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_\-.~]{43,128}$")


class AccountError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "invalid"):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    raw = hashlib.scrypt(password.encode("utf-8"), salt=salt, maxmem=64 * 1024 * 1024, dklen=32, **SCRYPT)
    b64 = lambda data: base64.b64encode(data).decode("ascii")
    return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${b64(salt)}${b64(raw)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        raw = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), maxmem=64 * 1024 * 1024, dklen=32)
        return hmac.compare_digest(raw, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False


# 用户不存在时仍然执行一次哈希，避免通过响应时间枚举邮箱。
_DUMMY_HASH = hash_password("mumu-dummy-password")


class RateLimiter:
    def __init__(self, limit: int, window: float, clock=time.time):
        self.limit, self.window, self.clock = limit, window, clock
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def check(self, key: str) -> float:
        """返回 0 表示放行，否则返回需要等待的秒数。"""
        now = self.clock()
        with self.lock:
            queue = self.hits[key]
            while queue and now - queue[0] >= self.window:
                queue.popleft()
            if len(queue) >= self.limit:
                return max(1.0, self.window - (now - queue[0]))
            queue.append(now)
            return 0

    def reset(self, key: str) -> None:
        with self.lock:
            self.hits.pop(key, None)


def normalize_email(value: object) -> str:
    email = str(value or "").strip().lower()
    if len(email) > 254 or not EMAIL_PATTERN.match(email):
        raise AccountError("请输入有效的邮箱地址", 422, "email")
    return email


def check_password(value: object) -> str:
    password = value if isinstance(value, str) else ""
    if len(password) < 8:
        raise AccountError("密码至少需要 8 位", 422, "password")
    if len(password) > 128:
        raise AccountError("密码不能超过 128 位", 422, "password")
    return password


def check_flow(port: object, state: object, challenge: object) -> tuple[int, str, str]:
    try:
        number = int(port)
    except (TypeError, ValueError):
        raise AccountError("登录请求无效，请从 Mumu 应用重新发起", 422, "flow") from None
    if not 1024 <= number <= 65535 or not STATE_PATTERN.match(str(state or "")) or not CHALLENGE_PATTERN.match(str(challenge or "")):
        raise AccountError("登录请求无效，请从 Mumu 应用重新发起", 422, "flow")
    return number, str(state), str(challenge)


class AccountStore:
    def __init__(self, path: str | Path, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS auth_codes (
                    code_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, challenge TEXT NOT NULL,
                    expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at REAL NOT NULL,
                    expires_at REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        finally:
            db.close()

    def register(self, email: str, password: str) -> dict:
        user = {"id": uuid.uuid4().hex, "email": email}
        with self.lock, self.connect() as db:
            if db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                raise AccountError("该邮箱已注册，请直接登录", 409, "exists")
            db.execute("INSERT INTO users (id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                       (user["id"], email, hash_password(password), self.clock()))
        return user

    def authenticate(self, email: str, password: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT id, email, password_hash FROM users WHERE email = ?", (email,)).fetchone()
        ok = verify_password(password, row["password_hash"] if row else _DUMMY_HASH)
        if not row or not ok:
            raise AccountError("邮箱或密码不正确", 401, "credentials")
        return {"id": row["id"], "email": row["email"]}

    def issue_code(self, user_id: str, challenge: str) -> str:
        code = secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute("DELETE FROM auth_codes WHERE expires_at < ?", (self.clock(),))
            db.execute("INSERT INTO auth_codes (code_hash, user_id, challenge, expires_at) VALUES (?, ?, ?, ?)",
                       (digest(code), user_id, challenge, self.clock() + CODE_TTL))
        return code

    def exchange(self, code: object, verifier: object) -> dict:
        if not isinstance(code, str) or not isinstance(verifier, str) or not VERIFIER_PATTERN.match(verifier):
            raise AccountError("授权码无效", 400, "code")
        invalid = AccountError("授权码无效或已过期，请重新登录", 400, "code")
        with self.lock, self.connect() as db:
            row = db.execute("SELECT user_id, challenge, expires_at, used FROM auth_codes WHERE code_hash = ?", (digest(code),)).fetchone()
            # 无论成败都先作废并提交，避免对同一授权码反复猜测验证串。
            if row:
                db.execute("UPDATE auth_codes SET used = 1 WHERE code_hash = ?", (digest(code),))
            valid = bool(row) and not row["used"] and row["expires_at"] >= self.clock() \
                and hmac.compare_digest(pkce_challenge(verifier), row["challenge"])
            user = db.execute("SELECT id, email FROM users WHERE id = ?", (row["user_id"],)).fetchone() if valid else None
            token, now = secrets.token_urlsafe(32), self.clock()
            if user:
                db.execute("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                           (digest(token), user["id"], now, now + SESSION_TTL))
        if not user:
            raise invalid
        return {"token": token, "expires_at": now + SESSION_TTL, "user": {"id": user["id"], "email": user["email"]}}

    def session_user(self, token: str) -> dict | None:
        if not token:
            return None
        with self.connect() as db:
            row = db.execute(
                "SELECT users.id, users.email, sessions.expires_at FROM sessions JOIN users ON users.id = sessions.user_id "
                "WHERE sessions.token_hash = ? AND sessions.revoked = 0", (digest(token),)).fetchone()
        if not row or row["expires_at"] < self.clock():
            return None
        return {"id": row["id"], "email": row["email"], "expires_at": row["expires_at"]}

    def revoke(self, token: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE sessions SET revoked = 1 WHERE token_hash = ?", (digest(token),))
