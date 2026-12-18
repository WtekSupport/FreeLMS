from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.config import get_settings

SCHEMA_VERSION = 12
SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_settings().db_path
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    settings = get_settings()
    target_db = db_path or settings.db_path
    target_db.parent.mkdir(parents=True, exist_ok=True)
    settings.courses_dir.mkdir(parents=True, exist_ok=True)

    schema_sql = SCHEMA_FILE.read_text(encoding="utf-8")
    with db_session(target_db) as conn:
        current_version = conn.execute("PRAGMA user_version;").fetchone()[0]
        if current_version < 1:
            conn.executescript(schema_sql)
        if current_version < 2:
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(courses);").fetchall()
            }
            if "description" not in cols:
                conn.execute(
                    "ALTER TABLE courses ADD COLUMN description TEXT NOT NULL DEFAULT '';"
                )
        if current_version < 3:
            conn.execute(
                "UPDATE attempts SET completion_status = 'completed' "
                "WHERE completed_at IS NOT NULL AND completion_status != 'completed';"
            )
        if current_version < 4:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    description TEXT NOT NULL DEFAULT '',
                    created_at DATETIME NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS group_members (
                    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    added_at DATETIME NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (group_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS group_courses (
                    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
                    assigned_at DATETIME NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (group_id, course_id)
                );
                CREATE INDEX IF NOT EXISTS idx_group_members_user ON group_members(user_id);
                CREATE INDEX IF NOT EXISTS idx_group_courses_course ON group_courses(course_id);
                """
            )
        if current_version < 5:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS site_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at DATETIME NOT NULL DEFAULT (datetime('now'))
                );
                """
            )
        if current_version < 6:
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(courses);").fetchall()
            }
            if "cover_image" not in cols:
                conn.execute(
                    "ALTER TABLE courses ADD COLUMN cover_image TEXT NOT NULL DEFAULT '';"
                )
        if current_version < 7:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL DEFAULT (datetime('now'))
                );
                """
            )
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(courses);").fetchall()
            }
            if "category_id" not in cols:
                conn.execute(
                    "ALTER TABLE courses ADD COLUMN category_id INTEGER NULL REFERENCES categories(id) ON DELETE SET NULL;"
                )
            if "sort_order" not in cols:
                conn.execute(
                    "ALTER TABLE courses ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0;"
                )
        if current_version < 8:
            u_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(users);").fetchall()
            }
            if "is_blocked" not in u_cols:
                conn.execute(
                    "ALTER TABLE users ADD COLUMN is_blocked INTEGER NOT NULL DEFAULT 0;"
                )
        if current_version < 9:
            c_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(courses);").fetchall()
            }
            if "auto_assign" not in c_cols:
                conn.execute(
                    "ALTER TABLE courses ADD COLUMN auto_assign INTEGER NOT NULL DEFAULT 1;"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_course_assigned (
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
                    assigned_at DATETIME NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (user_id, course_id)
                );
                """
            )
        if current_version < 10:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_attempts_activity ON attempts(last_activity_at DESC, id DESC);"
            )
        if current_version < 11:
            # Update users.provider CHECK constraint to allow 'yandex'
            conn.commit()
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.executescript(
                """
                CREATE TABLE users_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL CHECK (provider IN ('google', 'yandex', 'vk')),
                    provider_uid TEXT NOT NULL,
                    name TEXT NOT NULL,
                    email TEXT NULL,
                    avatar_url TEXT NULL,
                    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
                    is_blocked INTEGER NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL DEFAULT (datetime('now')),
                    last_login_at DATETIME NOT NULL DEFAULT (datetime('now')),
                    UNIQUE(provider, provider_uid)
                );
                INSERT INTO users_new (id, provider, provider_uid, name, email, avatar_url, role, is_blocked, created_at, last_login_at)
                SELECT id, provider, provider_uid, name, email, avatar_url, role, is_blocked, created_at, last_login_at FROM users;
                DROP TABLE users;
                ALTER TABLE users_new RENAME TO users;
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")
        if current_version < 12:
            conn.commit()
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.executescript(
                """
                CREATE TABLE users_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL CHECK (provider IN ('google', 'yandex', 'vk')),
                    provider_uid TEXT NOT NULL,
                    name TEXT NOT NULL,
                    email TEXT NULL,
                    avatar_url TEXT NULL,
                    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'manager', 'admin')),
                    is_blocked INTEGER NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL DEFAULT (datetime('now')),
                    last_login_at DATETIME NOT NULL DEFAULT (datetime('now')),
                    UNIQUE(provider, provider_uid)
                );
                INSERT INTO users_new (id, provider, provider_uid, name, email, avatar_url, role, is_blocked, created_at, last_login_at)
                SELECT id, provider, provider_uid, name, email, avatar_url, role, is_blocked, created_at, last_login_at FROM users;
                DROP TABLE users;
                ALTER TABLE users_new RENAME TO users;

                CREATE TABLE IF NOT EXISTS group_managers (
                    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    assigned_at DATETIME NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (group_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_group_managers_user ON group_managers(user_id);
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")
        if current_version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
