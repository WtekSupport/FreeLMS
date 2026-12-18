from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app.auth.session import require_manager
from app.db import db_session
from app.routes_admin import (
    PAGE_SIZE,
    _TYPE_LABELS,
    _csv_response,
    _fmt_dt,
    _fmt_score,
    _format_interaction_items,
    _parse_optional_int,
    _parse_suspend_data,
    _progress_where,
    _xlsx_response,
)
from app.scorm.cmi_parser import format_time_12

router = APIRouter(prefix="/manager")


def _manager_progress_where(
    manager_id: int,
    course_id: int | None,
    group_id: int | None,
    status: str,
    date_from: str,
    date_to: str,
    q: str,
) -> tuple[str, list[Any]]:
    where_sql, params = _progress_where(
        course_id, status, date_from, date_to, q.strip(), group_id=group_id
    )
    scope_clause = (
        "EXISTS ("
        "SELECT 1 FROM group_members gm "
        "JOIN group_managers gman ON gman.group_id = gm.group_id "
        "WHERE gman.user_id = ? AND gm.user_id = a.user_id"
        ")"
    )
    if group_id is not None:
        scope_clause += (
            " AND EXISTS (SELECT 1 FROM group_managers gman2 WHERE gman2.group_id = ? AND gman2.user_id = ?)"
        )
        return f"({where_sql}) AND {scope_clause}", [*params, manager_id, group_id, manager_id]
    return f"({where_sql}) AND {scope_clause}", [*params, manager_id]


@router.get("", response_class=HTMLResponse)
async def manager_dashboard(
    request: Request,
    manager: dict[str, Any] = Depends(require_manager),
):
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT g.*
            FROM groups g
            JOIN group_managers gman ON gman.group_id = g.id
            WHERE gman.user_id = ?
            ORDER BY g.name COLLATE NOCASE ASC, g.id ASC
            """,
            (manager["id"],),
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

        recent = conn.execute(
            """
            SELECT a.id, a.attempt_no, a.completion_status, a.success_status, a.score_raw, a.last_activity_at,
                   u.name AS user_name, c.title AS course_title
            FROM attempts a
            JOIN users u ON u.id = a.user_id
            JOIN courses c ON c.id = a.course_id
            WHERE EXISTS (
                SELECT 1 FROM group_members gm
                JOIN group_managers gman ON gman.group_id = gm.group_id
                WHERE gman.user_id = ? AND gm.user_id = a.user_id
            )
            ORDER BY a.last_activity_at DESC, a.id DESC
            LIMIT 15
            """,
            (manager["id"],),
        ).fetchall()

    recent_list = []
    for r in recent:
        d = dict(r)
        d["score_fmt"] = _fmt_score(d.get("score_raw"))
        d["activity_fmt"] = _fmt_dt(d.get("last_activity_at"))
        recent_list.append(d)

    return request.app.state.templates.TemplateResponse(
        request,
        "manager/dashboard.html",
        {
            "user": manager,
            "groups": groups,
            "recent": recent_list,
        },
    )


@router.get("/progress", response_class=HTMLResponse)
async def manager_progress(
    request: Request,
    course_id: str = Query(default=""),
    group_id: str = Query(default=""),
    status: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    manager: dict[str, Any] = Depends(require_manager),
):
    cid = _parse_optional_int(course_id)
    gid = _parse_optional_int(group_id)
    where_sql, params = _manager_progress_where(
        manager["id"], cid, gid, status, date_from, date_to, q
    )
    offset = (page - 1) * PAGE_SIZE

    with db_session() as conn:
        groups = conn.execute(
            """
            SELECT g.id, g.name
            FROM groups g
            JOIN group_managers gman ON gman.group_id = g.id
            WHERE gman.user_id = ?
            ORDER BY g.name COLLATE NOCASE ASC
            """,
            (manager["id"],),
        ).fetchall()
        courses = conn.execute(
            "SELECT id, title FROM courses ORDER BY title COLLATE NOCASE ASC"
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
        "manager/progress.html",
        {
            "user": manager,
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


def _fetch_manager_export_data(
    manager_id: int,
    course_id: int | None,
    group_id: int | None,
    status: str,
    date_from: str,
    date_to: str,
    q: str,
) -> tuple[list[str], list[list[Any]]]:
    where_sql, params = _manager_progress_where(
        manager_id, course_id, group_id, status, date_from, date_to, q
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
async def manager_progress_csv(
    course_id: str = Query(default=""),
    group_id: str = Query(default=""),
    status: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    q: str = Query(default=""),
    manager: dict[str, Any] = Depends(require_manager),
):
    headers, rows = _fetch_manager_export_data(
        manager["id"],
        _parse_optional_int(course_id),
        _parse_optional_int(group_id),
        status,
        date_from,
        date_to,
        q,
    )
    return _csv_response("progress.csv", headers, rows)


@router.get("/progress.xlsx")
async def manager_progress_xlsx(
    course_id: str = Query(default=""),
    group_id: str = Query(default=""),
    status: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    q: str = Query(default=""),
    manager: dict[str, Any] = Depends(require_manager),
):
    headers, rows = _fetch_manager_export_data(
        manager["id"],
        _parse_optional_int(course_id),
        _parse_optional_int(group_id),
        status,
        date_from,
        date_to,
        q,
    )
    return _xlsx_response("progress.xlsx", "Прогресс", headers, rows)


def _get_manager_attempt_or_404(conn: Any, attempt_id: int, manager_id: int) -> Any:
    att = conn.execute(
        """
        SELECT a.*, u.name AS user_name, u.email AS user_email, u.provider,
               c.title AS course_title, c.slug AS course_slug, c.scorm_version
        FROM attempts a
        JOIN users u ON u.id = a.user_id
        JOIN courses c ON c.id = a.course_id
        WHERE a.id = ?
          AND EXISTS (
              SELECT 1 FROM group_members gm
              JOIN group_managers gman ON gman.group_id = gm.group_id
              WHERE gman.user_id = ? AND gm.user_id = a.user_id
          )
        """,
        (attempt_id, manager_id),
    ).fetchone()
    if not att:
        raise HTTPException(status_code=404, detail="Попытка не найдена")
    return att


@router.get("/attempts/{attempt_id}", response_class=HTMLResponse)
async def manager_attempt_detail(
    request: Request,
    attempt_id: int,
    manager: dict[str, Any] = Depends(require_manager),
):
    with db_session() as conn:
        att = _get_manager_attempt_or_404(conn, attempt_id, manager["id"])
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
        "manager/attempt_detail.html",
        {
            "user": manager,
            "attempt": att_dict,
            "interactions": formatted_interactions,
            "raw_cmi_pretty": raw_cmi_pretty,
            "suspend_info": suspend_info,
        },
    )


def _fetch_manager_attempt_export(attempt_id: int, manager_id: int) -> tuple[list[str], list[list[Any]]]:
    with db_session() as conn:
        _get_manager_attempt_or_404(conn, attempt_id, manager_id)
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
async def manager_attempt_csv(
    attempt_id: int,
    manager: dict[str, Any] = Depends(require_manager),
):
    headers, rows = _fetch_manager_attempt_export(attempt_id, manager["id"])
    return _csv_response(f"attempt_{attempt_id}_interactions.csv", headers, rows)


@router.get("/attempts/{attempt_id}.xlsx")
async def manager_attempt_xlsx(
    attempt_id: int,
    manager: dict[str, Any] = Depends(require_manager),
):
    headers, rows = _fetch_manager_attempt_export(attempt_id, manager["id"])
    return _xlsx_response(
        f"attempt_{attempt_id}_interactions.xlsx",
        f"Попытка {attempt_id}",
        headers,
        rows,
    )
