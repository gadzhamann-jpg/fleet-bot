"""Signing in to the web panel. There are no passwords: the bot gives a manager a one-time
link and code, the site exchanges either for a session cookie. Access is re-checked on every
request, so removing a manager in the bot closes the site for them at once."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import secrets
import time
from collections import deque

from sqlalchemy import delete, select

from .. import config
from ..db import Session
from ..models import WebLogin, WebSession

LOGIN_MINUTES = 10
SESSION_DAYS = 30
COOKIE = "fleet_session"

# Guessing the 8-digit code: at most 10 wrong codes in 10 minutes for the whole site.
MAX_WRONG, WRONG_WINDOW = 10, 600
_wrong: deque[float] = deque()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _hash(value: str) -> str:
    return hmac.new(config.BOT_TOKEN.encode(), value.encode(), hashlib.sha256).hexdigest()


async def create_login(fleet_id: int, tg_id: int, name: str | None) -> tuple[str, str]:
    """Returns (link token, 8-digit code). A new one cancels the previous one."""
    token, code = secrets.token_urlsafe(32), f"{secrets.randbelow(10 ** 8):08d}"
    async with Session() as s:
        await s.execute(delete(WebLogin).where(
            (WebLogin.tg_id == tg_id) | (WebLogin.expires_at < _now())))
        s.add(WebLogin(fleet_id=fleet_id, tg_id=tg_id, name=(name or "")[:120] or None,
                       token_hash=_hash(token), code_hash=_hash("code:" + code),
                       expires_at=_now() + dt.timedelta(minutes=LOGIN_MINUTES)))
        await s.commit()
    return token, code


def too_many_wrong() -> bool:
    while _wrong and _wrong[0] < time.monotonic() - WRONG_WINDOW:
        _wrong.popleft()
    return len(_wrong) >= MAX_WRONG


async def exchange(fleet_id: int, token: str = "", code: str = "") -> tuple[str, int] | None:
    """One-time token or code -> (cookie value, telegram id). None if wrong, used or expired."""
    if token:
        cond = WebLogin.token_hash == _hash(token)
    else:
        code = "".join(ch for ch in code if ch.isdigit())
        cond = WebLogin.code_hash == _hash("code:" + code)
    async with Session() as s:
        login = (await s.execute(select(WebLogin).where(
            cond, WebLogin.fleet_id == fleet_id, WebLogin.expires_at > _now()))).scalars().first()
        # The delete decides who wins if the same link is opened twice at once.
        if not login or (await s.execute(delete(WebLogin).where(WebLogin.id == login.id))).rowcount != 1:
            if not token:
                _wrong.append(time.monotonic())
            return None
        cookie = secrets.token_urlsafe(32)
        await s.execute(delete(WebSession).where(WebSession.expires_at < _now()))
        s.add(WebSession(fleet_id=fleet_id, tg_id=login.tg_id, name=login.name, token_hash=_hash(cookie),
                         csrf=secrets.token_urlsafe(24),
                         expires_at=_now() + dt.timedelta(days=SESSION_DAYS)))
        await s.commit()
        return cookie, login.tg_id


async def find_session(fleet_id: int, cookie: str | None) -> WebSession | None:
    if not cookie:
        return None
    from ..handlers.common import resolve_role
    async with Session() as s:
        ws = (await s.execute(select(WebSession).where(
            WebSession.token_hash == _hash(cookie), WebSession.fleet_id == fleet_id,
            WebSession.expires_at > _now()))).scalars().first()
    if ws and (await resolve_role(ws.tg_id, fleet_id))[0] == "manager":
        return ws
    return None


async def sign_out(session_id: int):
    async with Session() as s:
        await s.execute(delete(WebSession).where(WebSession.id == session_id))
        await s.commit()


async def sign_out_everywhere(tg_id: int) -> int:
    async with Session() as s:
        n = (await s.execute(delete(WebSession).where(WebSession.tg_id == tg_id))).rowcount
        await s.execute(delete(WebLogin).where(WebLogin.tg_id == tg_id))
        await s.commit()
    return n
