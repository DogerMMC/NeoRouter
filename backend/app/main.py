"""NeoRouter API application entry point."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select, text

from .api import admin, auth, gateway
from .api.deps import ensure_bootstrap_admin
from .config import VERSION, Settings, get_settings
from .container import AppContainer, build_container
from .db import utcnow
from .models import WorkerHeartbeat
from .plugins.base import GatewayError
from .services.accounts import refresh_plugin_records


def create_app(settings: Settings | None = None, container: AppContainer | None = None) -> FastAPI:
    container = container or build_container(settings or get_settings())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Import models and ensure schema exists (Alembic is the deployment path; create_all is a dev fallback).
        from . import models  # noqa: F401
        from .db import Base

        if not container.settings.is_production:
            Base.metadata.create_all(bind=container.engine)
        _ = container.vault
        with container.session_factory() as db:
            refresh_plugin_records(db, container.registry)
            db.commit()
        generated = ensure_bootstrap_admin(container)
        if generated:
            print("=" * 72, flush=True)
            print(f"[neorouter] Bootstrap administrator created: {container.settings.admin_username}", flush=True)
            print(f"[neorouter] One-time generated password: {generated}", flush=True)
            print("[neorouter] Store it now; it will not be shown again. Set NEOROUTER_ADMIN_PASSWORD to choose your own.", flush=True)
            print("=" * 72, flush=True)
        yield
        container.dispose()

    app = FastAPI(
        title="NeoRouter",
        version=VERSION,
        description="Multi-upstream AI gateway: OpenAI-compatible data plane, multi-type plugins, account pools, routing, metering and site operations.",
        lifespan=lifespan,
        docs_url="/admin/api/docs",
        openapi_url="/admin/api/openapi.json",
    )
    app.state.container = container

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(_request: Request, exc: GatewayError):
        headers = {}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(exc.to_openai(), status_code=exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_request: Request, exc: RequestValidationError):
        return JSONResponse(
            {"error": {"message": "请求参数校验失败", "type": "invalid_request_error", "code": "validation_error", "param": None,
                       "details": [{"loc": e["loc"], "type": e["type"]} for e in exc.errors()]}},
            status_code=422,
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(_request: Request, exc: Exception):
        print(f"[neorouter] unhandled error: {type(exc).__name__}", flush=True)
        return JSONResponse({"error": {"message": "服务器内部错误", "type": "api_error", "code": "internal_error", "param": None}}, status_code=500)

    app.include_router(gateway.router)
    app.include_router(auth.router)
    app.include_router(admin.router)

    @app.get("/health/live", tags=["health"])
    async def health_live():
        return {"status": "ok", "version": VERSION, "build_sha": container.settings.build_sha}

    @app.get("/health/ready", tags=["health"])
    async def health_ready():
        try:
            with container.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "not_ready", "version": VERSION, "database": "error"}, status_code=503)
        return {"status": "ready", "version": VERSION, "build_sha": container.settings.build_sha, "database": "ok"}

    @app.get("/api/version", tags=["health"])
    async def api_version():
        return {"version": VERSION, "build_sha": container.settings.build_sha}

    @app.get("/health/worker", tags=["health"])
    async def health_worker():
        with container.session_factory() as db:
            active = db.scalar(select(WorkerHeartbeat.worker_id).where(
                WorkerHeartbeat.build_sha == container.settings.build_sha,
                WorkerHeartbeat.status.in_(("idle", "busy")),
                WorkerHeartbeat.last_seen_at >= utcnow() - timedelta(seconds=30),
            ).limit(1))
        return JSONResponse({"status": "ready" if active else "not_ready", "build_sha": container.settings.build_sha}, status_code=200 if active else 503)

    # Serve the built management console if present (Caddy serves it directly in production).
    dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if dist.exists():
        assets = dist / "assets"

        @app.get("/assets/{path:path}", include_in_schema=False)
        async def static_assets(path: str):
            target = (assets / path).resolve()
            if not target.is_relative_to(assets.resolve()) or not target.is_file():
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            return FileResponse(target)

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa(full_path: str):
            if full_path.startswith(("v1/", "admin/api", "health/", "assets/")):
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            index = dist / "index.html"
            if index.exists():
                return FileResponse(index)
            return JSONResponse({"detail": "console not built"}, status_code=404)

    return app


app = create_app()
