from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.auth.routes import router as auth_router
from app.auth.session import LoginRequiredError
from app.config import get_settings
from app.db import init_db
from app.importer import import_packages_on_startup
from app.routes_admin import router as admin_router
from app.routes_manager import router as manager_router
from app.routes_user import router as user_router
from app.theme import get_appearance

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing database...")
    init_db()
    logger.info("Importing SCORM packages on startup...")
    app.state.import_errors = import_packages_on_startup()
    logger.info("Startup complete (import errors: %d).", len(app.state.import_errors))
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="FreeLMS", lifespan=lifespan)
    app.state.templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
    app.state.templates.env.globals["get_appearance"] = get_appearance
    app.state.import_errors = []

    app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")

    @app.get("/scorm/runtime_api.js")
    async def scorm_runtime_js():
        return FileResponse(
            path=str(APP_DIR / "scorm" / "runtime_api.js"),
            media_type="application/javascript; charset=utf-8",
        )

    @app.exception_handler(LoginRequiredError)
    async def login_required_handler(request: Request, exc: LoginRequiredError):
        next_param = quote(exc.next_url, safe="/")
        return RedirectResponse(url=f"/login?next={next_param}", status_code=302)

    app.include_router(auth_router)
    app.include_router(user_router)
    app.include_router(admin_router)
    app.include_router(manager_router)

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        if get_settings().is_https:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    return app


app = create_app()
