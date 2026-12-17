from __future__ import annotations

import logging
import secrets
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.auth.google import (
    build_google_auth_url,
    exchange_google_code,
    generate_pkce_pair,
)
from app.auth.session import (
    OAUTH_COOKIE,
    clear_session_cookie,
    decode_oauth_cookie,
    get_current_user,
    require_user,
    sanitize_next_url,
    set_oauth_cookie,
    set_session_cookie,
    verify_csrf,
)
from app.auth.yandex import build_yandex_auth_url, exchange_yandex_code
from app.config import get_settings
from app.db import db_session

logger = logging.getLogger(__name__)
router = APIRouter()


def _upsert_user(
    provider: str,
    provider_uid: str,
    name: str,
    email: str | None,
    avatar_url: str | None,
) -> int:
    settings = get_settings()
    is_env_admin = False
    if email and email.lower() in settings.admin_emails:
        is_env_admin = True
    elif provider == "yandex" and provider_uid in settings.admin_yandex_ids:
        is_env_admin = True

    with db_session() as conn:
        existing = conn.execute(
            "SELECT id, role FROM users WHERE provider = ? AND provider_uid = ?",
            (provider, provider_uid),
        ).fetchone()

        if existing:
            new_role = "admin" if is_env_admin else existing["role"]
            conn.execute(
                """
                UPDATE users
                SET name = ?, email = ?, avatar_url = ?, role = ?, last_login_at = datetime('now')
                WHERE id = ?
                """,
                (name, email, avatar_url, new_role, existing["id"]),
            )
            return int(existing["id"])

        role = "admin" if is_env_admin else "user"
        cur = conn.execute(
            """
            INSERT INTO users (provider, provider_uid, name, email, avatar_url, role)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (provider, provider_uid, name, email, avatar_url, role),
        )
        return int(cur.lastrowid)


def _get_templates(request: Request) -> Jinja2Templates:
    return request.app.state.templates


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/", error: str | None = None):
    user = get_current_user(request)
    safe_next = sanitize_next_url(next)
    if user is not None:
        return RedirectResponse(url=safe_next, status_code=302)

    settings = get_settings()
    return _get_templates(request).TemplateResponse(
        request,
        "login.html",
        {
            "next_url": safe_next,
            "error": error,
            "google_enabled": bool(settings.google_client_id and settings.google_client_secret),
            "yandex_enabled": bool(settings.yandex_client_id and settings.yandex_client_secret),
        },
    )


@router.get("/auth/{provider}/start")
async def auth_start(request: Request, provider: str, next: str = "/"):
    settings = get_settings()
    safe_next = sanitize_next_url(next)
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    code_verifier, code_challenge = generate_pkce_pair()

    if provider == "google":
        if not (settings.google_client_id and settings.google_client_secret):
            raise HTTPException(status_code=503, detail="Вход через Google не настроен")
        redirect_uri = f"{settings.base_url}/auth/google/callback"
        url = build_google_auth_url(redirect_uri, state, nonce, code_challenge)
    elif provider == "yandex":
        if not (settings.yandex_client_id and settings.yandex_client_secret):
            raise HTTPException(status_code=503, detail="Вход через Яндекс ID не настроен")
        redirect_uri = f"{settings.base_url}/auth/yandex/callback"
        url = build_yandex_auth_url(redirect_uri, state, code_challenge)
    else:
        raise HTTPException(status_code=404, detail="Неизвестный провайдер")

    resp = RedirectResponse(url=url, status_code=302)
    set_oauth_cookie(
        resp,
        {
            "provider": provider,
            "state": state,
            "nonce": nonce,
            "verifier": code_verifier,
            "next": safe_next,
        },
    )
    return resp


@router.get("/auth/{provider}/callback")
async def auth_callback(
    request: Request,
    provider: str,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    if error:
        logger.warning("OAuth error from %s: %s", provider, error)
        return RedirectResponse(url="/login?error=oauth_denied", status_code=302)

    oauth_data = decode_oauth_cookie(request)
    if (
        not oauth_data
        or oauth_data.get("provider") != provider
        or not state
        or state != oauth_data.get("state")
        or not code
    ):
        logger.warning("Invalid OAuth state for provider %s", provider)
        return RedirectResponse(url="/login?error=invalid_state", status_code=302)

    settings = get_settings()
    redirect_uri = f"{settings.base_url}/auth/{provider}/callback"

    try:
        if provider == "google":
            profile = await exchange_google_code(
                code=code,
                redirect_uri=redirect_uri,
                code_verifier=oauth_data["verifier"],
                expected_nonce=oauth_data["nonce"],
            )
        elif provider == "yandex":
            profile = await exchange_yandex_code(
                code=code,
                code_verifier=oauth_data["verifier"],
            )
        else:
            raise HTTPException(status_code=404, detail="Неизвестный провайдер")
    except Exception as exc:
        logger.exception("OAuth exchange failed for %s: %s", provider, exc)
        return RedirectResponse(url="/login?error=auth_failed", status_code=302)

    user_id = _upsert_user(
        provider=provider,
        provider_uid=profile["provider_uid"],
        name=profile["name"],
        email=profile.get("email"),
        avatar_url=profile.get("avatar_url"),
    )

    next_url = sanitize_next_url(oauth_data.get("next"))
    resp = RedirectResponse(url=next_url, status_code=302)
    resp.delete_cookie(key=OAUTH_COOKIE, path="/")
    set_session_cookie(resp, user_id)
    return resp


@router.post("/logout")
async def logout(request: Request, csrf_token: str = Form(default="")):
    user = require_user(request)
    verify_csrf(request, user, form_token=csrf_token)
    resp = RedirectResponse(url="/login", status_code=302)
    clear_session_cookie(resp)
    return resp
