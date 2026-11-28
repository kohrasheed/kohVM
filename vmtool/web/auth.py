"""Local users and sessions. stdlib only: scrypt for passwords, random tokens for sessions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from vmtool.store import repo
from vmtool.store.models import User, WebSession

_N, _R, _P = 2**14, 8, 1
MIN_PASSWORD = 10


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b = lambda x: base64.b64encode(x).decode()  # noqa: E731
    return f"scrypt${_N}${_R}${_P}${b(salt)}${b(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(dk)))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class UserError(ValueError):
    pass


def create_user(s: Session, username: str, password: str, admin: bool = True) -> User:
    username = username.strip().lower()
    if not username or len(username) > 64:
        raise UserError("username must be 1-64 characters")
    if len(password) < MIN_PASSWORD:
        raise UserError(f"password must be at least {MIN_PASSWORD} characters")
    if s.scalars(select(User).where(User.username == username)).first():
        raise UserError(f"user '{username}' already exists")
    u = User(username=username, password_hash=hash_password(password), is_admin=admin, active=True,
             created_at=repo.now())
    s.add(u)
    s.commit()
    return u


def set_password(s: Session, username: str, password: str) -> None:
    u = s.scalars(select(User).where(User.username == username.strip().lower())).first()
    if u is None:
        raise UserError(f"no user '{username}'")
    if len(password) < MIN_PASSWORD:
        raise UserError(f"password must be at least {MIN_PASSWORD} characters")
    u.password_hash = hash_password(password)
    s.execute(delete(WebSession).where(WebSession.user_id == u.id))  # log out everywhere
    s.commit()


def set_active(s: Session, username: str, active: bool) -> None:
    u = s.scalars(select(User).where(User.username == username.strip().lower())).first()
    if u is None:
        raise UserError(f"no user '{username}'")
    u.active = active
    if not active:
        s.execute(delete(WebSession).where(WebSession.user_id == u.id))
    s.commit()


class Throttle:
    """At most `limit` failed logins per username per `window` seconds (in memory)."""

    def __init__(self, limit: int = 5, window: int = 300):
        self.limit, self.window = limit, window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, key: str) -> bool:
        with self._lock:
            now = time.time()
            recent = [t for t in self._fails.get(key, []) if now - t < self.window]
            self._fails[key] = recent
            return len(recent) >= self.limit

    def fail(self, key: str) -> None:
        with self._lock:
            self._fails.setdefault(key, []).append(time.time())

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


def authenticate(s: Session, username: str, password: str) -> User | None:
    u = s.scalars(select(User).where(User.username == username.strip().lower())).first()
    if u is None:
        verify_password(password, hash_password("timing-equaliser"))  # same cost for unknown users
        return None
    if not u.active or not verify_password(password, u.password_hash):
        return None
    return u


def start_session(s: Session, user: User, hours: float) -> tuple[str, str]:
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    now = repo.now()
    s.execute(delete(WebSession).where(WebSession.expires_at < now))
    s.add(WebSession(token_hash=_sha(token), user_id=user.id, csrf=csrf, created_at=now,
                     expires_at=now + timedelta(hours=hours)))
    user.last_login = now
    s.commit()
    return token, csrf


def load_session(s: Session, token: str | None) -> tuple[User, WebSession] | None:
    if not token:
        return None
    ws = s.get(WebSession, _sha(token))
    if ws is None or ws.expires_at < repo.now():
        return None
    u = s.get(User, ws.user_id)
    if u is None or not u.active:
        return None
    return u, ws


def end_session(s: Session, token: str | None) -> None:
    if token:
        s.execute(delete(WebSession).where(WebSession.token_hash == _sha(token)))
        s.commit()
