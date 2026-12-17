from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)


def _parse_csv_set(raw: str, lowercase: bool = False) -> frozenset[str]:
    items = []
    for part in raw.split(","):
        val = part.strip()
        if not val:
            continue
        items.append(val.lower() if lowercase else val)
    return frozenset(items)


@dataclass(frozen=True)
class Settings:
    base_url: str
    session_secret: str
    data_dir: Path
    packages_dir: Path
    google_client_id: str
    google_client_secret: str
    yandex_client_id: str
    yandex_client_secret: str
    admin_emails: frozenset[str]
    admin_yandex_ids: frozenset[str]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "lms.sqlite3"

    @property
    def courses_dir(self) -> Path:
        return self.data_dir / "courses"

    @property
    def is_https(self) -> bool:
        return self.base_url.lower().startswith("https://")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv(override=False)
    base_url = os.getenv("BASE_URL", "http://localhost:8000").strip().rstrip("/")
    session_secret = os.getenv("SESSION_SECRET", "").strip()
    if not session_secret:
        logger.warning(
            "SESSION_SECRET is not set; generating ephemeral secret for this process."
        )
        session_secret = secrets.token_urlsafe(32)

    data_dir = Path(os.getenv("DATA_DIR", "/data"))
    packages_dir = Path(os.getenv("PACKAGES_DIR", "/app/packages"))

    return Settings(
        base_url=base_url,
        session_secret=session_secret,
        data_dir=data_dir,
        packages_dir=packages_dir,
        google_client_id=os.getenv("GOOGLE_CLIENT_ID", "").strip(),
        google_client_secret=os.getenv("GOOGLE_CLIENT_SECRET", "").strip(),
        yandex_client_id=os.getenv("YANDEX_CLIENT_ID", "").strip(),
        yandex_client_secret=os.getenv("YANDEX_CLIENT_SECRET", "").strip(),
        admin_emails=_parse_csv_set(os.getenv("ADMIN_EMAILS", ""), lowercase=True),
        admin_yandex_ids=_parse_csv_set(os.getenv("ADMIN_YANDEX_IDS", ""), lowercase=False),
    )
