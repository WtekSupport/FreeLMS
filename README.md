# FreeLMS

Лёгкая self-hosted LMS (система дистанционного обучения) для запуска SCORM-курсов с авторизацией через Google и Яндекс ID, учебными группами, категориями курсов, гибкой настройкой доступа и отчётами в CSV/XLSX.

[English documentation below](#english)

---

## Возможности (RU)

- **SCORM 1.2 и SCORM 2004**: встроенный клиентский runtime API (`API` и `API_1484_11`), сохранение прогресса, баллов, времени, `suspend_data` и детальных ответов на вопросы теста (`cmi.interactions`).
- **Загрузка курсов**: импорт ZIP-пакетов SCORM через веб-интерфейс (чанки по 1 МБ с прогресс-баром, обход лимитов reverse-proxy, защита от zip-slip и zip-бомб) или из каталога `packages/` при старте.
- **Авторизация**: OAuth 2.0 + PKCE через **Google** и **Яндекс ID**; подписанные `HttpOnly`-сессии и защита от CSRF.
- **Управление обучением**:
  - категории и сортировка курсов, обложки, режим автоназначения новым пользователям;
  - учебные группы с программами курсов и статистикой прогресса;
  - точечное назначение/снятие курсов и категорий для отдельных пользователей, сброс прогресса, блокировка и каскадное удаление;
  - фильтрация попыток, просмотр расшифрованных ответов (включая `LZString` `suspend_data` для iSpring) и выгрузка в **XLSX** и **CSV**.
- **Кастомизация портала**: светлая/тёмная схема, цветовые акценты, фоны, собственный логотип, hero-баннер и блок контактов для слушателей (без влияния на панель управления).

### Стек

- **Backend**: Python 3.12, FastAPI, Uvicorn, Jinja2, SQLite (WAL)
- **Auth & Export**: Authlib, httpx, openpyxl, defusedxml

### Быстрый старт (локально)

1. Создайте виртуальное окружение и установите зависимости:
   ```bash
   python -m venv .venv
   # Windows:
   .venv\Scripts\activate
   # Linux / macOS:
   source .venv/bin/activate

   pip install -r requirements.txt
   ```
2. Скопируйте `.env.example` в `.env` и заполните параметры:
   ```bash
   cp .env.example .env
   ```
3. Запустите приложение:
   ```bash
   uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```
4. Откройте `http://localhost:8000`.

### Переменные окружения

| Переменная | Описание | По умолчанию |
| --- | --- | --- |
| `BASE_URL` | Публичный URL приложения (для OAuth redirect URI) | `http://localhost:8000` |
| `SESSION_SECRET` | Секретный ключ для подписи сессионных cookie | случайный при старте |
| `DATA_DIR` | Каталог для SQLite, распакованных курсов и медиа | `/data` |
| `PACKAGES_DIR` | Каталог для автоимпорта `.zip` при старте | `/app/packages` |
| `GOOGLE_CLIENT_ID` | OAuth Client ID для Google | — |
| `GOOGLE_CLIENT_SECRET` | OAuth Client Secret для Google | — |
| `YANDEX_CLIENT_ID` | OAuth Client ID для Яндекс ID | — |
| `YANDEX_CLIENT_SECRET` | OAuth Client Secret для Яндекс ID | — |
| `ADMIN_EMAILS` | Email администраторов через запятую | — |
| `ADMIN_YANDEX_IDS` | ID пользователей Яндекс ID с правами администратора | — |

**Redirect URI для OAuth-провайдеров:**
- Google: `{BASE_URL}/auth/google/callback`
- Яндекс ID: `{BASE_URL}/auth/yandex/callback` (права: `login:info`, `login:email`, `login:avatar`)

### Docker и тесты

```bash
docker build -t freelms .
docker run -p 8000:8000 --env-file .env -v freelms_data:/data freelms
```

```bash
pytest -v
```

---

<a id="english"></a>

## Overview & Features (EN)

**FreeLMS** is a lightweight, self-hosted Learning Management System for running SCORM 1.2 and SCORM 2004 courses with Google and Yandex ID authentication, study groups, course categories, granular access control, and CSV/XLSX reporting.

- **SCORM 1.2 & 2004 Runtime**: built-in JS API (`API` and `API_1484_11`) tracking completion, success status, scores, session time, `suspend_data`, and per-question `cmi.interactions`.
- **Resilient Package Upload**: chunked 1 MiB ZIP uploads with progress UI (bypasses reverse-proxy body limits), zip-slip and zip-bomb protection, plus optional startup import from `packages/`.
- **Authentication**: OAuth 2.0 + PKCE via **Google** and **Yandex ID**, signed `HttpOnly` cookies, CSRF protection, and security headers.
- **Administration**:
  - course categories, custom ordering, cover images, and per-course `auto_assign` toggle for new learners;
  - study groups with program progress tracking;
  - per-user course/category assignment, progress reset, account blocking, and cascade user deletion;
  - attempt filters, decoded interaction/state inspection (including iSpring `LZString` `suspend_data`), and **XLSX** / **CSV** export.
- **Learner UI Customization**: light/dark color schemes, accent colors, backgrounds, custom logo, hero banner, and footer contacts.

### Tech Stack

- **Backend**: Python 3.12, FastAPI, Uvicorn, Jinja2, SQLite (WAL mode)
- **Auth & Export**: Authlib, httpx, openpyxl, defusedxml

### Quick Start

1. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and configure your environment variables:
   ```bash
   cp .env.example .env
   ```
3. Run the server:
   ```bash
   uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```
4. Open `http://localhost:8000`.

### Environment Variables

| Variable | Description | Default |
| --- | --- | --- |
| `BASE_URL` | Public application URL (used for OAuth redirect URIs) | `http://localhost:8000` |
| `SESSION_SECRET` | Secret key for signing session cookies | ephemeral if unset |
| `DATA_DIR` | Persistent directory for SQLite DB, courses, and uploads | `/data` |
| `PACKAGES_DIR` | Directory scanned for `.zip` packages on startup | `/app/packages` |
| `GOOGLE_CLIENT_ID` | Google OAuth Client ID | — |
| `GOOGLE_CLIENT_SECRET` | Google OAuth Client Secret | — |
| `YANDEX_CLIENT_ID` | Yandex ID OAuth Client ID | — |
| `YANDEX_CLIENT_SECRET` | Yandex ID OAuth Client Secret | — |
| `ADMIN_EMAILS` | Comma-separated list of admin email addresses | — |
| `ADMIN_YANDEX_IDS` | Comma-separated list of admin Yandex IDs | — |

**OAuth Redirect URIs:**
- Google: `{BASE_URL}/auth/google/callback`
- Yandex ID: `{BASE_URL}/auth/yandex/callback` (scopes: `login:info`, `login:email`, `login:avatar`)

### Docker & Tests

```bash
docker build -t freelms .
docker run -p 8000:8000 --env-file .env -v freelms_data:/data freelms
```

```bash
pytest -v
```
