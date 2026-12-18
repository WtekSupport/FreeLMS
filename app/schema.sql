CREATE TABLE IF NOT EXISTS users (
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

CREATE TABLE IF NOT EXISTS courses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    cover_image TEXT NOT NULL DEFAULT '',
    category_id INTEGER NULL REFERENCES categories(id) ON DELETE SET NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    scorm_version TEXT NOT NULL CHECK (scorm_version IN ('1.2', '2004')),
    entry_href TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_published INTEGER NOT NULL DEFAULT 1,
    auto_assign INTEGER NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT (datetime('now')),
    updated_at DATETIME NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS user_course_hidden (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    hidden_at DATETIME NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, course_id)
);

CREATE TABLE IF NOT EXISTS user_course_assigned (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    assigned_at DATETIME NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, course_id)
);

CREATE TABLE IF NOT EXISTS deleted_packages (
    slug TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    deleted_at DATETIME NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (slug, sha256)
);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    course_version INTEGER NOT NULL,
    attempt_no INTEGER NOT NULL,
    completion_status TEXT NOT NULL DEFAULT 'not attempted',
    success_status TEXT NOT NULL DEFAULT 'unknown',
    score_raw REAL NULL,
    score_min REAL NULL,
    score_max REAL NULL,
    location TEXT NULL,
    suspend_data TEXT NULL,
    total_time_sec INTEGER NOT NULL DEFAULT 0,
    cmi_json TEXT NOT NULL DEFAULT '{}',
    started_at DATETIME NOT NULL DEFAULT (datetime('now')),
    last_activity_at DATETIME NOT NULL DEFAULT (datetime('now')),
    completed_at DATETIME NULL
);

CREATE TABLE IF NOT EXISTS interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id INTEGER NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    interaction_id TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT '',
    description TEXT NULL,
    learner_response TEXT NOT NULL DEFAULT '',
    correct_response TEXT NULL,
    result TEXT NOT NULL DEFAULT '',
    weighting REAL NULL,
    latency TEXT NULL,
    timestamp TEXT NULL,
    UNIQUE(attempt_id, idx)
);

CREATE INDEX IF NOT EXISTS idx_attempts_user_course ON attempts(user_id, course_id);
CREATE INDEX IF NOT EXISTS idx_attempts_course ON attempts(course_id);
CREATE INDEX IF NOT EXISTS idx_attempts_activity ON attempts(last_activity_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_interactions_attempt ON interactions(attempt_id);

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

CREATE TABLE IF NOT EXISTS group_managers (
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    assigned_at DATETIME NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (group_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_group_members_user ON group_members(user_id);
CREATE INDEX IF NOT EXISTS idx_group_managers_user ON group_managers(user_id);
CREATE INDEX IF NOT EXISTS idx_group_courses_course ON group_courses(course_id);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS site_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at DATETIME NOT NULL DEFAULT (datetime('now'))
);
