from __future__ import annotations

import csv
import io
import json
import re
import shutil
import time
import uuid
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.auth.session import require_admin, verify_csrf
from app.config import get_settings
from app.db import db_session
from app.importer import import_single_package
from app.scorm.cmi_parser import format_time_12
from app.theme import get_appearance, reset_appearance, save_appearance

router = APIRouter(prefix="/admin")
PAGE_SIZE = 50
MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB


def _sanitize_spreadsheet_cell(val: Any) -> Any:
    if val is None:
        return ""
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


def _csv_response(filename: str, headers: list[str], rows: list[list[Any]]) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_sanitize_spreadsheet_cell(v) for v in row])
    content = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _xlsx_response(
    filename: str, sheet_title: str, headers: list[str], rows: list[list[Any]]
) -> Response:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    ws.freeze_panes = "A2"

    header_font = Font(bold=True, color="0F172A")
    header_fill = PatternFill(fill_type="solid", fgColor="E2E8F0")
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(vertical="center")

    for row in rows:
        ws.append([_sanitize_spreadsheet_cell(v) for v in row])

    for col_idx in range(1, len(headers) + 1):
        max_len = len(str(headers[col_idx - 1]))
        for row_idx in range(2, len(rows) + 2):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is not None:
                s = str(val)
                if len(s) > max_len:
                    max_len = len(s)
        ws.column_dimensions[get_column_letter(col_idx)].width = max(10, min(48, max_len + 3))

    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _parse_optional_int(raw: str | int | None) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный числовой параметр фильтра")


def _progress_where(
    course_id: int | None,
    status: str,
    date_from: str,
    date_to: str,
    q: str,
    group_id: int | None = None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = ["1=1"]
    params: list[Any] = []

    if group_id:
        clauses.append(
            "EXISTS (SELECT 1 FROM group_members gm WHERE gm.group_id = ? AND gm.user_id = a.user_id)"
        )
        params.append(group_id)
    if course_id:
        clauses.append("a.course_id = ?")
        params.append(course_id)
    if status == "completed":
        clauses.append("(a.completion_status = 'completed' OR a.success_status = 'passed')")
    elif status == "in_progress":
        clauses.append("a.completion_status != 'completed' AND a.success_status != 'passed'")
    elif status == "passed":
        clauses.append("a.success_status = 'passed'")
    elif status == "failed":
        clauses.append("a.success_status = 'failed'")

    if date_from:
        clauses.append("date(a.last_activity_at) >= date(?)")
        params.append(date_from)
    if date_to:
        clauses.append("date(a.last_activity_at) <= date(?)")
        params.append(date_to)
    if q:
        clauses.append("(u.name LIKE ? OR COALESCE(u.email, '') LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like])

    return " AND ".join(clauses), params


@router.get("", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    admin: dict[str, Any] = Depends(require_admin),
):
    with db_session() as conn:
        stats = {
            "users_count": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "courses_count": conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0],
            "completed_count": conn.execute(
                "SELECT COUNT(*) FROM attempts WHERE completion_status = 'completed' OR success_status = 'passed'"
            ).fetchone()[0],
        }
        recent = conn.execute(
            """
            SELECT a.id, a.attempt_no, a.completion_status, a.success_status, a.score_raw, a.last_activity_at,
                   u.id AS user_id, u.name AS user_name, c.title AS course_title
            FROM attempts a
            JOIN users u ON u.id = a.user_id
            JOIN courses c ON c.id = a.course_id
            ORDER BY a.last_activity_at DESC, a.id DESC
            LIMIT 15
            """
        ).fetchall()

    recent_list = []
    for r in recent:
        d = dict(r)
        d["score_fmt"] = _fmt_score(d.get("score_raw"))
        d["activity_fmt"] = _fmt_dt(d.get("last_activity_at"))
        recent_list.append(d)

    return request.app.state.templates.TemplateResponse(
        request,
        "admin/dashboard.html",
        {
            "user": admin,
            "stats": stats,
            "recent": recent_list,
            "import_errors": getattr(request.app.state, "import_errors", []),
        },
    )


@router.get("/courses", response_class=HTMLResponse)
async def admin_courses(
    request: Request,
    upload_status: str | None = Query(default=None),
    upload_error: str | None = Query(default=None),
    admin: dict[str, Any] = Depends(require_admin),
):
    with db_session() as conn:
        cat_rows = conn.execute(
            """
            SELECT cat.*, COUNT(c.id) AS courses_count
            FROM categories cat
            LEFT JOIN courses c ON c.category_id = cat.id
            GROUP BY cat.id
            ORDER BY cat.sort_order ASC, cat.name COLLATE NOCASE ASC, cat.id ASC
            """
        ).fetchall()
        rows = conn.execute(
            """
            SELECT c.*,
                   cat.name AS category_name,
                   COUNT(DISTINCT a.user_id) AS users_count,
                   COUNT(DISTINCT CASE WHEN a.completion_status = 'completed' OR a.success_status = 'passed' THEN a.user_id END) AS completed_users,
                   AVG(a.score_raw) AS avg_score
            FROM courses c
            LEFT JOIN categories cat ON cat.id = c.category_id
            LEFT JOIN attempts a ON a.course_id = c.id
            GROUP BY c.id
            ORDER BY CASE WHEN c.category_id IS NULL THEN 1 ELSE 0 END ASC,
                     COALESCE(cat.sort_order, 999999) ASC,
                     COALESCE(cat.name, '') COLLATE NOCASE ASC,
                     c.sort_order ASC,
                     c.title COLLATE NOCASE ASC,
                     c.id ASC
            """
        ).fetchall()

    courses = []
    for r in rows:
        d = dict(r)
        users_cnt = d["users_count"] or 0
        comp_cnt = d["completed_users"] or 0
        d["completion_rate"] = round((comp_cnt / users_cnt) * 100) if users_cnt > 0 else 0
        d["avg_score_fmt"] = _fmt_score(d["avg_score"]) or "—"
        courses.append(d)

    for idx, c in enumerate(courses):
        prev_cat = courses[idx - 1]["category_id"] if idx > 0 else object()
        next_cat = courses[idx + 1]["category_id"] if idx + 1 < len(courses) else object()
        c["is_first_in_cat"] = idx == 0 or c["category_id"] != prev_cat
        c["is_last_in_cat"] = idx + 1 == len(courses) or c["category_id"] != next_cat

    return request.app.state.templates.TemplateResponse(
        request,
        "admin/courses.html",
        {
            "user": admin,
            "categories": [dict(r) for r in cat_rows],
            "courses": courses,
            "import_errors": getattr(request.app.state, "import_errors", []),
            "upload_status": upload_status,
            "upload_error": upload_error,
        },
    )


@router.post("/courses/upload")
async def admin_upload_course(
    request: Request,
    file: UploadFile = File(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)

    filename = file.filename or "course.zip"
    if not filename.lower().endswith(".zip"):
        msg = quote("Разрешены только ZIP-архивы SCORM")
        return RedirectResponse(url=f"/admin/courses?upload_error={msg}", status_code=303)

    data_dir = get_settings().data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp_zip = data_dir / f".tmp_upload_{uuid.uuid4().hex[:8]}.zip"

    try:
        written = 0
        with tmp_zip.open("wb") as out:
            while chunk := await file.read(64 * 1024):
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise ValueError("Размер файла превышает 512 МБ")
                out.write(chunk)

        status = import_single_package(tmp_zip, original_name=filename, clear_tombstone=True)
        return RedirectResponse(url=f"/admin/courses?upload_status={status}", status_code=303)
    except Exception as exc:
        msg = quote(str(exc))
        return RedirectResponse(url=f"/admin/courses?upload_error={msg}", status_code=303)
    finally:
        await file.close()
        tmp_zip.unlink(missing_ok=True)


CHUNK_SIZE = 1024 * 1024  # 1 MiB per request to bypass reverse-proxy body limits


def _upload_paths(upload_id: str):
    if not upload_id.isalnum() or len(upload_id) != 32:
        raise HTTPException(status_code=400, detail="Некорректный идентификатор загрузки")
    data_dir = get_settings().data_dir
    return data_dir / f".upload_{upload_id}.zip", data_dir / f".upload_{upload_id}.json"


@router.post("/courses/upload/init")
async def admin_upload_init(
    request: Request,
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Некорректный JSON")

    filename = str(body.get("filename") or "").strip()
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Разрешены только ZIP-архивы SCORM")

    data_dir = get_settings().data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    # Clean up abandoned upload temp files older than 2 hours
    cutoff = time.time() - 7200
    for stale in data_dir.glob(".upload_*"):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink(missing_ok=True)
        except OSError:
            pass
    upload_id = uuid.uuid4().hex
    zip_path, meta_path = _upload_paths(upload_id)
    zip_path.touch()
    meta_path.write_text(
        json.dumps({"filename": filename, "user_id": admin["id"]}),
        encoding="utf-8",
    )
    return JSONResponse({"upload_id": upload_id, "chunk_size": CHUNK_SIZE})


@router.post("/courses/upload/{upload_id}/chunk")
async def admin_upload_chunk(
    request: Request,
    upload_id: str,
    offset: int = Query(..., ge=0),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin)
    zip_path, meta_path = _upload_paths(upload_id)
    if not meta_path.is_file() or not zip_path.is_file():
        raise HTTPException(status_code=404, detail="Сессия загрузки не найдена")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("user_id") != admin["id"]:
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    chunk = await request.body()
    if len(chunk) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Чанк слишком большой")
    if offset + len(chunk) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Размер файла превышает 512 МБ")

    with zip_path.open("r+b") as f:
        f.seek(offset)
        f.write(chunk)

    return JSONResponse({"status": "ok", "received": offset + len(chunk)})


@router.post("/courses/upload/{upload_id}/finish")
async def admin_upload_finish(
    request: Request,
    upload_id: str,
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin)
    zip_path, meta_path = _upload_paths(upload_id)
    if not meta_path.is_file() or not zip_path.is_file():
        raise HTTPException(status_code=404, detail="Сессия загрузки не найдена")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("user_id") != admin["id"]:
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    try:
        status = import_single_package(
            zip_path,
            original_name=meta["filename"],
            clear_tombstone=True,
        )
        return JSONResponse({"status": status})
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        zip_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)


ALLOWED_COVER_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_COVER_BYTES = 5 * 1024 * 1024  # 5 MiB


def _swap_order(rows: list[Any], target_id: int, direction: str) -> list[tuple[int, int]]:
    ids = [int(r["id"]) for r in rows]
    if target_id not in ids:
        return []
    pos = ids.index(target_id)
    if direction == "up" and pos > 0:
        ids[pos - 1], ids[pos] = ids[pos], ids[pos - 1]
    elif direction == "down" and pos + 1 < len(ids):
        ids[pos + 1], ids[pos] = ids[pos], ids[pos + 1]
    return [(idx, item_id) for idx, item_id in enumerate(ids)]


@router.post("/courses/categories/create")
async def admin_create_category(
    request: Request,
    name: str = Form(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    clean = name.strip()
    if not clean:
        msg = quote("Название категории не может быть пустым")
        return RedirectResponse(url=f"/admin/courses?upload_error={msg}", status_code=303)
    with db_session() as conn:
        exists = conn.execute("SELECT id FROM categories WHERE name = ?", (clean,)).fetchone()
        if exists:
            msg = quote("Категория с таким названием уже существует")
            return RedirectResponse(url=f"/admin/courses?upload_error={msg}", status_code=303)
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), -1) FROM categories").fetchone()[0]
        conn.execute(
            "INSERT INTO categories (name, sort_order) VALUES (?, ?)",
            (clean, int(max_order) + 1),
        )
    return RedirectResponse(url="/admin/courses", status_code=303)


@router.post("/courses/categories/{cat_id}/rename")
async def admin_rename_category(
    request: Request,
    cat_id: int,
    name: str = Form(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    clean = name.strip()
    if not clean:
        msg = quote("Название категории не может быть пустым")
        return RedirectResponse(url=f"/admin/courses?upload_error={msg}", status_code=303)
    with db_session() as conn:
        dup = conn.execute(
            "SELECT id FROM categories WHERE name = ? AND id != ?", (clean, cat_id)
        ).fetchone()
        if dup:
            msg = quote("Категория с таким названием уже существует")
            return RedirectResponse(url=f"/admin/courses?upload_error={msg}", status_code=303)
        conn.execute("UPDATE categories SET name = ? WHERE id = ?", (clean, cat_id))
    return RedirectResponse(url="/admin/courses", status_code=303)


@router.post("/courses/categories/{cat_id}/move")
async def admin_move_category(
    request: Request,
    cat_id: int,
    direction: str = Form(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        rows = conn.execute(
            "SELECT id FROM categories ORDER BY sort_order ASC, name COLLATE NOCASE ASC, id ASC"
        ).fetchall()
        for sort_order, item_id in _swap_order(rows, cat_id, direction):
            conn.execute("UPDATE categories SET sort_order = ? WHERE id = ?", (sort_order, item_id))
    return RedirectResponse(url="/admin/courses", status_code=303)


@router.post("/courses/categories/{cat_id}/delete")
async def admin_delete_category(
    request: Request,
    cat_id: int,
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
    return RedirectResponse(url="/admin/courses", status_code=303)


@router.post("/courses/{course_id}/move")
async def admin_move_course(
    request: Request,
    course_id: int,
    direction: str = Form(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        target = conn.execute("SELECT id, category_id FROM courses WHERE id = ?", (course_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Курс не найден")
        cat_id = target["category_id"]
        if cat_id is None:
            rows = conn.execute(
                "SELECT id FROM courses WHERE category_id IS NULL ORDER BY sort_order ASC, title COLLATE NOCASE ASC, id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM courses WHERE category_id = ? ORDER BY sort_order ASC, title COLLATE NOCASE ASC, id ASC",
                (cat_id,),
            ).fetchall()
        for sort_order, item_id in _swap_order(rows, course_id, direction):
            conn.execute("UPDATE courses SET sort_order = ? WHERE id = ?", (sort_order, item_id))
    return RedirectResponse(url="/admin/courses", status_code=303)


@router.post("/courses/{course_id}/meta")
async def admin_update_course_meta(
    request: Request,
    course_id: int,
    title: str = Form(...),
    description: str = Form(default=""),
    category_id: str = Form(default=""),
    auto_assign: str = Form(default="1"),
    remove_cover: str | None = Form(default=None),
    cover: UploadFile | None = File(default=None),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    clean_title = title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Название курса не может быть пустым")

    new_cat_id: int | None = None
    if category_id.strip():
        try:
            new_cat_id = int(category_id.strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="Некорректная категория")

    with db_session() as conn:
        row = conn.execute(
            "SELECT id, slug, cover_image, category_id, sort_order FROM courses WHERE id = ?",
            (course_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Курс не найден")

        if new_cat_id is not None:
            cat_exists = conn.execute(
                "SELECT 1 FROM categories WHERE id = ?", (new_cat_id,)
            ).fetchone()
            if not cat_exists:
                raise HTTPException(status_code=400, detail="Категория не найдена")

        old_cover = row["cover_image"] or ""
        new_cover = old_cover
        covers_dir = get_settings().data_dir / "covers"

        if remove_cover:
            new_cover = ""
            if old_cover:
                (covers_dir / old_cover).unlink(missing_ok=True)

        if cover and cover.filename:
            ext = "." + cover.filename.rsplit(".", 1)[-1].lower() if "." in cover.filename else ""
            if ext not in ALLOWED_COVER_EXTS:
                await cover.close()
                msg = quote("Разрешены только изображения PNG, JPG или WebP")
                return RedirectResponse(url=f"/admin/courses?upload_error={msg}", status_code=303)
            raw = await cover.read(MAX_COVER_BYTES + 1)
            await cover.close()
            if len(raw) > MAX_COVER_BYTES:
                msg = quote("Размер обложки не должен превышать 5 МБ")
                return RedirectResponse(url=f"/admin/courses?upload_error={msg}", status_code=303)

            covers_dir.mkdir(parents=True, exist_ok=True)
            filename = f"{row['slug']}_{uuid.uuid4().hex[:8]}{ext}"
            (covers_dir / filename).write_bytes(raw)
            if old_cover and old_cover != filename:
                (covers_dir / old_cover).unlink(missing_ok=True)
            new_cover = filename

        new_sort = int(row["sort_order"] or 0)
        if new_cat_id != row["category_id"]:
            if new_cat_id is None:
                max_s = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) FROM courses WHERE category_id IS NULL"
                ).fetchone()[0]
            else:
                max_s = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) FROM courses WHERE category_id = ?",
                    (new_cat_id,),
                ).fetchone()[0]
            new_sort = int(max_s) + 1

        auto_assign_val = 1 if auto_assign != "0" else 0
        conn.execute(
            "UPDATE courses SET title = ?, description = ?, cover_image = ?, category_id = ?, sort_order = ?, auto_assign = ?, updated_at = datetime('now') WHERE id = ?",
            (clean_title, description.strip(), new_cover, new_cat_id, new_sort, auto_assign_val, course_id),
        )
    return RedirectResponse(url="/admin/courses", status_code=303)


@router.post("/courses/{course_id}/publish")
async def admin_toggle_publish(
    request: Request,
    course_id: int,
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        row = conn.execute("SELECT is_published FROM courses WHERE id = ?", (course_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Курс не найден")
        new_val = 0 if row["is_published"] else 1
        conn.execute(
            "UPDATE courses SET is_published = ?, updated_at = datetime('now') WHERE id = ?",
            (new_val, course_id),
        )
    return RedirectResponse(url="/admin/courses", status_code=303)


@router.post("/courses/{course_id}/delete")
async def admin_delete_course(
    request: Request,
    course_id: int,
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        row = conn.execute(
            "SELECT id, slug, sha256, cover_image FROM courses WHERE id = ?", (course_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Курс не найден")
        slug = row["slug"]
        sha256 = row["sha256"]
        cover_image = row["cover_image"] or ""

        conn.execute(
            """
            INSERT OR REPLACE INTO deleted_packages (slug, sha256, deleted_at)
            VALUES (?, ?, datetime('now'))
            """,
            (slug, sha256),
        )
        conn.execute("DELETE FROM courses WHERE id = ?", (course_id,))

    course_dir = get_settings().courses_dir / slug
    if course_dir.exists():
        shutil.rmtree(course_dir, ignore_errors=True)
    if cover_image:
        (get_settings().data_dir / "covers" / cover_image).unlink(missing_ok=True)

    return RedirectResponse(url="/admin/courses", status_code=303)


@router.get("/users", response_class=HTMLResponse)
async def admin_users(
    request: Request,
    q: str = Query(default=""),
    provider: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    error: str | None = Query(default=None),
    notice: str | None = Query(default=None),
    admin: dict[str, Any] = Depends(require_admin),
):
    clauses = ["1=1"]
    params: list[Any] = []
    if q.strip():
        clauses.append("(u.name LIKE ? OR COALESCE(u.email, '') LIKE ?)")
        like = f"%{q.strip()}%"
        params.extend([like, like])
    if provider in ("google", "yandex", "vk"):
        clauses.append("u.provider = ?")
        params.append(provider)

    where_sql = " AND ".join(clauses)
    offset = (page - 1) * PAGE_SIZE

    with db_session() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM users u WHERE {where_sql}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT u.*,
                   COUNT(DISTINCT a.course_id) AS started_courses,
                   COUNT(DISTINCT CASE WHEN a.completion_status = 'completed' OR a.success_status = 'passed' THEN a.course_id END) AS completed_courses
            FROM users u
            LEFT JOIN attempts a ON a.user_id = u.id
            WHERE {where_sql}
            GROUP BY u.id
            ORDER BY u.last_login_at DESC, u.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, PAGE_SIZE, offset],
        ).fetchall()

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    return request.app.state.templates.TemplateResponse(
        request,
        "admin/users.html",
        {
            "user": admin,
            "users": [dict(r) for r in rows],
            "q": q,
            "provider": provider,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "error": error,
            "notice": notice,
        },
    )


@router.post("/users/{user_id}/role")
async def admin_change_role(
    request: Request,
    user_id: int,
    role: str = Form(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    if role not in ("user", "manager", "admin"):
        raise HTTPException(status_code=400, detail="Некорректная роль")

    with db_session() as conn:
        target = conn.execute("SELECT id, role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Пользователь не найден")

        if target["id"] == admin["id"] and role != "admin":
            admin_count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin'"
            ).fetchone()[0]
            if admin_count <= 1:
                return RedirectResponse(
                    url="/admin/users?error=last_admin", status_code=303
                )

        conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
        if role != "manager":
            conn.execute("DELETE FROM group_managers WHERE user_id = ?", (user_id,))

    return RedirectResponse(url="/admin/users", status_code=303)


@router.get("/users/{user_id}", response_class=HTMLResponse)
async def admin_user_detail(
    request: Request,
    user_id: int,
    error: str | None = Query(default=None),
    notice: str | None = Query(default=None),
    admin: dict[str, Any] = Depends(require_admin),
):
    with db_session() as conn:
        target = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Пользователь не найден")

        courses = conn.execute(
            """
            SELECT c.*, cat.name AS category_name
            FROM courses c
            LEFT JOIN categories cat ON cat.id = c.category_id
            ORDER BY CASE WHEN c.category_id IS NULL THEN 1 ELSE 0 END ASC,
                     COALESCE(cat.sort_order, 999999) ASC,
                     COALESCE(cat.name, '') COLLATE NOCASE ASC,
                     c.sort_order ASC,
                     c.title COLLATE NOCASE ASC,
                     c.id ASC
            """
        ).fetchall()

        hidden_ids = {
            r["course_id"]
            for r in conn.execute(
                "SELECT course_id FROM user_course_hidden WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        }
        assigned_ids = {
            r["course_id"]
            for r in conn.execute(
                "SELECT course_id FROM user_course_assigned WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        }
        group_course_ids = {
            r["course_id"]
            for r in conn.execute(
                """
                SELECT DISTINCT gc.course_id
                FROM group_courses gc
                JOIN group_members gm ON gm.group_id = gc.group_id
                WHERE gm.user_id = ?
                """,
                (user_id,),
            ).fetchall()
        }

        latest_attempts_rows = conn.execute(
            """
            SELECT * FROM (
                SELECT a.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY a.course_id
                           ORDER BY a.attempt_no DESC, a.id DESC
                       ) AS rn
                FROM attempts a
                WHERE a.user_id = ?
            ) WHERE rn = 1
            """,
            (user_id,),
        ).fetchall()
        latest_by_course = {r["course_id"]: dict(r) for r in latest_attempts_rows}

        course_rows = []
        for c in courses:
            c_dict = dict(c)
            att_dict = latest_by_course.get(c["id"])
            is_hidden = c["id"] in hidden_ids
            is_accessible = (not is_hidden) and (
                bool(c["auto_assign"]) or (c["id"] in assigned_ids) or (c["id"] in group_course_ids)
            )
            course_rows.append(
                {
                    "course": c_dict,
                    "is_hidden": is_hidden,
                    "is_accessible": is_accessible,
                    "attempt": att_dict,
                }
            )

        categories_raw = conn.execute(
            "SELECT * FROM categories ORDER BY sort_order ASC, name COLLATE NOCASE ASC, id ASC"
        ).fetchall()
        category_rows = []
        for cat in categories_raw:
            cat_courses = [r for r in course_rows if r["course"].get("category_id") == cat["id"]]
            if cat_courses:
                assigned_cnt = sum(1 for r in cat_courses if r["is_accessible"])
                category_rows.append(
                    {
                        "id": cat["id"],
                        "name": cat["name"],
                        "total_courses": len(cat_courses),
                        "assigned_courses": assigned_cnt,
                    }
                )

    return request.app.state.templates.TemplateResponse(
        request,
        "admin/user_detail.html",
        {
            "user": admin,
            "target_user": dict(target),
            "course_rows": course_rows,
            "category_rows": category_rows,
            "error": error,
            "notice": notice,
        },
    )


@router.post("/users/{user_id}/block")
async def admin_toggle_user_block(
    request: Request,
    user_id: int,
    redirect_to: str = Form(default="users"),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    back = f"/admin/users/{user_id}" if redirect_to == "detail" else "/admin/users"
    if user_id == admin["id"]:
        return RedirectResponse(url=f"{back}?error=self_block", status_code=303)
    with db_session() as conn:
        target = conn.execute("SELECT id, is_blocked FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        new_val = 0 if target["is_blocked"] else 1
        conn.execute("UPDATE users SET is_blocked = ? WHERE id = ?", (new_val, user_id))
    notice = "blocked" if new_val else "unblocked"
    return RedirectResponse(url=f"{back}?notice={notice}", status_code=303)


@router.post("/users/{user_id}/reset-progress")
async def admin_reset_user_progress(
    request: Request,
    user_id: int,
    redirect_to: str = Form(default="users"),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    back = f"/admin/users/{user_id}" if redirect_to == "detail" else "/admin/users"
    with db_session() as conn:
        target = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        conn.execute("DELETE FROM attempts WHERE user_id = ?", (user_id,))
    return RedirectResponse(url=f"{back}?notice=reset_ok", status_code=303)


@router.post("/users/{user_id}/delete")
async def admin_delete_user(
    request: Request,
    user_id: int,
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    if user_id == admin["id"]:
        return RedirectResponse(url="/admin/users?error=self_delete", status_code=303)
    with db_session() as conn:
        target = conn.execute("SELECT id, role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        if target["role"] == "admin":
            admin_count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin'"
            ).fetchone()[0]
            if admin_count <= 1:
                return RedirectResponse(url="/admin/users?error=last_admin", status_code=303)
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return RedirectResponse(url="/admin/users?notice=deleted", status_code=303)


@router.post("/users/{user_id}/courses/{course_id}/visibility")
async def admin_toggle_user_course_visibility(
    request: Request,
    user_id: int,
    course_id: int,
    action: str = Form(default=""),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        if action == "assign":
            conn.execute(
                "DELETE FROM user_course_hidden WHERE user_id = ? AND course_id = ?",
                (user_id, course_id),
            )
            conn.execute(
                "INSERT OR IGNORE INTO user_course_assigned (user_id, course_id) VALUES (?, ?)",
                (user_id, course_id),
            )
        elif action == "remove":
            conn.execute(
                "INSERT OR IGNORE INTO user_course_hidden (user_id, course_id) VALUES (?, ?)",
                (user_id, course_id),
            )
            conn.execute(
                "DELETE FROM user_course_assigned WHERE user_id = ? AND course_id = ?",
                (user_id, course_id),
            )
        else:
            exists = conn.execute(
                "SELECT 1 FROM user_course_hidden WHERE user_id = ? AND course_id = ?",
                (user_id, course_id),
            ).fetchone()
            if exists:
                conn.execute(
                    "DELETE FROM user_course_hidden WHERE user_id = ? AND course_id = ?",
                    (user_id, course_id),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO user_course_assigned (user_id, course_id) VALUES (?, ?)",
                    (user_id, course_id),
                )
            else:
                conn.execute(
                    "INSERT INTO user_course_hidden (user_id, course_id) VALUES (?, ?)",
                    (user_id, course_id),
                )
                conn.execute(
                    "DELETE FROM user_course_assigned WHERE user_id = ? AND course_id = ?",
                    (user_id, course_id),
                )
    return RedirectResponse(url=f"/admin/users/{user_id}", status_code=303)


@router.post("/users/{user_id}/categories/{cat_id}/assign")
async def admin_user_category_assign(
    request: Request,
    user_id: int,
    cat_id: int,
    action: str = Form(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        course_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM courses WHERE category_id = ?", (cat_id,)
            ).fetchall()
        ]
        for cid in course_ids:
            if action == "assign":
                conn.execute(
                    "DELETE FROM user_course_hidden WHERE user_id = ? AND course_id = ?",
                    (user_id, cid),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO user_course_assigned (user_id, course_id) VALUES (?, ?)",
                    (user_id, cid),
                )
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO user_course_hidden (user_id, course_id) VALUES (?, ?)",
                    (user_id, cid),
                )
                conn.execute(
                    "DELETE FROM user_course_assigned WHERE user_id = ? AND course_id = ?",
                    (user_id, cid),
                )
    notice = "cat_assigned" if action == "assign" else "cat_removed"
    return RedirectResponse(url=f"/admin/users/{user_id}?notice={notice}", status_code=303)


def _fmt_score(val: float | None) -> str | None:
    if val is None:
        return None
    rounded = round(float(val), 1)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.1f}"


def _fmt_dt(raw: str | None) -> str:
    if not raw:
        return "—"
    # Input: YYYY-MM-DD HH:MM:SS -> DD.MM.YYYY HH:MM
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}:\d{2})", raw)
    if m:
        return f"{m.group(3)}.{m.group(2)}.{m.group(1)} {m.group(4)}"
    return raw


@router.get("/progress", response_class=HTMLResponse)
async def admin_progress(
    request: Request,
    course_id: str = Query(default=""),
    group_id: str = Query(default=""),
    status: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    admin: dict[str, Any] = Depends(require_admin),
):
    cid = _parse_optional_int(course_id)
    gid = _parse_optional_int(group_id)
    where_sql, params = _progress_where(
        cid, status, date_from, date_to, q.strip(), group_id=gid
    )
    offset = (page - 1) * PAGE_SIZE

    with db_session() as conn:
        courses = conn.execute(
            "SELECT id, title FROM courses ORDER BY title COLLATE NOCASE ASC"
        ).fetchall()
        groups = conn.execute(
            "SELECT id, name FROM groups ORDER BY name COLLATE NOCASE ASC"
        ).fetchall()
        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM attempts a
            JOIN users u ON u.id = a.user_id
            JOIN courses c ON c.id = a.course_id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT a.*, u.name AS user_name, u.email AS user_email, u.provider,
                   c.title AS course_title, c.slug AS course_slug,
                   COUNT(i.id) AS total_questions,
                   COALESCE(SUM(CASE WHEN i.result = 'correct' THEN 1 ELSE 0 END), 0) AS correct_questions
            FROM attempts a
            JOIN users u ON u.id = a.user_id
            JOIN courses c ON c.id = a.course_id
            LEFT JOIN interactions i ON i.attempt_id = a.id
            WHERE {where_sql}
            GROUP BY a.id
            ORDER BY a.last_activity_at DESC, a.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, PAGE_SIZE, offset],
        ).fetchall()

    attempts = []
    for r in rows:
        d = dict(r)
        d["time_fmt"] = format_time_12(int(d.get("total_time_sec") or 0))
        d["score_fmt"] = _fmt_score(d.get("score_raw"))
        d["score_max_fmt"] = _fmt_score(d.get("score_max"))
        if d.get("score_raw") is not None:
            s_max = float(d.get("score_max") or 100.0) or 100.0
            d["score_pct"] = max(0, min(100, round((float(d["score_raw"]) / s_max) * 100)))
        else:
            d["score_pct"] = None
        d["started_fmt"] = _fmt_dt(d.get("started_at"))
        d["activity_fmt"] = _fmt_dt(d.get("last_activity_at"))
        d["completed_fmt"] = _fmt_dt(d.get("completed_at")) if d.get("completed_at") else None
        attempts.append(d)

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    return request.app.state.templates.TemplateResponse(
        request,
        "admin/progress.html",
        {
            "user": admin,
            "attempts": attempts,
            "courses": [dict(c) for c in courses],
            "groups": [dict(g) for g in groups],
            "course_id": cid,
            "group_id": gid,
            "status": status,
            "date_from": date_from,
            "date_to": date_to,
            "q": q,
            "page": page,
            "total_pages": total_pages,
            "total": total,
        },
    )


def _fetch_progress_export_data(
    course_id: int | None,
    group_id: int | None,
    status: str,
    date_from: str,
    date_to: str,
    q: str,
) -> tuple[list[str], list[list[Any]]]:
    where_sql, params = _progress_where(
        course_id, status, date_from, date_to, q.strip(), group_id=group_id
    )
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT a.id, u.name, u.provider, u.email, c.title, a.course_version,
                   a.attempt_no, a.completion_status, a.success_status,
                   a.score_raw, a.started_at, a.last_activity_at, a.completed_at, a.total_time_sec
            FROM attempts a
            JOIN users u ON u.id = a.user_id
            JOIN courses c ON c.id = a.course_id
            WHERE {where_sql}
            ORDER BY a.last_activity_at DESC, a.id DESC
            """,
            params,
        ).fetchall()

    headers = [
        "attempt_id",
        "Пользователь",
        "Провайдер",
        "Email",
        "Курс",
        "Версия курса",
        "Попытка",
        "Статус прохождения",
        "Успешность",
        "Балл",
        "Начато",
        "Последняя активность",
        "Завершено",
        "Затраченное время",
    ]
    export_rows = [
        [
            r["id"],
            r["name"],
            r["provider"],
            r["email"] or "",
            r["title"],
            r["course_version"],
            r["attempt_no"],
            r["completion_status"],
            r["success_status"],
            r["score_raw"],
            r["started_at"],
            r["last_activity_at"],
            r["completed_at"] or "",
            format_time_12(int(r["total_time_sec"] or 0)),
        ]
        for r in rows
    ]
    return headers, export_rows


@router.get("/progress.csv")
async def admin_progress_csv(
    course_id: str = Query(default=""),
    group_id: str = Query(default=""),
    status: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    q: str = Query(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    headers, rows = _fetch_progress_export_data(
        _parse_optional_int(course_id),
        _parse_optional_int(group_id),
        status,
        date_from,
        date_to,
        q,
    )
    return _csv_response("progress.csv", headers, rows)


@router.get("/progress.xlsx")
async def admin_progress_xlsx(
    course_id: str = Query(default=""),
    group_id: str = Query(default=""),
    status: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    q: str = Query(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    headers, rows = _fetch_progress_export_data(
        _parse_optional_int(course_id),
        _parse_optional_int(group_id),
        status,
        date_from,
        date_to,
        q,
    )
    return _xlsx_response("progress.xlsx", "Прогресс", headers, rows)


def _fetch_attempt_export_data(attempt_id: int) -> tuple[list[str], list[list[Any]]]:
    with db_session() as conn:
        att = conn.execute("SELECT id FROM attempts WHERE id = ?", (attempt_id,)).fetchone()
        if not att:
            raise HTTPException(status_code=404, detail="Попытка не найдена")
        rows = conn.execute(
            "SELECT * FROM interactions WHERE attempt_id = ? ORDER BY idx ASC",
            (attempt_id,),
        ).fetchall()

    headers = [
        "№",
        "ID вопроса",
        "Текст вопроса",
        "Тип",
        "Ответ пользователя",
        "Правильный ответ",
        "Результат",
        "Вес",
        "Время на вопрос",
        "Отметка времени",
    ]
    export_rows = [
        [
            r["idx"] + 1,
            r["interaction_id"],
            r["description"] or "",
            r["type"],
            r["learner_response"],
            r["correct_response"] or "",
            r["result"],
            r["weighting"],
            r["latency"] or "",
            r["timestamp"] or "",
        ]
        for r in rows
    ]
    return headers, export_rows


@router.get("/attempts/{attempt_id}.csv")
async def admin_attempt_csv(
    attempt_id: int,
    admin: dict[str, Any] = Depends(require_admin),
):
    headers, rows = _fetch_attempt_export_data(attempt_id)
    return _csv_response(f"attempt_{attempt_id}_interactions.csv", headers, rows)


@router.get("/attempts/{attempt_id}.xlsx")
async def admin_attempt_xlsx(
    attempt_id: int,
    admin: dict[str, Any] = Depends(require_admin),
):
    headers, rows = _fetch_attempt_export_data(attempt_id)
    return _xlsx_response(
        f"attempt_{attempt_id}_interactions.xlsx",
        f"Попытка {attempt_id}",
        headers,
        rows,
    )


_TYPE_LABELS = {
    "choice": "Выбор ответа",
    "true-false": "Верно / Неверно",
    "matching": "Соответствие",
    "sequencing": "Последовательность",
    "fill-in": "Ввод текста",
    "long-fill-in": "Развёрнутый ответ",
    "likert": "Шкала оценки",
    "numeric": "Число",
    "performance": "Действие",
    "other": "Другое",
}


def _clean_scorm_token(token: str) -> str:
    t = token.strip()
    if not t or t.lower() == "none" or re.match(r"^\d+_none$", t, re.IGNORECASE):
        return "не выбрано"
    # Compact iSpring internal IDs like 0________9 -> 0·9
    t = re.sub(r"^(\d+)_{2,}(\d+)$", r"\1·\2", t)
    return t


def _format_interaction_items(raw: str | None, itype: str) -> list[str]:
    if raw is None or raw.strip() == "":
        return []
    parts = [p for p in raw.split("[,]") if p.strip() != ""]
    if not parts:
        return [raw.strip()]

    formatted: list[str] = []
    for part in parts:
        if "[.]" in part:
            left, right = part.split("[.]", 1)
            formatted.append(f"{_clean_scorm_token(left)} → {_clean_scorm_token(right)}")
        elif itype == "true-false":
            low = part.strip().lower()
            if low in ("t", "true"):
                formatted.append("Верно")
            elif low in ("f", "false"):
                formatted.append("Неверно")
            else:
                formatted.append(_clean_scorm_token(part))
        else:
            formatted.append(_clean_scorm_token(part))
    return formatted


_LZ_KEY_STR = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
_LZ_KEY_REV = {ch: idx for idx, ch in enumerate(_LZ_KEY_STR)}


def _lz_decompress_base64(encoded: str) -> str | None:
    if not encoded:
        return ""
    length = len(encoded)
    if any(ch not in _LZ_KEY_REV for ch in encoded):
        return None
    try:
        dictionary: list[Any] = [0, 1, 2]
        enlarge_in = 4
        dict_size = 4
        num_bits = 3
        result: list[str] = []
        data_val = _LZ_KEY_REV[encoded[0]]
        data_pos = 32
        data_idx = 1

        def read_bits(n: int) -> int:
            nonlocal data_val, data_pos, data_idx
            bits = 0
            maxpower = 1 << n
            power = 1
            while power != maxpower:
                resb = data_val & data_pos
                data_pos >>= 1
                if data_pos == 0:
                    data_pos = 32
                    data_val = _LZ_KEY_REV[encoded[data_idx]] if data_idx < length else 0
                    data_idx += 1
                if resb > 0:
                    bits |= power
                power <<= 1
            return bits

        nxt = read_bits(2)
        if nxt == 0:
            c = chr(read_bits(8))
        elif nxt == 1:
            c = chr(read_bits(16))
        elif nxt == 2:
            return ""
        else:
            return None

        dictionary.append(c)
        w = c
        result.append(c)

        while True:
            if data_idx > length:
                return "".join(result)
            cc = read_bits(num_bits)
            if cc == 0:
                dictionary.append(chr(read_bits(8)))
                cc = dict_size
                dict_size += 1
                enlarge_in -= 1
            elif cc == 1:
                dictionary.append(chr(read_bits(16)))
                cc = dict_size
                dict_size += 1
                enlarge_in -= 1
            elif cc == 2:
                return "".join(result)

            if enlarge_in == 0:
                enlarge_in = 1 << num_bits
                num_bits += 1

            if cc < len(dictionary):
                entry = dictionary[cc]
            elif cc == dict_size:
                entry = w + w[0]
            else:
                return None

            result.append(entry)
            dictionary.append(w + entry[0])
            dict_size += 1
            enlarge_in -= 1
            w = entry
            if enlarge_in == 0:
                enlarge_in = 1 << num_bits
                num_bits += 1
    except Exception:
        return None


def _parse_suspend_data(raw: str | None) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {"raw": "", "pretty": "", "decoded": False, "summary": []}

    parsed_obj: Any = None
    decoded_from_lz = False

    if text.startswith("{") or text.startswith("["):
        try:
            parsed_obj = json.loads(text)
        except json.JSONDecodeError:
            parsed_obj = None

    if parsed_obj is None:
        lz_text = _lz_decompress_base64(text)
        if lz_text and (lz_text.startswith("{") or lz_text.startswith("[")):
            try:
                parsed_obj = json.loads(lz_text)
                decoded_from_lz = True
            except json.JSONDecodeError:
                parsed_obj = None

    summary: list[tuple[str, str]] = []
    if isinstance(parsed_obj, dict):
        v = parsed_obj.get("v")
        all_slides = parsed_obj.get("V")
        if isinstance(v, list) and isinstance(all_slides, list) and len(all_slides) > 0:
            pct = round((len(v) / len(all_slides)) * 100)
            summary.append(("Просмотрено слайдов", f"{len(v)} из {len(all_slides)} ({pct}%)"))
        elif isinstance(v, list):
            summary.append(("Просмотрено слайдов", str(len(v))))

        last_slide = parsed_obj.get("l")
        if isinstance(last_slide, int):
            summary.append(("Последний слайд", f"№{last_slide + 1}"))

        pretty = json.dumps(parsed_obj, ensure_ascii=False, indent=2)
    elif parsed_obj is not None:
        pretty = json.dumps(parsed_obj, ensure_ascii=False, indent=2)
    else:
        pretty = text

    return {
        "raw": text,
        "pretty": pretty,
        "decoded": decoded_from_lz or (parsed_obj is not None),
        "compressed": decoded_from_lz,
        "summary": summary,
    }


@router.get("/attempts/{attempt_id}", response_class=HTMLResponse)
async def admin_attempt_detail(
    request: Request,
    attempt_id: int,
    admin: dict[str, Any] = Depends(require_admin),
):
    with db_session() as conn:
        att = conn.execute(
            """
            SELECT a.*, u.name AS user_name, u.email AS user_email, u.provider,
                   c.title AS course_title, c.slug AS course_slug, c.scorm_version
            FROM attempts a
            JOIN users u ON u.id = a.user_id
            JOIN courses c ON c.id = a.course_id
            WHERE a.id = ?
            """,
            (attempt_id,),
        ).fetchone()
        if not att:
            raise HTTPException(status_code=404, detail="Попытка не найдена")

        interactions = conn.execute(
            "SELECT * FROM interactions WHERE attempt_id = ? ORDER BY idx ASC",
            (attempt_id,),
        ).fetchall()

    att_dict = dict(att)
    att_dict["time_fmt"] = format_time_12(int(att_dict.get("total_time_sec") or 0))
    try:
        raw_cmi_pretty = json.dumps(
            json.loads(att_dict.get("cmi_json") or "{}"),
            ensure_ascii=False,
            indent=2,
        )
    except json.JSONDecodeError:
        raw_cmi_pretty = att_dict.get("cmi_json") or "{}"

    formatted_interactions = []
    for row in interactions:
        d = dict(row)
        itype = (d.get("type") or "").lower()
        d["type_label"] = _TYPE_LABELS.get(itype, d.get("type") or "—")
        d["user_items"] = _format_interaction_items(d.get("learner_response"), itype)
        d["correct_items"] = _format_interaction_items(d.get("correct_response"), itype)
        formatted_interactions.append(d)

    suspend_info = _parse_suspend_data(att_dict.get("suspend_data"))

    return request.app.state.templates.TemplateResponse(
        request,
        "admin/attempt_detail.html",
        {
            "user": admin,
            "attempt": att_dict,
            "interactions": formatted_interactions,
            "raw_cmi_pretty": raw_cmi_pretty,
            "suspend_info": suspend_info,
        },
    )


@router.get("/groups", response_class=HTMLResponse)
async def admin_groups(
    request: Request,
    error: str | None = Query(default=None),
    admin: dict[str, Any] = Depends(require_admin),
):
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM groups ORDER BY name COLLATE NOCASE ASC, id ASC"
        ).fetchall()
        groups = []
        for g in rows:
            d = dict(g)
            g_id = d["id"]
            members_cnt = conn.execute(
                "SELECT COUNT(*) FROM group_members WHERE group_id = ?", (g_id,)
            ).fetchone()[0]
            c_rows = conn.execute(
                "SELECT course_id FROM group_courses WHERE group_id = ?", (g_id,)
            ).fetchall()
            c_ids = [r["course_id"] for r in c_rows]
            courses_cnt = len(c_ids)

            completion_pct = 0
            avg_score_fmt = "—"
            if members_cnt > 0 and courses_cnt > 0:
                ph = ",".join("?" for _ in c_ids)
                done_pairs = conn.execute(
                    f"""
                    SELECT COUNT(*) FROM (
                        SELECT DISTINCT gm.user_id, a.course_id
                        FROM group_members gm
                        JOIN attempts a ON a.user_id = gm.user_id
                        WHERE gm.group_id = ?
                          AND a.course_id IN ({ph})
                          AND (a.completed_at IS NOT NULL OR a.completion_status = 'completed' OR a.success_status = 'passed')
                    )
                    """,
                    [g_id, *c_ids],
                ).fetchone()[0]
                completion_pct = round((done_pairs / (members_cnt * courses_cnt)) * 100)

                avg_row = conn.execute(
                    f"""
                    SELECT AVG(a.score_raw) AS avg_s
                    FROM group_members gm
                    JOIN attempts a ON a.user_id = gm.user_id
                    WHERE gm.group_id = ? AND a.course_id IN ({ph}) AND a.score_raw IS NOT NULL
                    """,
                    [g_id, *c_ids],
                ).fetchone()
                if avg_row and avg_row["avg_s"] is not None:
                    avg_score_fmt = _fmt_score(avg_row["avg_s"]) or "—"

            d["members_count"] = members_cnt
            d["courses_count"] = courses_cnt
            d["completion_pct"] = completion_pct
            d["avg_score_fmt"] = avg_score_fmt
            groups.append(d)

    return request.app.state.templates.TemplateResponse(
        request,
        "admin/groups.html",
        {"user": admin, "groups": groups, "error": error},
    )


@router.post("/groups/create")
async def admin_create_group(
    request: Request,
    name: str = Form(...),
    description: str = Form(default=""),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    clean_name = name.strip()
    if not clean_name:
        return RedirectResponse(url="/admin/groups?error=empty_name", status_code=303)
    with db_session() as conn:
        exists = conn.execute(
            "SELECT id FROM groups WHERE name = ?", (clean_name,)
        ).fetchone()
        if exists:
            return RedirectResponse(url="/admin/groups?error=duplicate", status_code=303)
        cur = conn.execute(
            "INSERT INTO groups (name, description) VALUES (?, ?)",
            (clean_name, description.strip()),
        )
        new_id = int(cur.lastrowid)
    return RedirectResponse(url=f"/admin/groups/{new_id}", status_code=303)


@router.get("/groups/{group_id}", response_class=HTMLResponse)
async def admin_group_detail(
    request: Request,
    group_id: int,
    admin: dict[str, Any] = Depends(require_admin),
):
    with db_session() as conn:
        group = conn.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
        if not group:
            raise HTTPException(status_code=404, detail="Группа не найдена")

        all_courses = conn.execute(
            "SELECT id, title, scorm_version, is_published FROM courses ORDER BY title COLLATE NOCASE ASC"
        ).fetchall()
        assigned_ids = {
            r["course_id"]
            for r in conn.execute(
                "SELECT course_id FROM group_courses WHERE group_id = ?", (group_id,)
            ).fetchall()
        }

        members_rows = conn.execute(
            """
            SELECT u.id, u.name, u.email, u.provider, gm.added_at
            FROM group_members gm
            JOIN users u ON u.id = gm.user_id
            WHERE gm.group_id = ?
            ORDER BY u.name COLLATE NOCASE ASC
            """,
            (group_id,),
        ).fetchall()
        member_ids = {r["id"] for r in members_rows}

        all_users = conn.execute(
            "SELECT id, name, email, provider FROM users ORDER BY name COLLATE NOCASE ASC"
        ).fetchall()
        available_users = [dict(u) for u in all_users if u["id"] not in member_ids]

        managers_rows = conn.execute(
            """
            SELECT u.id, u.name, u.email, u.provider, gman.assigned_at
            FROM group_managers gman
            JOIN users u ON u.id = gman.user_id
            WHERE gman.group_id = ?
            ORDER BY u.name COLLATE NOCASE ASC
            """,
            (group_id,),
        ).fetchall()
        manager_ids = {r["id"] for r in managers_rows}
        all_managers = conn.execute(
            "SELECT id, name, email, provider FROM users WHERE role = 'manager' ORDER BY name COLLATE NOCASE ASC"
        ).fetchall()
        available_managers = [dict(u) for u in all_managers if u["id"] not in manager_ids]

        members = []
        c_list = list(assigned_ids)
        total_c = len(c_list)
        for m in members_rows:
            md = dict(m)
            done_c = 0
            avg_s = None
            if total_c > 0:
                ph = ",".join("?" for _ in c_list)
                done_c = conn.execute(
                    f"""
                    SELECT COUNT(DISTINCT course_id)
                    FROM attempts
                    WHERE user_id = ? AND course_id IN ({ph})
                      AND (completed_at IS NOT NULL OR completion_status = 'completed' OR success_status = 'passed')
                    """,
                    [md["id"], *c_list],
                ).fetchone()[0]
                avg_row = conn.execute(
                    f"""
                    SELECT AVG(score_raw) AS avg_s
                    FROM attempts
                    WHERE user_id = ? AND course_id IN ({ph}) AND score_raw IS NOT NULL
                    """,
                    [md["id"], *c_list],
                ).fetchone()
                if avg_row and avg_row["avg_s"] is not None:
                    avg_s = _fmt_score(avg_row["avg_s"])
            md["done_courses"] = done_c
            md["total_courses"] = total_c
            md["pct"] = round((done_c / total_c) * 100) if total_c > 0 else 0
            md["avg_score_fmt"] = avg_s or "—"
            members.append(md)

    return request.app.state.templates.TemplateResponse(
        request,
        "admin/group_detail.html",
        {
            "user": admin,
            "group": dict(group),
            "courses": [dict(c) for c in all_courses],
            "assigned_ids": assigned_ids,
            "members": members,
            "available_users": available_users,
            "managers": [dict(r) for r in managers_rows],
            "available_managers": available_managers,
        },
    )


@router.post("/groups/{group_id}/meta")
async def admin_update_group_meta(
    request: Request,
    group_id: int,
    name: str = Form(...),
    description: str = Form(default=""),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Название группы не может быть пустым")
    with db_session() as conn:
        conn.execute(
            "UPDATE groups SET name = ?, description = ? WHERE id = ?",
            (clean_name, description.strip(), group_id),
        )
    return RedirectResponse(url=f"/admin/groups/{group_id}", status_code=303)


@router.post("/groups/{group_id}/courses")
async def admin_set_group_courses(
    request: Request,
    group_id: int,
    csrf_token: str = Form(default=""),
    course_ids: list[int] = Form(default=[]),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        conn.execute("DELETE FROM group_courses WHERE group_id = ?", (group_id,))
        for cid in course_ids:
            conn.execute(
                "INSERT OR IGNORE INTO group_courses (group_id, course_id) VALUES (?, ?)",
                (group_id, cid),
            )
    return RedirectResponse(url=f"/admin/groups/{group_id}", status_code=303)


@router.post("/groups/{group_id}/members/add")
async def admin_add_group_member(
    request: Request,
    group_id: int,
    user_id: int = Form(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO group_members (group_id, user_id) VALUES (?, ?)",
            (group_id, user_id),
        )
    return RedirectResponse(url=f"/admin/groups/{group_id}", status_code=303)


@router.post("/groups/{group_id}/members/{user_id}/remove")
async def admin_remove_group_member(
    request: Request,
    group_id: int,
    user_id: int,
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        conn.execute(
            "DELETE FROM group_members WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
    return RedirectResponse(url=f"/admin/groups/{group_id}", status_code=303)


@router.post("/groups/{group_id}/managers/add")
async def admin_add_group_manager(
    request: Request,
    group_id: int,
    user_id: int = Form(...),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        target = conn.execute(
            "SELECT id, role FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if not target or target["role"] != "manager":
            raise HTTPException(
                status_code=400, detail="Назначить руководителем можно только пользователя с ролью «Руководитель»"
            )
        conn.execute(
            "INSERT OR IGNORE INTO group_managers (group_id, user_id) VALUES (?, ?)",
            (group_id, user_id),
        )
    return RedirectResponse(url=f"/admin/groups/{group_id}", status_code=303)


@router.post("/groups/{group_id}/managers/{user_id}/remove")
async def admin_remove_group_manager(
    request: Request,
    group_id: int,
    user_id: int,
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        conn.execute(
            "DELETE FROM group_managers WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
    return RedirectResponse(url=f"/admin/groups/{group_id}", status_code=303)


@router.post("/groups/{group_id}/delete")
async def admin_delete_group(
    request: Request,
    group_id: int,
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    with db_session() as conn:
        conn.execute("DELETE FROM groups WHERE id = ?", (group_id,))
    return RedirectResponse(url="/admin/groups", status_code=303)


ALLOWED_THEME_LOGO_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".svg"}
ALLOWED_THEME_BG_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


async def _save_theme_upload(
    file: UploadFile | None,
    prefix: str,
    old_filename: str,
    allowed_exts: set[str],
    max_bytes: int,
) -> tuple[str, str | None]:
    if not file or not file.filename:
        return old_filename, None
    ext = "." + file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in allowed_exts:
        await file.close()
        return old_filename, f"Недопустимый формат файла ({ext or 'без расширения'})"
    raw = await file.read(max_bytes + 1)
    await file.close()
    if len(raw) > max_bytes:
        return old_filename, "Размер изображения слишком большой (максимум 5 МБ)"
    theme_dir = get_settings().data_dir / "theme"
    theme_dir.mkdir(parents=True, exist_ok=True)
    new_name = f"{prefix}_{uuid.uuid4().hex[:8]}{ext}"
    (theme_dir / new_name).write_bytes(raw)
    if old_filename and old_filename != new_name:
        (theme_dir / old_filename).unlink(missing_ok=True)
    return new_name, None


@router.get("/appearance", response_class=HTMLResponse)
async def admin_appearance(
    request: Request,
    saved: int | None = Query(default=None),
    error: str | None = Query(default=None),
    admin: dict[str, Any] = Depends(require_admin),
):
    return request.app.state.templates.TemplateResponse(
        request,
        "admin/appearance.html",
        {
            "user": admin,
            "appearance": get_appearance(),
            "saved": saved,
            "error": error,
        },
    )


@router.post("/appearance")
async def admin_save_appearance(
    request: Request,
    brand_name: str = Form(default=""),
    hero_title: str = Form(default="Доступные курсы"),
    hero_subtitle: str = Form(default=""),
    footer_contacts: str = Form(default=""),
    color_scheme: str = Form(default="light"),
    accent_color: str = Form(default="#1f56c9"),
    bg_style: str = Form(default="metallic"),
    header_style: str = Form(default="light"),
    card_style: str = Form(default="elevated"),
    card_density: str = Form(default="normal"),
    show_scores: str | None = Form(default=None),
    show_time: str | None = Form(default=None),
    remove_logo: str | None = Form(default=None),
    remove_hero_bg: str | None = Form(default=None),
    logo: UploadFile | None = File(default=None),
    hero_bg: UploadFile | None = File(default=None),
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    cur = get_appearance()
    theme_dir = get_settings().data_dir / "theme"

    logo_image = cur.get("logo_image") or ""
    if remove_logo:
        if logo_image:
            (theme_dir / logo_image).unlink(missing_ok=True)
        logo_image = ""
    logo_image, err1 = await _save_theme_upload(
        logo, "logo", logo_image, ALLOWED_THEME_LOGO_EXTS, 3 * 1024 * 1024
    )
    if err1:
        return RedirectResponse(url=f"/admin/appearance?error={quote(err1)}", status_code=303)

    hero_bg_image = cur.get("hero_bg_image") or ""
    if remove_hero_bg:
        if hero_bg_image:
            (theme_dir / hero_bg_image).unlink(missing_ok=True)
        hero_bg_image = ""
    hero_bg_image, err2 = await _save_theme_upload(
        hero_bg, "hero", hero_bg_image, ALLOWED_THEME_BG_EXTS, MAX_COVER_BYTES
    )
    if err2:
        return RedirectResponse(url=f"/admin/appearance?error={quote(err2)}", status_code=303)

    save_appearance(
        {
            "brand_name": brand_name,
            "logo_image": logo_image,
            "hero_title": hero_title,
            "hero_subtitle": hero_subtitle,
            "hero_bg_image": hero_bg_image,
            "footer_contacts": footer_contacts,
            "color_scheme": color_scheme,
            "accent_color": accent_color,
            "bg_style": bg_style,
            "header_style": header_style,
            "card_style": card_style,
            "card_density": card_density,
            "show_scores": show_scores is not None,
            "show_time": show_time is not None,
        }
    )
    return RedirectResponse(url="/admin/appearance?saved=1", status_code=303)


@router.post("/appearance/reset")
async def admin_reset_appearance(
    request: Request,
    csrf_token: str = Form(default=""),
    admin: dict[str, Any] = Depends(require_admin),
):
    verify_csrf(request, admin, form_token=csrf_token)
    cur = get_appearance()
    theme_dir = get_settings().data_dir / "theme"
    for key in ("logo_image", "hero_bg_image"):
        fname = cur.get(key) or ""
        if fname:
            (theme_dir / fname).unlink(missing_ok=True)
    reset_appearance()
    return RedirectResponse(url="/admin/appearance?saved=1", status_code=303)
