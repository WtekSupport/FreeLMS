from __future__ import annotations

import hmac
import secrets
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import get_settings
from app.db import db_session

SESSION_COOKIE = "freelms_session"
OAUTH_COOKIE = "freelms_oauth"
SESSION_MAX_AGE = 30 * 24 * 3600  # 30 days
OAUTH_MAX_AGE = 600  # 10 minutes


class LoginRequiredError(Exception):
    def __init__(self, next_url: str = "/") -> None:
        self.next_url = next_url


def _serializer(salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=salt)


def create_session_token(user_id: int) -> tuple[str, str]:
    csrf_token = secrets.token_urlsafe(24)
    token = _serializer("session").dumps({"uid": user_id, "csrf": csrf_token})
    return token, csrf_token


def decode_session_token(token: str) -> dict[str, Any] | None:
    try:
        data = _serializer("session").loads(token, max_age=SESSION_MAX_AGE)
        if isinstance(data, dict) and "uid" in data and "csrf" in data:
            return data
    except (BadSignature, SignatureExpired):
        return None
    return None


def set_session_cookie(response: Response, user_id: int) -> str:
    settings = get_settings()
    token, csrf_token = create_session_token(user_id)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=settings.is_https,
        samesite="lax",
        path="/",
    )
    return csrf_token


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE, path="/")


def set_oauth_cookie(response: Response, payload: dict[str, Any]) -> None:
    settings = get_settings()
    token = _serializer("oauth").dumps(payload)
    response.set_cookie(
        key=OAUTH_COOKIE,
        value=token,
        max_age=OAUTH_MAX_AGE,
        httponly=True,
        secure=settings.is_https,
        samesite="lax",
        path="/",
    )


def decode_oauth_cookie(request: Request) -> dict[str, Any] | None:
    raw = request.cookies.get(OAUTH_COOKIE)
    if not raw:
        return None
    try:
        data = _serializer("oauth").loads(raw, max_age=OAUTH_MAX_AGE)
        if isinstance(data, dict):
            return data
    except (BadSignature, SignatureExpired):
        return None
    return None


def sanitize_next_url(next_url: str | None) -> str:
    if not next_url:
        return "/"
    parsed = urlparse(next_url)
    if parsed.scheme or parsed.netloc:
        return "/"
    if not next_url.startswith("/") or next_url.startswith("//"):
        return "/"
    return next_url


def get_session_data(request: Request) -> dict[str, Any] | None:
    cached = getattr(request.state, "session_data", None)
    if cached is not None:
        return cached
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        return None
    data = decode_session_token(raw)
    if data:
        request.state.session_data = data
    return data


def get_current_user(request: Request) -> dict[str, Any] | None:
    cached = getattr(request.state, "current_user", None)
    if cached is not None:
        return cached
    session = get_session_data(request)
    if not session:
        return None
    with db_session() as conn:
        row = conn.execute(
            "SELECT id, provider, provider_uid, name, email, avatar_url, role, is_blocked, created_at, last_login_at "
            "FROM users WHERE id = ?",
            (session["uid"],),
        ).fetchone()
    if not row:
        return None
    user = dict(row)
    user["csrf_token"] = session["csrf"]
    request.state.current_user = user
    return user


def require_user(request: Request) -> dict[str, Any]:
    user = get_current_user(request)
    if user is None:
        next_url = request.url.path
        if request.url.query:
            next_url = f"{next_url}?{request.url.query}"
        if request.url.path.startswith("/api/"):
            raise HTTPException(status_code=401, detail="Требуется авторизация")
        raise LoginRequiredError(sanitize_next_url(next_url))
    return user


def require_admin(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    if user.get("is_blocked"):
        raise HTTPException(status_code=403, detail="Учётная запись заблокирована")
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    return user


def require_manager(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    if user.get("is_blocked"):
        raise HTTPException(status_code=403, detail="Учётная запись заблокирована")
    if user.get("role") not in ("manager", "admin"):
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    return user


def verify_csrf(
    request: Request,
    user: dict[str, Any],
    form_token: str | None = None,
    allow_same_origin_beacon: bool = False,
) -> None:
    expected = user.get("csrf_token", "")
    raw_candidate = form_token if form_token is not None else request.headers.get("X-CSRF-Token")
    candidate = raw_candidate if isinstance(raw_candidate, str) else ""
    if candidate and expected and hmac.compare_digest(candidate, expected):
        return

    if allow_same_origin_beacon:
        origin = request.headers.get("Origin")
        if origin:
            settings = get_settings()
            expected_origin = f"{urlparse(settings.base_url).scheme}://{urlparse(settings.base_url).netloc}"
            host_origin = f"{request.url.scheme}://{request.headers.get('Host', '')}"
            if origin in (expected_origin, host_origin):
                return

    raise HTTPException(status_code=403, detail="Ошибка проверки CSRF")
