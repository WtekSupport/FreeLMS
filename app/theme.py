from __future__ import annotations

import json
import re
from typing import Any

from app.config import get_settings
from app.db import db_session

_appearance_cache: dict[str, dict[str, Any]] = {}

DEFAULT_APPEARANCE: dict[str, Any] = {
    "brand_name": "FreeLMS",
    "logo_image": "",
    "hero_title": "Доступные курсы",
    "hero_subtitle": "",
    "hero_bg_image": "",
    "footer_contacts": "",
    "color_scheme": "light",     # light | dark
    "accent_color": "#1f56c9",
    "bg_style": "metallic",      # metallic | snow | warm | sky | lavender | mint
    "header_style": "light",     # light | accent | dark
    "card_style": "elevated",    # elevated | flat | soft
    "card_density": "normal",    # normal | compact | wide
    "show_scores": True,
    "show_time": True,
}

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _darken_hex(hex_color: str, factor: float = 0.82) -> str:
    if not _HEX_RE.match(hex_color):
        return "#1743a3"
    r = max(0, min(255, int(int(hex_color[1:3], 16) * factor)))
    g = max(0, min(255, int(int(hex_color[3:5], 16) * factor)))
    b = max(0, min(255, int(int(hex_color[5:7], 16) * factor)))
    return f"#{r:02x}{g:02x}{b:02x}"


def _lighten_hex(hex_color: str, factor: float = 1.18) -> str:
    if not _HEX_RE.match(hex_color):
        return "#2b67e0"
    r = max(0, min(255, int(int(hex_color[1:3], 16) * factor)))
    g = max(0, min(255, int(int(hex_color[3:5], 16) * factor)))
    b = max(0, min(255, int(int(hex_color[5:7], 16) * factor)))
    return f"#{r:02x}{g:02x}{b:02x}"


def sanitize_appearance(raw: dict[str, Any]) -> dict[str, Any]:
    res = dict(DEFAULT_APPEARANCE)
    if "brand_name" in raw:
        res["brand_name"] = str(raw["brand_name"] or "").strip()[:60]
    if "logo_image" in raw:
        res["logo_image"] = str(raw["logo_image"] or "").strip()[:120]
    if raw.get("hero_title"):
        res["hero_title"] = str(raw["hero_title"]).strip()[:100] or "Доступные курсы"
    if "hero_subtitle" in raw:
        res["hero_subtitle"] = str(raw["hero_subtitle"] or "").strip()[:240]
    if "hero_bg_image" in raw:
        res["hero_bg_image"] = str(raw["hero_bg_image"] or "").strip()[:120]
    if "footer_contacts" in raw:
        res["footer_contacts"] = str(raw["footer_contacts"] or "").strip()[:500]
    if raw.get("color_scheme") in ("light", "dark"):
        res["color_scheme"] = raw["color_scheme"]
    accent = str(raw.get("accent_color") or "").strip()
    if _HEX_RE.match(accent):
        res["accent_color"] = accent.lower()
    if raw.get("bg_style") in ("metallic", "snow", "warm", "sky", "lavender", "mint"):
        res["bg_style"] = raw["bg_style"]
    if raw.get("header_style") in ("light", "accent", "dark"):
        res["header_style"] = raw["header_style"]
    if raw.get("card_style") in ("elevated", "flat", "soft"):
        res["card_style"] = raw["card_style"]
    if raw.get("card_density") in ("normal", "compact", "wide"):
        res["card_density"] = raw["card_density"]
    res["show_scores"] = bool(raw.get("show_scores", True))
    res["show_time"] = bool(raw.get("show_time", True))
    res["accent_dark"] = _darken_hex(res["accent_color"])
    res["accent_light"] = _lighten_hex(res["accent_color"])
    return res


def get_appearance() -> dict[str, Any]:
    cache_key = str(get_settings().db_path)
    cached = _appearance_cache.get(cache_key)
    if cached is not None:
        return dict(cached)
    try:
        with db_session() as conn:
            row = conn.execute(
                "SELECT value FROM site_settings WHERE key = 'appearance'"
            ).fetchone()
        if row:
            data = json.loads(row["value"])
            if isinstance(data, dict):
                res = sanitize_appearance(data)
                _appearance_cache[cache_key] = res
                return dict(res)
    except Exception:
        pass
    res = sanitize_appearance(DEFAULT_APPEARANCE)
    _appearance_cache[cache_key] = res
    return dict(res)


def save_appearance(payload: dict[str, Any]) -> dict[str, Any]:
    clean = sanitize_appearance(payload)
    to_store = {k: v for k, v in clean.items() if k not in ("accent_dark", "accent_light")}
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO site_settings (key, value, updated_at)
            VALUES ('appearance', ?, datetime('now'))
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
            """,
            (json.dumps(to_store, ensure_ascii=False),),
        )
    _appearance_cache[str(get_settings().db_path)] = dict(clean)
    return clean


def reset_appearance() -> None:
    with db_session() as conn:
        conn.execute("DELETE FROM site_settings WHERE key = 'appearance'")
    _appearance_cache.pop(str(get_settings().db_path), None)
