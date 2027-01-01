"""Administrator session authentication and CSRF protection."""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

from fastapi import Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..container import AppContainer
from ..db import utcnow
from ..models import Admin, AdminSession, AuditLog
from ..plugins.base import GatewayError
from ..security import generate_token, hash_password, hash_secret

SESSION_COOKIE = "neorouter_session"
CSRF_COOKIE = "neorouter_csrf"
CSRF_HEADER = "x-csrf-token"


def get_container(request: Request) -> AppContainer:
    return request.app.state.container


def get_db(request: Request):
    """Use function-scoped dependencies so changes commit before sending success."""
    container: AppContainer = request.app.state.container
    session = container.session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def ensure_bootstrap_admin(container: AppContainer) -> str | None:
    """Create the single bootstrap administrator if none exists. Returns generated password once."""
    with container.session_factory() as session:
        if session.scalar(select(Admin).limit(1)) is not None:
            return None
        if container.settings.is_production and not container.settings.admin_password:
            raise RuntimeError("NEOROUTER_ADMIN_PASSWORD is required to bootstrap production")
        password = container.settings.admin_password or secrets.token_urlsafe(18)
        digest, salt = hash_password(password)
        session.add(Admin(username=container.settings.admin_username, password_hash=digest, password_salt=salt, active=True))
        session.add(AuditLog(actor="system", action="admin.bootstrap", target_type="admin", target_id=container.settings.admin_username, detail={"generated_password": container.settings.admin_password is None}))
        session.commit()
        return None if container.settings.admin_password else password


def create_session(session: Session, admin: Admin, settings) -> tuple[AdminSession, str]:
    raw = generate_token(32)
    csrf = generate_token(24)
    record = AdminSession(
        admin_id=admin.id,
        token_hash=hash_secret(raw),
        csrf_token=csrf,
        expires_at=utcnow() + timedelta(seconds=settings.session_ttl_seconds),
    )
    session.add(record)
    admin.last_login_at = utcnow()
    session.flush()
    return record, raw


def set_session_cookies(response: Response, raw: str, csrf: str, settings) -> None:
    max_age = settings.session_ttl_seconds
    response.set_cookie(
        SESSION_COOKIE,
        raw,
        max_age=max_age,
        httponly=True,
        secure=settings.effective_secure_cookies,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=max_age,
        httponly=False,
        secure=settings.effective_secure_cookies,
        samesite="strict",
        path="/",
    )


def clear_session_cookies(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


def current_session(request: Request, db: Session = Depends(get_db, scope="function")) -> tuple[Admin, AdminSession]:
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        raise GatewayError(401, "admin_unauthenticated", "管理员未登录")
    record = db.scalar(select(AdminSession).where(AdminSession.token_hash == hash_secret(raw)))
    if record is None or record.revoked_at is not None or record.expires_at <= utcnow():
        raise GatewayError(401, "admin_session_expired", "管理员会话已过期，请重新登录")
    admin = db.get(Admin, record.admin_id)
    if admin is None or not admin.active:
        raise GatewayError(401, "admin_unauthenticated", "管理员账号不可用")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        header = request.headers.get(CSRF_HEADER) or ""
        if not header or not secrets.compare_digest(header, record.csrf_token):
            raise GatewayError(403, "csrf_failed", "CSRF 校验失败")
        origin = request.headers.get("origin")
        if origin:
            host = request.headers.get("host")
            allowed_origins = {f"http://{host}", f"https://{host}"}
            if origin not in allowed_origins and origin not in request.app.state.container.settings.allowed_origins:
                raise GatewayError(403, "csrf_failed", "请求来源不被允许")
    return admin, record


def audit(db: Session, actor: str, action: str, target_type: str | None = None, target_id: str | None = None, detail: dict[str, Any] | None = None, outcome: str = "ok") -> None:
    db.add(AuditLog(actor=actor, action=action, target_type=target_type, target_id=target_id, outcome=outcome, detail=detail or {}))
