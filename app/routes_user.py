from __future__ import annotations

import json
import mimetypes
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from app.auth.session import require_user, verify_csrf
from app.config import get_settings
from app.db import db_session
from app.scorm.cmi_parser import format_time_12, format_time_2004, parse_cmi_state

router = APIRouter()

MAX_COMMIT_BYTES = 1024 * 1024  # 1 MiB
RATE_LIMIT_WINDOW_SEC = 60.0
RATE_LIMIT_MAX_COMMITS = 60
_commit_timestamps: dict[tuple[int, int], deque[float]] = defaultdict(deque)


def _check_commit_rate_limit(user_id: int, attempt_id: int) -> None:
    now = time.monotonic()
    if len(_commit_timestamps) > 2000:
        stale_keys = [
            k for k, dq in _commit_timestamps.items()
            if not dq or now - dq[-1] > RATE_LIMIT_WINDOW_SEC
        ]
        for k in stale_keys:
            _commit_timestamps.pop(k, None)
    key = (user_id, attempt_id)
    q = _commit_timestamps[key]
    while q and now - q[0] > RATE_LIMIT_WINDOW_SEC:
        q.popleft()
    if len(q) >= RATE_LIMIT_MAX_COMMITS:
        raise HTTPException(status_code=429, detail="Слишком частые запросы сохранения")
    q.append(now)


def _fmt_score(val: float | None) -> str | None:
    if val is None:
        return None
    if val == int(val):
        return str(int(val))
    return f"{val:.1f}"


def _is_course_completed(attempt: dict[str, Any] | None) -> bool:
    if not attempt:
        return False
    return (
        attempt.get("completed_at") is not None
        or attempt.get("completion_status") == "completed"
        or attempt.get("success_status") == "passed"
    )


_COURSE_ACCESS_FILTER = """
    c.is_published = 1
    AND h.user_id IS NULL
    AND (
        c.auto_assign = 1
        OR ua.user_id IS NOT NULL
        OR EXISTS (
            SELECT 1 FROM group_courses gc
            JOIN group_members gm ON gm.group_id = gc.group_id
            WHERE gc.course_id = c.id AND gm.user_id = ?
        )
    )
"""


def _get_visible_course(conn: Any, slug: str, user_id: int) -> dict[str, Any]:
    row = conn.execute(
        f"""
        SELECT c.*
        FROM courses c
        LEFT JOIN user_course_hidden h ON h.course_id = c.id AND h.user_id = ?
        LEFT JOIN user_course_assigned ua ON ua.course_id = c.id AND ua.user_id = ?
        WHERE c.slug = ? AND {_COURSE_ACCESS_FILTER}
        """,
        (user_id, user_id, slug, user_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Курс не найден")

    course_dir = get_settings().courses_dir / row["slug"]
    if not course_dir.is_dir():
        raise HTTPException(status_code=404, detail="Файлы курса не найдены")
    return dict(row)


def _get_or_create_current_attempt(
    conn: Any, user_id: int, course: dict[str, Any]
) -> dict[str, Any]:
    latest = conn.execute(
        """
        SELECT * FROM attempts
        WHERE user_id = ? AND course_id = ?
        ORDER BY attempt_no DESC, id DESC
        LIMIT 1
        """,
        (user_id, course["id"]),
    ).fetchone()

    if latest:
        return dict(latest)

    cur = conn.execute(
        """
        INSERT INTO attempts (user_id, course_id, course_version, attempt_no)
        VALUES (?, ?, ?, 1)
        """,
        (user_id, course["id"], course["version"]),
    )
    created = conn.execute(
        "SELECT * FROM attempts WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return dict(created)


def _create_new_attempt(
    conn: Any, user_id: int, course: dict[str, Any]
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT COALESCE(MAX(attempt_no), 0) AS max_no FROM attempts WHERE user_id = ? AND course_id = ?",
        (user_id, course["id"]),
    ).fetchone()
    next_no = int(row["max_no"]) + 1
    cur = conn.execute(
        """
        INSERT INTO attempts (user_id, course_id, course_version, attempt_no)
        VALUES (?, ?, ?, ?)
        """,
        (user_id, course["id"], course["version"], next_no),
    )
    created = conn.execute(
        "SELECT * FROM attempts WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return dict(created)


def _build_initial_attempt_payload(
    attempt: dict[str, Any], user: dict[str, Any], course: dict[str, Any]
) -> dict[str, Any]:
    try:
        cmi = json.loads(attempt.get("cmi_json") or "{}")
        if not isinstance(cmi, dict):
            cmi = {}
    except json.JSONDecodeError:
        cmi = {}

    if attempt.get("location"):
        if course["scorm_version"] == "2004":
            cmi.setdefault("cmi.location", attempt["location"])
        else:
            cmi.setdefault("cmi.core.lesson_location", attempt["location"])
    if attempt.get("suspend_data"):
        cmi.setdefault("cmi.suspend_data", attempt["suspend_data"])

    total_sec = int(attempt.get("total_time_sec") or 0)
    return {
        "attempt_id": attempt["id"],
        "attempt_no": attempt["attempt_no"],
        "scorm_version": course["scorm_version"],
        "student_id": str(user["id"]),
        "student_name": user["name"],
        "cmi": cmi,
        "total_time_12": format_time_12(total_sec),
        "total_time_2004": format_time_2004(total_sec),
        "commit_url": f"/api/attempts/{attempt['id']}/commit",
        "csrf_token": user["csrf_token"],
    }


@router.get("/healthz")
async def healthz():
    return {"status": "ok"}


@router.get("/", response_class=HTMLResponse)
async def course_list(request: Request, user: dict[str, Any] = Depends(require_user)):
    if user.get("is_blocked"):
        return request.app.state.templates.TemplateResponse(
            request, "blocked.html", {"user": user}
        )
    courses_dir = get_settings().courses_dir
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, cat.name AS category_name, cat.sort_order AS category_sort_order
            FROM courses c
            LEFT JOIN categories cat ON cat.id = c.category_id
            LEFT JOIN user_course_hidden h ON h.course_id = c.id AND h.user_id = ?
            LEFT JOIN user_course_assigned ua ON ua.course_id = c.id AND ua.user_id = ?
            WHERE {_COURSE_ACCESS_FILTER}
            ORDER BY CASE WHEN c.category_id IS NULL THEN 1 ELSE 0 END ASC,
                     COALESCE(cat.sort_order, 999999) ASC,
                     COALESCE(cat.name, '') COLLATE NOCASE ASC,
                     c.sort_order ASC,
                     c.title COLLATE NOCASE ASC,
                     c.id ASC
            """,
            (user["id"], user["id"], user["id"]),
        ).fetchall()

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
            (user["id"],),
        ).fetchall()
        latest_by_course = {r["course_id"]: dict(r) for r in latest_attempts_rows}

        items = []
        course_status_by_id: dict[int, str] = {}
        for row in rows:
            course = dict(row)
            if not (courses_dir / course["slug"]).is_dir():
                continue

            att_dict = latest_by_course.get(course["id"])

            if not att_dict or (
                att_dict["completion_status"] == "not attempted"
                and not att_dict["location"]
                and not att_dict["suspend_data"]
                and att_dict["completed_at"] is None
            ):
                status_label = "Не начат"
                status_code = "new"
            elif _is_course_completed(att_dict):
                status_label = "Пройден"
                status_code = "completed"
            else:
                status_label = "В процессе"
                status_code = "in_progress"

            course_status_by_id[course["id"]] = status_code
            items.append(
                {
                    "course": course,
                    "attempt": att_dict,
                    "status_label": status_label,
                    "status_code": status_code,
                    "score_fmt": _fmt_score(att_dict.get("score_raw")) if att_dict else None,
                    "score_max_fmt": _fmt_score(att_dict.get("score_max")) if att_dict else None,
                    "time_fmt": format_time_12(int(att_dict.get("total_time_sec") or 0))
                    if att_dict and int(att_dict.get("total_time_sec") or 0) > 0
                    else None,
                    "group_names": [],
                }
            )

        user_groups_rows = conn.execute(
            """
            SELECT g.id, g.name, g.description
            FROM groups g
            JOIN group_members gm ON gm.group_id = g.id
            WHERE gm.user_id = ?
            ORDER BY g.name COLLATE NOCASE ASC
            """,
            (user["id"],),
        ).fetchall()

        course_to_groups: dict[int, list[str]] = {}
        user_groups: list[dict[str, Any]] = []
        for g in user_groups_rows:
            g_id = g["id"]
            members_cnt = conn.execute(
                "SELECT COUNT(*) FROM group_members WHERE group_id = ?", (g_id,)
            ).fetchone()[0]
            g_courses = conn.execute(
                """
                SELECT c.id, c.title, c.slug
                FROM group_courses gc
                JOIN courses c ON c.id = gc.course_id
                LEFT JOIN user_course_hidden h ON h.course_id = c.id AND h.user_id = ?
                WHERE gc.group_id = ? AND c.is_published = 1 AND h.user_id IS NULL
                ORDER BY c.title COLLATE NOCASE ASC
                """,
                (user["id"], g_id),
            ).fetchall()

            visible_g_courses = [
                dict(c) for c in g_courses if (courses_dir / c["slug"]).is_dir()
            ]
            for c in visible_g_courses:
                course_to_groups.setdefault(c["id"], []).append(g["name"])

            total_c = len(visible_g_courses)
            done_c = sum(
                1 for c in visible_g_courses if course_status_by_id.get(c["id"]) == "completed"
            )
            my_pct = round((done_c / total_c) * 100) if total_c > 0 else 0

            group_pct = 0
            if total_c > 0 and members_cnt > 0:
                c_ids = [c["id"] for c in visible_g_courses]
                placeholders = ",".join("?" for _ in c_ids)
                completed_pairs = conn.execute(
                    f"""
                    SELECT COUNT(*) FROM (
                        SELECT DISTINCT gm.user_id, a.course_id
                        FROM group_members gm
                        JOIN attempts a ON a.user_id = gm.user_id
                        WHERE gm.group_id = ?
                          AND a.course_id IN ({placeholders})
                          AND (a.completed_at IS NOT NULL OR a.completion_status = 'completed' OR a.success_status = 'passed')
                    )
                    """,
                    [g_id, *c_ids],
                ).fetchone()[0]
                group_pct = round((completed_pairs / (members_cnt * total_c)) * 100)

            user_groups.append(
                {
                    "id": g_id,
                    "name": g["name"],
                    "description": g["description"],
                    "members_count": members_cnt,
                    "total_courses": total_c,
                    "done_courses": done_c,
                    "my_pct": my_pct,
                    "group_pct": group_pct,
                    "courses": [
                        {
                            **c,
                            "status_code": course_status_by_id.get(c["id"], "new"),
                        }
                        for c in visible_g_courses
                    ],
                }
            )

        for item in items:
            item["group_names"] = course_to_groups.get(item["course"]["id"], [])

        has_categories = any(item["course"].get("category_id") is not None for item in items)
        category_sections: list[dict[str, Any]] = []
        if has_categories:
            sec_map: dict[Any, dict[str, Any]] = {}
            for item in items:
                cid = item["course"].get("category_id")
                cname = item["course"].get("category_name") or "Прочие курсы"
                if cid not in sec_map:
                    sec_map[cid] = {
                        "id": cid,
                        "name": cname,
                        "is_uncategorized": cid is None,
                        "courses": [],
                    }
                    category_sections.append(sec_map[cid])
                sec_map[cid]["courses"].append(item)

    return request.app.state.templates.TemplateResponse(
        request,
        "index.html",
        {
            "user": user,
            "items": items,
            "has_categories": has_categories,
            "category_sections": category_sections,
            "user_groups": user_groups,
        },
    )


@router.get("/courses/{slug}/play", response_class=HTMLResponse)
async def play_course(
    request: Request,
    slug: str,
    user: dict[str, Any] = Depends(require_user),
):
    if user.get("is_blocked"):
        return request.app.state.templates.TemplateResponse(
            request, "blocked.html", {"user": user}, status_code=403
        )
    with db_session() as conn:
        course = _get_visible_course(conn, slug, user["id"])
        attempt = _get_or_create_current_attempt(conn, user["id"], course)

    boot_data = _build_initial_attempt_payload(attempt, user, course)
    entry_url = f"/content/{course['slug']}/{course['entry_href']}"

    return request.app.state.templates.TemplateResponse(
        request,
        "player.html",
        {
            "user": user,
            "course": course,
            "attempt": attempt,
            "entry_url": entry_url,
            "boot_json": json.dumps(boot_data, ensure_ascii=False),
        },
    )


@router.get("/content/{slug}/{path:path}")
async def serve_course_content(
    slug: str,
    path: str,
    user: dict[str, Any] = Depends(require_user),
):
    if user.get("is_blocked"):
        raise HTTPException(status_code=403, detail="Учётная запись заблокирована")
    with db_session() as conn:
        course = _get_visible_course(conn, slug, user["id"])

    course_root = (get_settings().courses_dir / course["slug"]).resolve()
    rel = path.lstrip("/")
    if not rel or ".." in Path(rel).parts:
        raise HTTPException(status_code=404, detail="Файл не найден")

    target = (course_root / rel).resolve()
    if target != course_root and course_root not in target.parents:
        raise HTTPException(status_code=404, detail="Файл не найден")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")

    media_type, _ = mimetypes.guess_type(str(target))
    return FileResponse(
        path=str(target),
        media_type=media_type or "application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/covers/{filename}")
async def serve_course_cover(
    filename: str,
    user: dict[str, Any] = Depends(require_user),
):
    if "/" in filename or "\\" in filename or ".." in filename or not filename:
        raise HTTPException(status_code=404, detail="Изображение не найдено")
    covers_dir = (get_settings().data_dir / "covers").resolve()
    target = (covers_dir / filename).resolve()
    if covers_dir not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Изображение не найдено")
    media_type, _ = mimetypes.guess_type(str(target))
    return FileResponse(
        path=str(target),
        media_type=media_type or "image/jpeg",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "public, max-age=86400",
        },
    )


@router.get("/theme-assets/{filename}")
async def serve_theme_asset(filename: str):
    if "/" in filename or "\\" in filename or ".." in filename or not filename:
        raise HTTPException(status_code=404, detail="Файл не найден")
    theme_dir = (get_settings().data_dir / "theme").resolve()
    target = (theme_dir / filename).resolve()
    if theme_dir not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")
    media_type, _ = mimetypes.guess_type(str(target))
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "public, max-age=86400",
    }
    if target.suffix.lower() == ".svg":
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
    return FileResponse(
        path=str(target),
        media_type=media_type or "image/png",
        headers=headers,
    )


@router.get("/api/attempts/current")
async def get_current_attempt(
    course: str = Query(..., min_length=1),
    user: dict[str, Any] = Depends(require_user),
):
    if user.get("is_blocked"):
        raise HTTPException(status_code=403, detail="Учётная запись заблокирована")
    with db_session() as conn:
        course_row = _get_visible_course(conn, course, user["id"])
        attempt = _get_or_create_current_attempt(conn, user["id"], course_row)

    return JSONResponse(_build_initial_attempt_payload(attempt, user, course_row))


@router.post("/api/attempts/new")
async def start_new_attempt(
    request: Request,
    course: str = Query(..., min_length=1),
    user: dict[str, Any] = Depends(require_user),
):
    form_token = None
    content_type = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        form = await request.form()
        form_token = str(form.get("csrf_token", ""))
    verify_csrf(request, user, form_token=form_token)
    if user.get("is_blocked"):
        raise HTTPException(status_code=403, detail="Учётная запись заблокирована")

    with db_session() as conn:
        course_row = _get_visible_course(conn, course, user["id"])
        attempt = _create_new_attempt(conn, user["id"], course_row)

    accept = request.headers.get("accept", "")
    if "application/json" in accept:
        return JSONResponse(_build_initial_attempt_payload(attempt, user, course_row))
    return RedirectResponse(url=f"/courses/{course_row['slug']}/play", status_code=303)


@router.post("/api/attempts/{attempt_id}/commit")
async def commit_attempt(
    request: Request,
    attempt_id: int,
    user: dict[str, Any] = Depends(require_user),
):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_COMMIT_BYTES:
                raise HTTPException(status_code=413, detail="Размер запроса превышает 1 МБ")
        except ValueError:
            raise HTTPException(status_code=400, detail="Некорректный заголовок Content-Length")

    raw_body = await request.body()
    if len(raw_body) > MAX_COMMIT_BYTES:
        raise HTTPException(status_code=413, detail="Размер запроса превышает 1 МБ")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Некорректный JSON")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Некорректный формат данных")

    verify_csrf(
        request,
        user,
        form_token=payload.get("csrf_token"),
        allow_same_origin_beacon=True,
    )
    if user.get("is_blocked"):
        raise HTTPException(status_code=403, detail="Учётная запись заблокирована")
    _check_commit_rate_limit(user["id"], attempt_id)

    cmi = payload.get("cmi")
    if not isinstance(cmi, dict):
        raise HTTPException(status_code=400, detail="Отсутствует объект cmi")

    with db_session() as conn:
        att = conn.execute(
            f"""
            SELECT a.*, c.scorm_version, c.slug, c.is_published
            FROM attempts a
            JOIN courses c ON c.id = a.course_id
            LEFT JOIN user_course_hidden h ON h.course_id = c.id AND h.user_id = a.user_id
            LEFT JOIN user_course_assigned ua ON ua.course_id = c.id AND ua.user_id = a.user_id
            WHERE a.id = ? AND a.user_id = ? AND {_COURSE_ACCESS_FILTER}
            """,
            (attempt_id, user["id"], user["id"]),
        ).fetchone()
        if not att:
            raise HTTPException(status_code=404, detail="Попытка не найдена")

        parsed = parse_cmi_state(cmi, att["scorm_version"])

        # Compute delta for total_time_sec without double-counting autosaves
        prev_cmi = {}
        try:
            prev_cmi = json.loads(att["cmi_json"] or "{}")
        except json.JSONDecodeError:
            prev_cmi = {}
        prev_session_sec = int(prev_cmi.get("_last_session_sec") or 0)
        cur_session_sec = parsed.session_time_sec
        if cur_session_sec >= prev_session_sec:
            delta_sec = cur_session_sec - prev_session_sec
        else:
            delta_sec = cur_session_sec
        new_total_sec = int(att["total_time_sec"] or 0) + max(0, delta_sec)

        cmi_to_store = dict(cmi)
        cmi_to_store["_last_session_sec"] = cur_session_sec

        was_completed = (
            att["completed_at"] is not None
            or att["completion_status"] == "completed"
        )
        final_completion = (
            "completed"
            if (was_completed or parsed.completion_status == "completed" or parsed.success_status == "passed")
            else parsed.completion_status
        )
        final_success = (
            "passed"
            if (att["success_status"] == "passed" and parsed.success_status == "unknown")
            else parsed.success_status
        )
        now_completed = (
            final_completion == "completed"
            or final_success == "passed"
        )

        conn.execute(
            """
            UPDATE attempts
            SET completion_status = ?,
                success_status = ?,
                score_raw = ?,
                score_min = ?,
                score_max = ?,
                location = ?,
                suspend_data = ?,
                total_time_sec = ?,
                cmi_json = ?,
                last_activity_at = datetime('now'),
                completed_at = CASE
                    WHEN ? AND completed_at IS NULL THEN datetime('now')
                    ELSE completed_at
                END
            WHERE id = ?
            """,
            (
                final_completion,
                final_success,
                parsed.score_raw,
                parsed.score_min,
                parsed.score_max,
                parsed.location,
                parsed.suspend_data,
                new_total_sec,
                json.dumps(cmi_to_store, ensure_ascii=False),
                1 if (now_completed and not was_completed) else 0,
                attempt_id,
            ),
        )

        for inter in parsed.interactions:
            conn.execute(
                """
                INSERT INTO interactions (
                    attempt_id, idx, interaction_id, type, description,
                    learner_response, correct_response, result, weighting, latency, timestamp
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attempt_id, idx) DO UPDATE SET
                    interaction_id = excluded.interaction_id,
                    type = excluded.type,
                    description = excluded.description,
                    learner_response = excluded.learner_response,
                    correct_response = excluded.correct_response,
                    result = excluded.result,
                    weighting = excluded.weighting,
                    latency = excluded.latency,
                    timestamp = excluded.timestamp
                """,
                (
                    attempt_id,
                    inter.idx,
                    inter.interaction_id,
                    inter.type,
                    inter.description,
                    inter.learner_response,
                    inter.correct_response,
                    inter.result,
                    inter.weighting,
                    inter.latency,
                    inter.timestamp,
                ),
            )

    return JSONResponse({"status": "ok", "attempt_id": attempt_id})
