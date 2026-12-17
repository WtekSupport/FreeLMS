from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass
class ParsedInteraction:
    idx: int
    interaction_id: str
    type: str
    description: str | None
    learner_response: str
    correct_response: str | None
    result: str
    weighting: float | None
    latency: str | None
    timestamp: str | None


@dataclass
class ParsedCmiState:
    completion_status: str
    success_status: str
    score_raw: float | None
    score_min: float | None
    score_max: float | None
    location: str | None
    suspend_data: str | None
    session_time_sec: int
    interactions: list[ParsedInteraction]


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def parse_scorm_duration(raw: str | None) -> int:
    if not raw:
        return 0
    s = raw.strip()
    # SCORM 1.2: HHHH:MM:SS(.SS)
    m12 = re.match(r"^(\d+):(\d{1,2}):(\d{1,2})(?:\.\d+)?$", s)
    if m12:
        h, m, sec = int(m12.group(1)), int(m12.group(2)), int(m12.group(3))
        return h * 3600 + m * 60 + sec

    # SCORM 2004: ISO 8601 duration P[nY][nM][nD]T[nH][nM][nS]
    m2004 = re.match(
        r"^P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", s, re.IGNORECASE
    )
    if m2004:
        days = int(m2004.group(1) or 0)
        hours = int(m2004.group(2) or 0)
        mins = int(m2004.group(3) or 0)
        secs = int(float(m2004.group(4) or 0))
        return days * 86400 + hours * 3600 + mins * 60 + secs

    return 0


def format_time_12(total_sec: int) -> str:
    h = total_sec // 3600
    m = (total_sec % 3600) // 60
    s = total_sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def format_time_2004(total_sec: int) -> str:
    h = total_sec // 3600
    m = (total_sec % 3600) // 60
    s = total_sec % 60
    parts = ["PT"]
    if h:
        parts.append(f"{h}H")
    if m:
        parts.append(f"{m}M")
    parts.append(f"{s}S")
    return "".join(parts)


def parse_cmi_state(cmi: dict[str, Any], scorm_version: str) -> ParsedCmiState:
    if scorm_version == "2004":
        completion = str(cmi.get("cmi.completion_status") or "not attempted").lower()
        success = str(cmi.get("cmi.success_status") or "unknown").lower()
        score_raw = _to_float(cmi.get("cmi.score.raw"))
        score_min = _to_float(cmi.get("cmi.score.min"))
        score_max = _to_float(cmi.get("cmi.score.max"))
        location = cmi.get("cmi.location")
        session_raw = cmi.get("cmi.session_time")
    else:
        lesson_status = str(cmi.get("cmi.core.lesson_status") or "not attempted").lower()
        if lesson_status == "passed":
            completion = "completed"
            success = "passed"
        elif lesson_status == "failed":
            completion = "completed"
            success = "failed"
        elif lesson_status in ("completed", "incomplete", "browsed", "not attempted"):
            completion = lesson_status
            success = "unknown"
        else:
            completion = "incomplete"
            success = "unknown"
        score_raw = _to_float(cmi.get("cmi.core.score.raw"))
        score_min = _to_float(cmi.get("cmi.core.score.min"))
        score_max = _to_float(cmi.get("cmi.core.score.max"))
        location = cmi.get("cmi.core.lesson_location")
        session_raw = cmi.get("cmi.core.session_time")

    suspend_data = cmi.get("cmi.suspend_data")
    session_sec = parse_scorm_duration(str(session_raw) if session_raw is not None else None)

    inter_buckets: dict[int, dict[str, Any]] = {}
    correct_buckets: dict[int, dict[int, str]] = {}
    for key, val in cmi.items():
        m_cr = re.match(r"^cmi\.interactions\.(\d+)\.correct_responses\.(\d+)\.pattern$", key)
        if m_cr:
            idx, c_idx = int(m_cr.group(1)), int(m_cr.group(2))
            correct_buckets.setdefault(idx, {})[c_idx] = str(val)
            inter_buckets.setdefault(idx, {})
            continue
        m_field = re.match(r"^cmi\.interactions\.(\d+)\.([a-zA-Z0-9_]+)$", key)
        if m_field:
            idx, field = int(m_field.group(1)), m_field.group(2)
            inter_buckets.setdefault(idx, {})[field] = val

    interactions: list[ParsedInteraction] = []
    for idx in sorted(inter_buckets.keys()):
        b = inter_buckets[idx]
        cr_map = correct_buckets.get(idx, {})
        correct_resp = ", ".join(cr_map[k] for k in sorted(cr_map.keys())) if cr_map else None
        learner_resp = b.get("learner_response")
        if learner_resp is None:
            learner_resp = b.get("student_response", "")
        ts = b.get("timestamp") or b.get("time")

        interactions.append(
            ParsedInteraction(
                idx=idx,
                interaction_id=str(b.get("id") or ""),
                type=str(b.get("type") or ""),
                description=str(b["description"]) if b.get("description") is not None else None,
                learner_response=str(learner_resp or ""),
                correct_response=correct_resp,
                result=str(b.get("result") or ""),
                weighting=_to_float(b.get("weighting")),
                latency=str(b["latency"]) if b.get("latency") is not None else None,
                timestamp=str(ts) if ts is not None else None,
            )
        )

    return ParsedCmiState(
        completion_status=completion,
        success_status=success,
        score_raw=score_raw,
        score_min=score_min,
        score_max=score_max,
        location=str(location) if location is not None else None,
        suspend_data=str(suspend_data) if suspend_data is not None else None,
        session_time_sec=session_sec,
        interactions=interactions,
    )
