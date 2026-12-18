from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth.session import SESSION_COOKIE, create_session_token
from app.config import get_settings
from app.db import db_session, init_db
from app.importer import import_packages_on_startup
from app.main import create_app


def _make_scorm_zip(
    path: Path,
    title: str = "Test Course",
    scorm_version: str = "1.2",
    entry: str = "index.html",
    extra_files: dict[str, str] | None = None,
    nested_folder: str | None = None,
) -> None:
    if scorm_version == "2004":
        manifest = f"""<?xml version="1.0" encoding="UTF-8"?>
<manifest identifier="m1" xmlns="http://www.imsglobal.org/xsd/imscp_v1p1"
          xmlns:adlcp="http://www.adlnet.org/xsd/adlcp_v1p3">
  <metadata><schema>ADL SCORM</schema><schemaversion>2004 4th Edition</schemaversion></metadata>
  <organizations default="org1">
    <organization identifier="org1">
      <title>{title}</title>
      <item identifier="item1" identifierref="res1"><title>Start</title></item>
    </organization>
  </organizations>
  <resources>
    <resource identifier="res1" type="webcontent" adlcp:scormType="sco" href="{entry}">
      <file href="{entry}"/>
    </resource>
  </resources>
</manifest>"""
    else:
        manifest = f"""<?xml version="1.0" encoding="UTF-8"?>
<manifest identifier="m1" xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2"
          xmlns:adlcp="http://www.adlnet.org/xsd/adlcp_rootv1p2">
  <metadata><schema>ADL SCORM</schema><schemaversion>1.2</schemaversion></metadata>
  <organizations default="org1">
    <organization identifier="org1">
      <title>{title}</title>
      <item identifier="item1" identifierref="res1"><title>Start</title></item>
    </organization>
  </organizations>
  <resources>
    <resource identifier="res1" type="webcontent" adlcp:scormtype="sco" href="{entry}">
      <file href="{entry}"/>
    </resource>
  </resources>
</manifest>"""

    prefix = f"{nested_folder}/" if nested_folder else ""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{prefix}imsmanifest.xml", manifest)
        zf.writestr(f"{prefix}{entry}", "<html><body>Course Content</body></html>")
        if extra_files:
            for k, v in extra_files.items():
                zf.writestr(f"{prefix}{k}", v)


@pytest.fixture()
def env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    packages_dir = tmp_path / "packages"
    data_dir.mkdir()
    packages_dir.mkdir()

    monkeypatch.setenv("BASE_URL", "http://testserver")
    monkeypatch.setenv("SESSION_SECRET", "test-secret-key-12345")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("PACKAGES_DIR", str(packages_dir))
    monkeypatch.setenv("ADMIN_EMAILS", "admin@example.com")
    get_settings.cache_clear()
    yield data_dir, packages_dir
    get_settings.cache_clear()


def _insert_user(provider: str, uid: str, name: str, email: str | None, role: str) -> tuple[int, str, str]:
    with db_session() as conn:
        cur = conn.execute(
            "INSERT INTO users (provider, provider_uid, name, email, role) VALUES (?, ?, ?, ?, ?)",
            (provider, uid, name, email, role),
        )
        user_id = int(cur.lastrowid)
    token, csrf = create_session_token(user_id)
    return user_id, token, csrf


def test_importer_lifecycle_and_tombstone(env_setup):
    data_dir, packages_dir = env_setup
    init_db()

    pkg = packages_dir / "demo-course.zip"
    _make_scorm_zip(pkg, title="Demo 1.2", scorm_version="1.2")

    errors = import_packages_on_startup()
    assert errors == []

    with db_session() as conn:
        c = conn.execute("SELECT * FROM courses WHERE slug = 'demo-course'").fetchone()
        assert c is not None
        assert c["version"] == 1
        assert c["scorm_version"] == "1.2"
        sha1 = c["sha256"]

    # Re-run with same zip -> no version bump
    assert import_packages_on_startup() == []
    with db_session() as conn:
        c = conn.execute("SELECT * FROM courses WHERE slug = 'demo-course'").fetchone()
        assert c["version"] == 1

    # Update zip -> version bumps to 2
    _make_scorm_zip(pkg, title="Demo 1.2 Updated", scorm_version="1.2", extra_files={"v2.txt": "2"})
    assert import_packages_on_startup() == []
    with db_session() as conn:
        c = conn.execute("SELECT * FROM courses WHERE slug = 'demo-course'").fetchone()
        assert c["version"] == 2
        assert c["title"] == "Demo 1.2 Updated"
        assert c["sha256"] != sha1
        sha2 = c["sha256"]

    # Remove zip -> course stays
    pkg.unlink()
    assert import_packages_on_startup() == []
    with db_session() as conn:
        c = conn.execute("SELECT * FROM courses WHERE slug = 'demo-course'").fetchone()
        assert c is not None

    # Restore same zip after admin tombstone -> skipped
    _make_scorm_zip(pkg, title="Demo 1.2 Updated", scorm_version="1.2", extra_files={"v2.txt": "2"})
    with db_session() as conn:
        conn.execute("INSERT INTO deleted_packages (slug, sha256) VALUES ('demo-course', ?)", (sha2,))
        conn.execute("DELETE FROM courses WHERE slug = 'demo-course'")
    assert import_packages_on_startup() == []
    with db_session() as conn:
        assert conn.execute("SELECT * FROM courses WHERE slug = 'demo-course'").fetchone() is None


def test_importer_blocks_zip_slip_and_bad_zip(env_setup):
    _, packages_dir = env_setup
    init_db()

    evil = packages_dir / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../escape.txt", "pwned")

    corrupt = packages_dir / "corrupt.zip"
    corrupt.write_bytes(b"not a zip file")

    good = packages_dir / "scorm2004.zip"
    _make_scorm_zip(good, title="SCORM 2004 Course", scorm_version="2004", nested_folder="inner")

    errors = import_packages_on_startup()
    assert len(errors) == 2
    assert {e.filename for e in errors} == {"evil.zip", "corrupt.zip"}

    with db_session() as conn:
        c = conn.execute("SELECT * FROM courses WHERE slug = 'scorm2004'").fetchone()
        assert c is not None
        assert c["scorm_version"] == "2004"


def test_auth_visibility_scorm_commit_and_admin(env_setup):
    _, packages_dir = env_setup
    _make_scorm_zip(packages_dir / "alpha.zip", title="Alpha Course", scorm_version="1.2")

    app = create_app()
    with TestClient(app) as client:
        # Unauthenticated redirects to /login
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 302
        assert "/login" in r.headers["location"]

        r_content = client.get("/content/alpha/index.html", follow_redirects=False)
        assert r_content.status_code == 302

        user_id, user_tok, user_csrf = _insert_user("vk", "1001", "Иван", None, "user")
        admin_id, admin_tok, admin_csrf = _insert_user("google", "g1", "Админ", "admin@example.com", "admin")

        # Regular user sees course and cannot access /admin
        client.cookies.set(SESSION_COOKIE, user_tok)
        assert client.get("/admin").status_code == 403
        assert "Alpha Course" in client.get("/").text
        assert client.get("/courses/alpha/play").status_code == 200
        assert client.get("/content/alpha/index.html").status_code == 200
        assert client.get("/content/alpha/../lms.sqlite3").status_code == 404

        # Commit SCORM state + interaction
        att = client.get("/api/attempts/current?course=alpha").json()
        attempt_id = att["attempt_id"]
        commit_resp = client.post(
            f"/api/attempts/{attempt_id}/commit",
            headers={"X-CSRF-Token": user_csrf},
            json={
                "cmi": {
                    "cmi.core.lesson_status": "passed",
                    "cmi.core.score.raw": "90",
                    "cmi.core.score.max": "100",
                    "cmi.core.lesson_location": "slide_5",
                    "cmi.suspend_data": "state=ok",
                    "cmi.core.session_time": "00:02:15",
                    "cmi.interactions.0.id": "q1",
                    "cmi.interactions.0.type": "choice",
                    "cmi.interactions.0.description": "2+2?",
                    "cmi.interactions.0.student_response": "4",
                    "cmi.interactions.0.correct_responses.0.pattern": "4",
                    "cmi.interactions.0.result": "correct",
                }
            },
        )
        assert commit_resp.status_code == 200

        # Admin hides course for user -> 404 for user, results still visible in admin
        client.cookies.set(SESSION_COOKIE, admin_tok)
        with db_session() as conn:
            course_id = conn.execute("SELECT id FROM courses WHERE slug = 'alpha'").fetchone()["id"]
        vis_resp = client.post(
            f"/admin/users/{user_id}/courses/{course_id}/visibility",
            data={"csrf_token": admin_csrf},
            follow_redirects=False,
        )
        assert vis_resp.status_code == 303

        # Admin sees attempt details & CSV
        detail_html = client.get(f"/admin/attempts/{attempt_id}").text
        assert "2+2?" in detail_html
        assert "Верно" in detail_html
        assert client.get(f"/admin/attempts/{attempt_id}.csv").status_code == 200
        assert client.get("/admin/progress.csv").status_code == 200

        # User no longer sees hidden course
        client.cookies.set(SESSION_COOKIE, user_tok)
        assert "Alpha Course" not in client.get("/").text
        assert client.get("/courses/alpha/play").status_code == 404
        assert client.get("/content/alpha/index.html").status_code == 404

        # Non-admin cannot upload courses
        bad_zip_bytes = io.BytesIO(b"not a zip")
        assert (
            client.post(
                "/admin/courses/upload",
                data={"csrf_token": user_csrf},
                files={"file": ("bad.zip", bad_zip_bytes, "application/zip")},
            ).status_code
            == 403
        )

        # Admin uploads a new SCORM 2004 course via web UI
        client.cookies.set(SESSION_COOKIE, admin_tok)
        upload_zip = packages_dir / "tmp_upload_test.zip"
        _make_scorm_zip(upload_zip, title="Uploaded Course", scorm_version="2004")
        up_resp = client.post(
            "/admin/courses/upload",
            data={"csrf_token": admin_csrf},
            files={"file": ("uploaded-course.zip", upload_zip.read_bytes(), "application/zip")},
            follow_redirects=False,
        )
        assert up_resp.status_code == 303
        assert "upload_status=imported" in up_resp.headers["location"]
        assert "Uploaded Course" in client.get("/admin/courses").text

        # Admin chunked upload
        chunk_zip = packages_dir / "tmp_chunk_test.zip"
        _make_scorm_zip(chunk_zip, title="Chunked Course", scorm_version="1.2")
        raw_bytes = chunk_zip.read_bytes()
        init_r = client.post(
            "/admin/courses/upload/init",
            headers={"X-CSRF-Token": admin_csrf},
            json={"filename": "chunked-course.zip", "total_size": len(raw_bytes)},
        )
        assert init_r.status_code == 200
        up_id = init_r.json()["upload_id"]
        mid = len(raw_bytes) // 2
        assert (
            client.post(
                f"/admin/courses/upload/{up_id}/chunk?offset=0",
                headers={"X-CSRF-Token": admin_csrf},
                content=raw_bytes[:mid],
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/admin/courses/upload/{up_id}/chunk?offset={mid}",
                headers={"X-CSRF-Token": admin_csrf},
                content=raw_bytes[mid:],
            ).status_code
            == 200
        )
        fin_r = client.post(
            f"/admin/courses/upload/{up_id}/finish",
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert fin_r.status_code == 200
        assert fin_r.json()["status"] == "imported"
        assert "Chunked Course" in client.get("/admin/courses").text

        # Admin creates study group, assigns Alpha Course, adds user
        grp_resp = client.post(
            "/admin/groups/create",
            data={"csrf_token": admin_csrf, "name": "Отдел продаж", "description": "Декабрьский поток"},
            follow_redirects=False,
        )
        assert grp_resp.status_code == 303
        grp_id = int(grp_resp.headers["location"].rsplit("/", 1)[-1])

        # Unhide Alpha Course so user sees it in group program
        client.post(
            f"/admin/users/{user_id}/courses/{course_id}/visibility",
            data={"csrf_token": admin_csrf},
            follow_redirects=False,
        )
        client.post(
            f"/admin/groups/{grp_id}/courses",
            data={"csrf_token": admin_csrf, "course_ids": str(course_id)},
            follow_redirects=False,
        )
        client.post(
            f"/admin/groups/{grp_id}/members/add",
            data={"csrf_token": admin_csrf, "user_id": str(user_id)},
            follow_redirects=False,
        )
        assert "Отдел продаж" in client.get("/admin/groups").text
        assert "Alpha Course" in client.get(f"/admin/progress?group_id={grp_id}").text

        # User sees group progress card on main page
        client.cookies.set(SESSION_COOKIE, user_tok)
        home_html = client.get("/").text
        assert "Мои учебные группы" in home_html
        assert "Отдел продаж" in home_html
        assert "1 из 1" in home_html
        assert "github.com/WtekSupport/freelms" not in home_html

        # Admin customizes learner-facing appearance without affecting admin UI
        client.cookies.set(SESSION_COOKIE, admin_tok)
        app_resp = client.post(
            "/admin/appearance",
            data={
                "csrf_token": admin_csrf,
                "brand_name": "Академия Авто",
                "hero_title": "Программа обучения",
                "hero_subtitle": "Выберите курс для старта",
                "accent_color": "#0f766e",
                "bg_style": "sky",
                "header_style": "accent",
                "card_style": "soft",
                "card_density": "normal",
            },
            follow_redirects=False,
        )
        assert app_resp.status_code == 303
        admin_html = client.get("/admin/appearance").text
        assert "FreeLMS" in admin_html

        client.cookies.set(SESSION_COOKIE, user_tok)
        custom_home = client.get("/").text
        assert "Академия Авто" in custom_home
        assert "Программа обучения" in custom_home
        assert 'data-bg="sky"' in custom_home


def test_manager_role_and_group_scoping(env_setup):
    _, packages_dir = env_setup
    _make_scorm_zip(packages_dir / "beta.zip", title="Beta Course", scorm_version="1.2")

    app = create_app()
    with TestClient(app) as client:
        admin_id, admin_tok, admin_csrf = _insert_user("google", "adm", "Админ", "admin@example.com", "admin")
        mgr_id, mgr_tok, mgr_csrf = _insert_user("yandex", "mgr1", "Руководитель А", "mgr@example.com", "user")
        u1_id, u1_tok, u1_csrf = _insert_user("google", "u1", "Слушатель Группы А", "u1@example.com", "user")
        u2_id, u2_tok, u2_csrf = _insert_user("google", "u2", "Слушатель Группы Б", "u2@example.com", "user")

        # Both learners create attempts
        client.cookies.set(SESSION_COOKIE, u1_tok)
        att1_id = client.get("/api/attempts/current?course=beta").json()["attempt_id"]
        client.cookies.set(SESSION_COOKIE, u2_tok)
        att2_id = client.get("/api/attempts/current?course=beta").json()["attempt_id"]

        # Admin promotes mgr1 to 'manager', creates 2 groups, assigns mgr1 only to Group A
        client.cookies.set(SESSION_COOKIE, admin_tok)
        assert client.post(
            f"/admin/users/{mgr_id}/role",
            data={"role": "manager", "csrf_token": admin_csrf},
            follow_redirects=False,
        ).status_code == 303

        r_ga = client.post("/admin/groups/create", data={"name": "Группа А", "csrf_token": admin_csrf}, follow_redirects=False)
        ga_id = int(r_ga.headers["location"].rsplit("/", 1)[-1])
        r_gb = client.post("/admin/groups/create", data={"name": "Группа Б", "csrf_token": admin_csrf}, follow_redirects=False)
        gb_id = int(r_gb.headers["location"].rsplit("/", 1)[-1])

        client.post(f"/admin/groups/{ga_id}/members/add", data={"user_id": u1_id, "csrf_token": admin_csrf}, follow_redirects=False)
        client.post(f"/admin/groups/{gb_id}/members/add", data={"user_id": u2_id, "csrf_token": admin_csrf}, follow_redirects=False)
        client.post(f"/admin/groups/{ga_id}/managers/add", data={"user_id": mgr_id, "csrf_token": admin_csrf}, follow_redirects=False)

        # Manager sees shortened /manager panel, blocked from /admin
        client.cookies.set(SESSION_COOKIE, mgr_tok)
        assert client.get("/admin").status_code == 403
        assert "Кабинет руководителя" in client.get("/").text

        dash_html = client.get("/manager").text
        assert "Группа А" in dash_html
        assert "Группа Б" not in dash_html

        prog_html = client.get("/manager/progress").text
        assert "Слушатель Группы А" in prog_html
        assert "Слушатель Группы Б" not in prog_html

        assert client.get(f"/manager/attempts/{att1_id}").status_code == 200
        assert client.get(f"/manager/attempts/{att2_id}").status_code == 404
        assert client.get("/manager/progress.xlsx").status_code == 200
        assert client.get("/manager/progress.csv").status_code == 200
