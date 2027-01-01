"""Admin authentication endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Admin, AuditLog
from ..plugins.base import GatewayError
from ..security import verify_password
from .deps import audit, clear_session_cookies, create_session, current_session, get_db, set_session_cookies

router = APIRouter(prefix="/admin/api/auth", tags=["admin-auth"])


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=200)


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response, db: Session = Depends(get_db, scope="function")):
    admin = db.scalar(select(Admin).where(Admin.username == body.username))
    if admin is None or not admin.active or not verify_password(body.password, admin.password_hash, admin.password_salt):
        db.add(AuditLog(actor=body.username, action="admin.login", outcome="denied", detail={"reason": "invalid_credentials"}))
        db.commit()
        raise GatewayError(401, "invalid_credentials", "用户名或密码错误")
    record, raw = create_session(db, admin, request.app.state.container.settings)
    set_session_cookies(response, raw, record.csrf_token, request.app.state.container.settings)
    audit(db, admin.username, "admin.login", "admin", admin.id)
    return {"admin": {"id": admin.id, "username": admin.username}, "csrf_token": record.csrf_token, "expires_at": record.expires_at.isoformat() + "Z"}


@router.post("/logout")
async def logout(request: Request, response: Response, auth=Depends(current_session), db: Session = Depends(get_db, scope="function")):
    admin, record = auth
    record.revoked_at = __import__("app.db", fromlist=["utcnow"]).utcnow()
    audit(db, admin.username, "admin.logout", "admin", admin.id)
    clear_session_cookies(response)
    return {"ok": True}


@router.get("/me")
async def me(auth=Depends(current_session)):
    admin, record = auth
    return {"admin": {"id": admin.id, "username": admin.username}, "csrf_token": record.csrf_token, "expires_at": record.expires_at.isoformat() + "Z"}
