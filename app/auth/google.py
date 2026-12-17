from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any
from urllib.parse import urlencode

import httpx
from authlib.jose import JsonWebKey, jwt

from app.config import get_settings

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_google_auth_url(
    redirect_uri: str, state: str, nonce: str, code_challenge: str
) -> str:
    settings = get_settings()
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_google_code(
    code: str, redirect_uri: str, code_verifier: str, expected_nonce: str
) -> dict[str, Any]:
    settings = get_settings()
    async with httpx.AsyncClient(timeout=15.0) as client:
        token_resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": code_verifier,
            },
        )
        token_resp.raise_for_status()
        tokens = token_resp.json()

        id_token_str = tokens.get("id_token")
        claims: dict[str, Any] = {}
        if id_token_str:
            jwks_resp = await client.get(GOOGLE_JWKS_URL)
            jwks_resp.raise_for_status()
            key_set = JsonWebKey.import_key_set(jwks_resp.json())
            decoded = jwt.decode(
                id_token_str,
                key_set,
                claims_options={
                    "iss": {"essential": True, "values": ["https://accounts.google.com", "accounts.google.com"]},
                    "aud": {"essential": True, "value": settings.google_client_id},
                    "nonce": {"essential": True, "value": expected_nonce},
                },
            )
            decoded.validate()
            claims = dict(decoded)

        if not claims.get("sub"):
            access_token = tokens.get("access_token")
            userinfo_resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            userinfo_resp.raise_for_status()
            claims = userinfo_resp.json()

    return {
        "provider_uid": str(claims["sub"]),
        "name": claims.get("name") or claims.get("email") or "Пользователь Google",
        "email": claims.get("email"),
        "avatar_url": claims.get("picture"),
    }
