from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import get_settings

YANDEX_AUTH_URL = "https://oauth.yandex.ru/authorize"
YANDEX_TOKEN_URL = "https://oauth.yandex.ru/token"
YANDEX_USERINFO_URL = "https://login.yandex.ru/info"


def build_yandex_auth_url(
    redirect_uri: str, state: str, code_challenge: str
) -> str:
    settings = get_settings()
    params = {
        "response_type": "code",
        "client_id": settings.yandex_client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{YANDEX_AUTH_URL}?{urlencode(params)}"


async def exchange_yandex_code(
    code: str,
    code_verifier: str,
) -> dict[str, Any]:
    settings = get_settings()
    token_data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": settings.yandex_client_id,
        "code_verifier": code_verifier,
    }
    if settings.yandex_client_secret:
        token_data["client_secret"] = settings.yandex_client_secret

    async with httpx.AsyncClient(timeout=15.0) as client:
        token_resp = await client.post(YANDEX_TOKEN_URL, data=token_data)
        token_resp.raise_for_status()
        tokens = token_resp.json()
        access_token = tokens.get("access_token")
        if not access_token:
            raise ValueError("Yandex did not return access_token")

        userinfo_resp = await client.get(
            YANDEX_USERINFO_URL,
            params={"format": "json"},
            headers={"Authorization": f"OAuth {access_token}"},
        )
        userinfo_resp.raise_for_status()
        info = userinfo_resp.json()

    uid = info.get("id")
    if not uid:
        raise ValueError("Yandex did not return user id")

    first = (info.get("first_name") or "").strip()
    last = (info.get("last_name") or "").strip()
    full_name = (
        (info.get("real_name") or "").strip()
        or f"{first} {last}".strip()
        or (info.get("display_name") or "").strip()
        or (info.get("login") or "").strip()
        or f"Яндекс #{uid}"
    )

    email = info.get("default_email") or None
    if not email and isinstance(info.get("emails"), list) and info["emails"]:
        email = info["emails"][0]

    avatar_url = None
    avatar_id = info.get("default_avatar_id")
    if avatar_id and not info.get("is_avatar_empty"):
        avatar_url = f"https://avatars.yandex.net/get-yapic/{avatar_id}/islands-200"

    return {
        "provider_uid": str(uid),
        "name": full_name,
        "email": email,
        "avatar_url": avatar_url,
    }
