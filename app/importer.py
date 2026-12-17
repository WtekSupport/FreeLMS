from __future__ import annotations

import hashlib
import logging
import re
import shutil
import stat
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_settings
from app.db import db_session
from app.scorm.manifest import parse_imsmanifest

logger = logging.getLogger(__name__)

MAX_FILES = 50_000
MAX_UNCOMPRESSED_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB
COPY_CHUNK_SIZE = 64 * 1024

_CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


@dataclass(frozen=True)
class ImportErrorItem:
    filename: str
    error: str
    timestamp: str


def normalize_slug(filename_stem: str, sha256_hex: str) -> str:
    translit = "".join(_CYR_TO_LAT.get(ch, ch) for ch in filename_stem.lower())
    slug = re.sub(r"[^a-z0-9-]+", "-", translit).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        return f"course-{sha256_hex[:8]}"
    return slug


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _validate_zip_member(info: zipfile.ZipInfo) -> None:
    name = info.filename
    if not name or "\x00" in name:
        raise ValueError("Некорректное имя файла в архиве")
    if name.startswith(("/", "\\")) or ":" in name.split("/")[0]:
        raise ValueError(f"Запрещённый абсолютный путь в архиве: {name}")

    normalized = name.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    if any(p == ".." for p in parts):
        raise ValueError(f"Обнаружен zip-slip путь: {name}")

    mode = (info.external_attr >> 16) & 0o170000
    if mode == stat.S_IFLNK:
        raise ValueError(f"Символические ссылки в архиве запрещены: {name}")


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_real = dest_dir.resolve()

    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Повреждённый ZIP-архив: {exc}") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES:
            raise ValueError(f"Слишком много файлов в архиве ({len(infos)} > {MAX_FILES})")

        declared_total = sum(max(0, i.file_size) for i in infos)
        if declared_total > MAX_UNCOMPRESSED_BYTES:
            raise ValueError("Превышен допустимый размер распакованного архива (1 ГБ)")

        written_total = 0
        for info in infos:
            _validate_zip_member(info)
            rel_parts = [p for p in info.filename.replace("\\", "/").split("/") if p and p != "."]
            if not rel_parts:
                continue

            target = dest_dir.joinpath(*rel_parts)
            target_real = target.resolve()
            if target_real != dest_real and dest_real not in target_real.parents:
                raise ValueError(f"Путь выходит за пределы каталога курса: {info.filename}")

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while chunk := src.read(COPY_CHUNK_SIZE):
                    written_total += len(chunk)
                    if written_total > MAX_UNCOMPRESSED_BYTES:
                        raise ValueError("Превышен фактический размер распаковки (zip-бомба)")
                    dst.write(chunk)


def _locate_and_flatten_root(extract_dir: Path) -> Path:
    manifest = extract_dir / "imsmanifest.xml"
    if manifest.is_file():
        return manifest

    entries = [
        p for p in extract_dir.iterdir()
        if p.name != "__MACOSX" and not p.name.startswith(".")
    ]
    if len(entries) == 1 and entries[0].is_dir():
        nested = entries[0]
        nested_manifest = nested / "imsmanifest.xml"
        if nested_manifest.is_file():
            for child in list(nested.iterdir()):
                shutil.move(str(child), str(extract_dir / child.name))
            nested.rmdir()
            return extract_dir / "imsmanifest.xml"

    raise ValueError("Файл imsmanifest.xml не найден в корне архива")


def _atomic_replace_dir(tmp_dir: Path, target_dir: Path) -> None:
    old_dir: Path | None = None
    if target_dir.exists():
        old_dir = target_dir.parent / f".old_{target_dir.name}_{uuid.uuid4().hex[:8]}"
        target_dir.rename(old_dir)
    try:
        tmp_dir.rename(target_dir)
    except Exception:
        if old_dir and old_dir.exists() and not target_dir.exists():
            old_dir.rename(target_dir)
        raise
    finally:
        if old_dir and old_dir.exists():
            shutil.rmtree(old_dir, ignore_errors=True)


def _extract_and_parse(zip_path: Path, slug: str, courses_dir: Path):
    tmp_dir = courses_dir / f".tmp_{slug}_{uuid.uuid4().hex[:8]}"
    try:
        safe_extract_zip(zip_path, tmp_dir)
        manifest_path = _locate_and_flatten_root(tmp_dir)
        info = parse_imsmanifest(manifest_path, fallback_title=slug)

        entry_rel = info.entry_href.split("?", 1)[0].split("#", 1)[0]
        entry_file = (tmp_dir / entry_rel).resolve()
        tmp_real = tmp_dir.resolve()
        if tmp_real not in entry_file.parents or not entry_file.is_file():
            raise ValueError(f"Файл точки входа не найден: {entry_rel}")

        return tmp_dir, info
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def import_single_package(
    zip_path: Path,
    original_name: str | None = None,
    clear_tombstone: bool = False,
) -> str:
    """Import or update a single SCORM zip package. Returns 'imported', 'updated', or 'skipped'."""
    courses_dir = get_settings().courses_dir
    courses_dir.mkdir(parents=True, exist_ok=True)

    stem = Path(original_name).stem if original_name else zip_path.stem
    sha256 = compute_sha256(zip_path)
    slug = normalize_slug(stem, sha256)

    with db_session() as conn:
        if clear_tombstone:
            conn.execute(
                "DELETE FROM deleted_packages WHERE slug = ? AND sha256 = ?",
                (slug, sha256),
            )
        else:
            tombstone = conn.execute(
                "SELECT sha256 FROM deleted_packages WHERE slug = ? AND sha256 = ?",
                (slug, sha256),
            ).fetchone()
            if tombstone:
                logger.info("Skipping %s (%s): deleted by admin (tombstone).", stem, slug)
                return "skipped"

        existing = conn.execute(
            "SELECT id, sha256, version FROM courses WHERE slug = ?",
            (slug,),
        ).fetchone()

    target_dir = courses_dir / slug

    if existing and existing["sha256"] == sha256:
        if not target_dir.exists():
            logger.warning("Course %s missing on disk, re-extracting.", slug)
            tmp_dir, _ = _extract_and_parse(zip_path, slug, courses_dir)
            _atomic_replace_dir(tmp_dir, target_dir)
        else:
            logger.info("Skipping %s (%s): unchanged.", stem, slug)
        return "skipped"

    logger.info("Importing %s as slug=%s...", stem, slug)
    tmp_dir, info = _extract_and_parse(zip_path, slug, courses_dir)
    _atomic_replace_dir(tmp_dir, target_dir)

    with db_session() as conn:
        conn.execute("DELETE FROM deleted_packages WHERE slug = ?", (slug,))
        if existing:
            new_ver = int(existing["version"]) + 1
            conn.execute(
                """
                UPDATE courses
                SET title = ?, scorm_version = ?, entry_href = ?, sha256 = ?,
                    version = ?, updated_at = datetime('now')
                WHERE id = ?
                """,
                (info.title, info.scorm_version, info.entry_href, sha256, new_ver, existing["id"]),
            )
            logger.info("Updated course %s to version %d", slug, new_ver)
            return "updated"

        conn.execute(
            """
            INSERT INTO courses (slug, title, scorm_version, entry_href, sha256, version, is_published)
            VALUES (?, ?, ?, ?, ?, 1, 1)
            """,
            (slug, info.title, info.scorm_version, info.entry_href, sha256),
        )
        logger.info("Imported new course %s (SCORM %s)", slug, info.scorm_version)
        return "imported"


def import_packages_on_startup() -> list[ImportErrorItem]:
    settings = get_settings()
    packages_dir = settings.packages_dir
    settings.courses_dir.mkdir(parents=True, exist_ok=True)

    errors: list[ImportErrorItem] = []
    if not packages_dir.exists():
        logger.info("Packages directory %s does not exist; skipping import.", packages_dir)
        return errors

    zip_files = sorted(packages_dir.glob("*.zip"), key=lambda p: p.name.lower())
    logger.info("Found %d zip package(s) in %s", len(zip_files), packages_dir)

    for zip_path in zip_files:
        try:
            import_single_package(zip_path)
        except Exception as exc:
            logger.exception("Failed to import package %s: %s", zip_path.name, exc)
            errors.append(
                ImportErrorItem(
                    filename=zip_path.name,
                    error=str(exc),
                    timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                )
            )

    return errors
