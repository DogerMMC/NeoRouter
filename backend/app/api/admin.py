"""Administration API: control plane CRUD, operations, sessions, usage, tasks and audit."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from ..config import VERSION
from ..db import utcnow
from ..models import (
    Account,
    AccountPool,
    Admin,
    AuditLog,
    Channel,
    ConfigVersion,
    GatewayKey,
    LedgerEntry,
    ModelRoute,
    OAuthState,
    PluginRecord,
    PoolMember,
    RequestRecord,
    RouteAttempt,
    Schedule,
    SiteSession,
    Task,
    TaskAttempt,
    UpstreamUsageSnapshot,
    WorkerHeartbeat,
)
from ..plugins.base import GatewayError, OperationDescriptor
from ..security import (
    CredentialError,
    generate_gateway_key,
    generate_token,
    hash_secret,
    redact_mapping,
)
from ..services.accounts import account_ref_with_credentials
from ..services.operations import create_task, find_operation, sanitize_result, task_replay_allowed
from .deps import audit, current_session, get_db

router = APIRouter(prefix="/admin/api", tags=["admin"])


# --------------------------------------------------------------------------- helpers
def _version_snapshot(db: Session, entity_type: str, entity_id: str, snapshot: dict[str, Any], actor: str) -> None:
    last = db.scalar(
        select(func.max(ConfigVersion.version)).where(ConfigVersion.entity_type == entity_type, ConfigVersion.entity_id == entity_id)
    )
    db.add(ConfigVersion(entity_type=entity_type, entity_id=entity_id, version=(last or 0) + 1, snapshot=snapshot, actor=actor))


def _clean(data: dict[str, Any], exclude: set[str] | None = None) -> dict[str, Any]:
    exclude = exclude or set()
    return {k: v for k, v in data.items() if k not in exclude}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


async def _validate_plugin_config(registry, plugin_id: str, config: dict[str, Any]) -> None:
    plugin = registry.maybe_get(plugin_id)
    if plugin is None:
        raise GatewayError(404, "plugin_not_found", f"插件 {plugin_id} 未注册")
    schema = plugin.config_schema or {}
    secret_fields = {
        "password",
        "credential",
        "api_key",
        "client_secret",
        "oauth_client_secret",
        "token",
        "access_token",
        "refresh_token",
        "cookie",
        "authorization",
        "extra_headers",
        "session_cookie",
    }
    if any(key.lower() in secret_fields for key in config):
        raise GatewayError(400, "invalid_config", "渠道配置不能包含凭据或任意转发请求头；请使用账号凭据库")
    for field in ("base_url", "oauth_authorize_url", "oauth_token_url"):
        if field in config:
            from urllib.parse import urlsplit

            from ..security import validate_url_syntax

            try:
                url = validate_url_syntax(str(config[field]))
                if urlsplit(url).query:
                    raise ValueError("配置地址不能包含查询参数")
            except ValueError as exc:
                raise GatewayError(400, "invalid_config", "渠道配置地址无效") from exc
    for key in schema.get("required") or []:
        if not config.get(key):
            raise GatewayError(400, "invalid_config", f"缺少必填配置：{key}")
    try:
        await plugin.validate_config(config)
    except ValueError as exc:
        raise GatewayError(400, "invalid_config", str(exc)) from exc


def _operation_or_404(registry, plugin_id: str, operation_id: str) -> OperationDescriptor:
    return find_operation(registry, plugin_id, operation_id)


# --------------------------------------------------------------------------- plugins & system
@router.get("/plugins")
async def list_plugins(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    records = list(db.scalars(select(PluginRecord).order_by(PluginRecord.plugin_id)).all())
    return {
        "plugins": [
            {
                "plugin_id": r.plugin_id,
                "version": r.version,
                "contract_version": r.contract_version,
                "enabled": r.enabled,
                "status": r.status,
                "manifest": r.manifest,
                "ready_at": _iso(r.ready_at),
            }
            for r in records
        ]
    }


@router.post("/plugins/{plugin_id}/enabled")
async def set_plugin_enabled(
    plugin_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)
):
    admin, _ = auth
    body = await request.json()
    enabled = bool(body.get("enabled", True))
    record = db.get(PluginRecord, plugin_id)
    if record is None:
        raise GatewayError(404, "plugin_not_found", "插件不存在")
    if enabled and record.status == "incompatible":
        raise GatewayError(409, "plugin_incompatible", "插件契约主版本不兼容，不能启用")
    record.enabled = enabled
    audit(db, admin.username, "plugin.toggle", "plugin", plugin_id, {"enabled": enabled})
    return {"plugin_id": plugin_id, "enabled": enabled}


@router.get("/system")
async def system_info(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    container = request.app.state.container
    settings = container.settings
    workers = list(db.scalars(select(WorkerHeartbeat)).all())
    plugins = list(db.scalars(select(PluginRecord)).all())
    now = utcnow()
    return {
        "version": VERSION,
        "build_sha": settings.build_sha,
        "environment": settings.env,
        "database": "sqlite" if settings.effective_database_url.startswith("sqlite") else "postgresql",
        "worker_online": any(
            w.build_sha == settings.build_sha and w.status in ("idle", "busy") and (now - w.last_seen_at).total_seconds() <= 30
            for w in workers
        ),
        "workers": [
            {
                "worker_id": w.worker_id,
                "version": w.version,
                "status": w.status,
                "last_seen_at": _iso(w.last_seen_at),
                "processed_tasks": w.processed_tasks,
            }
            for w in workers
        ],
        "plugins": [
            {
                "plugin_id": p.plugin_id,
                "version": p.version,
                "status": p.status,
                "enabled": p.enabled,
                "contract_version": p.contract_version,
            }
            for p in plugins
        ],
        "key_storage": {
            "mode": "encrypted_file_vault",
            "encryption": "Fernet (AES-128-CBC + HMAC)",
            "production_key_required": settings.is_production,
        },
        "secure_cookies": settings.effective_secure_cookies,
        "allow_private_upstreams": settings.effective_allow_private_upstreams,
    }


@router.get("/schedules")
async def list_schedules(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    items = list(db.scalars(select(Schedule).order_by(Schedule.name)).all())
    return {
        "schedules": [
            {
                "id": s.id,
                "name": s.name,
                "task_type": s.task_type,
                "operation_id": s.operation_id,
                "interval_seconds": s.interval_seconds,
                "enabled": s.enabled,
                "next_run_at": _iso(s.next_run_at),
                "last_run_at": _iso(s.last_run_at),
            }
            for s in items
        ]
    }


@router.post("/schedules")
async def upsert_schedule(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    body = await request.json()
    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
        raise GatewayError(400, "invalid_schedule", "计划名称必须是字符串")
    name = str(body.get("name") or "").strip()
    task_type = str(body.get("task_type") or "")
    operation_id = body.get("operation_id") or None
    interval = body.get("interval_seconds")
    enabled = body.get("enabled", True)
    if type(interval) is not int or interval > 2147483647 or not isinstance(enabled, bool):
        raise GatewayError(400, "invalid_schedule", "间隔必须是整数，enabled 必须是布尔值")
    if not name or len(name) > 120 or task_type not in ("operation", "usage_sync"):
        raise GatewayError(400, "invalid_schedule", "name 必填且 task_type 必须为 operation 或 usage_sync")
    if interval < 60:
        raise GatewayError(400, "invalid_schedule", "interval_seconds 不能小于 60")
    if task_type == "usage_sync":
        if operation_id not in (None, "fetch_usage"):
            raise GatewayError(400, "invalid_schedule", "用量同步只能执行 fetch_usage")
        operation_id = "fetch_usage"
    if task_type == "operation":
        if not operation_id:
            raise GatewayError(400, "invalid_schedule", "operation 调度需要 operation_id")
        found = False
        for plugin in request.app.state.container.registry.all():
            if any(
                op.operation_id == operation_id
                and op.schedule_allowed
                and op.scope == "account"
                and not op.requires_confirmation
                and op.kind != "high_impact"
                for op in plugin.operations()
            ):
                found = True
        if not found:
            raise GatewayError(400, "operation_not_schedulable", "没有插件声明该操作可定时执行")
    schedule = db.scalar(select(Schedule).where(Schedule.name == name))
    if schedule is None:
        schedule = Schedule(
            name=name,
            task_type=task_type,
            operation_id=operation_id,
            interval_seconds=interval,
            enabled=enabled,
            next_run_at=utcnow() + timedelta(seconds=interval),
        )
        db.add(schedule)
    else:
        if schedule.interval_seconds != interval or not schedule.enabled or schedule.operation_id != operation_id:
            schedule.next_run_at = utcnow() + timedelta(seconds=interval)
        schedule.task_type = task_type
        schedule.operation_id = operation_id
        schedule.interval_seconds = interval
        schedule.enabled = enabled
        if schedule.next_run_at is None:
            schedule.next_run_at = utcnow() + timedelta(seconds=interval)
    audit(
        db,
        admin.username,
        "schedule.upsert",
        "schedule",
        name,
        {"task_type": task_type, "operation_id": operation_id, "interval_seconds": interval},
    )
    db.flush()
    return {"id": schedule.id, "name": schedule.name, "interval_seconds": schedule.interval_seconds, "enabled": schedule.enabled}


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(schedule_id: str, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    schedule = db.get(Schedule, schedule_id)
    if schedule is None:
        raise GatewayError(404, "schedule_not_found", "计划任务不存在")
    db.delete(schedule)
    audit(db, admin.username, "schedule.delete", "schedule", schedule_id, {"name": schedule.name})
    return {"deleted": True}


# --------------------------------------------------------------------------- channels
@router.get("/channels")
async def list_channels(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    channels = list(db.scalars(select(Channel).order_by(Channel.created_at)).all())
    out = []
    for channel in channels:
        plugin = db.get(PluginRecord, channel.plugin_id)
        accounts = list(db.scalars(select(Account).where(Account.channel_id == channel.id)).all())
        out.append(
            {
                "id": channel.id,
                "name": channel.name,
                "plugin_id": channel.plugin_id,
                "region": channel.region,
                "enabled": channel.enabled,
                "max_concurrency": channel.max_concurrency,
                "rpm": channel.rpm,
                "notes": channel.notes,
                "config": {k: v for k, v in (channel.config or {}).items() if k not in {"api_key", "secret", "token", "password"}},
                "plugin_status": plugin.status if plugin else "missing",
                "plugin_version": plugin.version if plugin else None,
                "account_count": len(accounts),
                "active_account_count": sum(1 for a in accounts if a.enabled and a.auth_status == "active" and not a.reauth_required),
                "created_at": _iso(channel.created_at),
            }
        )
    return {"channels": out}


@router.post("/channels")
async def create_channel(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    body = await request.json()
    name = str(body.get("name") or "").strip()
    plugin_id = str(body.get("plugin_id") or "")
    config = body.get("config") or {}
    if not name:
        raise GatewayError(400, "invalid_channel", "渠道名称必填")
    if not isinstance(config, dict):
        raise GatewayError(400, "invalid_channel", "config 必须是对象")
    await _validate_plugin_config(request.app.state.container.registry, plugin_id, config)
    record = db.get(PluginRecord, plugin_id)
    if record is None or not record.enabled:
        raise GatewayError(409, "plugin_unavailable", "插件未启用")
    channel = Channel(
        name=name,
        plugin_id=plugin_id,
        region=str(body.get("region") or "default"),
        config=config,
        enabled=bool(body.get("enabled", True)),
        max_concurrency=int(body.get("max_concurrency") or 16),
        rpm=body.get("rpm"),
        notes=body.get("notes"),
    )
    db.add(channel)
    db.flush()
    _version_snapshot(
        db, "channel", channel.id, {"name": name, "plugin_id": plugin_id, "config": config, "region": channel.region}, admin.username
    )
    audit(db, admin.username, "channel.create", "channel", channel.id, {"name": name, "plugin_id": plugin_id})
    return {"id": channel.id, "name": channel.name, "plugin_id": channel.plugin_id}


@router.patch("/channels/{channel_id}")
async def update_channel(channel_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise GatewayError(404, "channel_not_found", "渠道不存在")
    body = await request.json()
    if "config" in body:
        config = body["config"] or {}
        if not isinstance(config, dict):
            raise GatewayError(400, "invalid_config", "config 必须是对象")
        await _validate_plugin_config(request.app.state.container.registry, channel.plugin_id, config)
        channel.config = config
    for field in ("name", "region", "notes"):
        if field in body:
            setattr(channel, field, body[field])
    if "enabled" in body:
        channel.enabled = bool(body["enabled"])
    if "max_concurrency" in body:
        channel.max_concurrency = int(body["max_concurrency"])
    if "rpm" in body:
        channel.rpm = body["rpm"]
    db.flush()
    _version_snapshot(
        db,
        "channel",
        channel.id,
        {
            "name": channel.name,
            "plugin_id": channel.plugin_id,
            "config": channel.config,
            "region": channel.region,
            "enabled": channel.enabled,
        },
        admin.username,
    )
    audit(db, admin.username, "channel.update", "channel", channel.id, {"enabled": channel.enabled})
    return {"id": channel.id, "name": channel.name, "enabled": channel.enabled}


@router.delete("/channels/{channel_id}")
async def delete_channel(channel_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise GatewayError(404, "channel_not_found", "渠道不存在")
    account_ids = list(db.scalars(select(Account.id).where(Account.channel_id == channel_id)).all())
    for aid in account_ids:
        account = db.get(Account, aid)
        if account is not None:
            request.app.state.container.vault.delete(account.credential_ref)
    db.delete(channel)
    audit(db, admin.username, "channel.delete", "channel", channel_id, {"name": channel.name, "accounts_removed": len(account_ids)})
    return {"deleted": True}


@router.get("/channels/{channel_id}/versions")
async def channel_versions(channel_id: str, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    rows = list(
        db.scalars(
            select(ConfigVersion)
            .where(ConfigVersion.entity_type == "channel", ConfigVersion.entity_id == channel_id)
            .order_by(desc(ConfigVersion.version))
        ).all()
    )
    return {"versions": [{"version": r.version, "actor": r.actor, "created_at": _iso(r.created_at), "snapshot": r.snapshot} for r in rows]}


# --------------------------------------------------------------------------- accounts
def _account_view(account: Account, channel: Channel | None = None) -> dict[str, Any]:
    return {
        "id": account.id,
        "name": account.name,
        "channel_id": account.channel_id,
        "channel_name": channel.name if channel else None,
        "plugin_id": channel.plugin_id if channel else None,
        "auth_type": account.auth_type,
        "auth_status": account.auth_status,
        "enabled": account.enabled,
        "reauth_required": account.reauth_required,
        "credential_hint": account.credential_hint,
        "credential_expires_at": _iso(account.credential_expires_at),
        "timezone": account.timezone,
        "max_concurrency": account.max_concurrency,
        "priority": account.priority,
        "weight": account.weight,
        "balance": account.balance,
        "balance_currency": account.balance_currency,
        "balance_updated_at": _iso(account.balance_updated_at),
        "entitlement": account.entitlement,
        "capabilities": account.capabilities,
        "last_error": account.last_error,
        "last_checked_at": _iso(account.last_checked_at),
        "cooldown_until": _iso(account.cooldown_until),
        "cooldown_reason": account.cooldown_reason,
        "created_at": _iso(account.created_at),
    }


@router.get("/accounts")
async def list_accounts(channel_id: str | None = None, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    query = select(Account).order_by(Account.created_at)
    if channel_id:
        query = query.where(Account.channel_id == channel_id)
    accounts = list(db.scalars(query).all())
    out = []
    for account in accounts:
        channel = db.get(Channel, account.channel_id)
        view = _account_view(account, channel)
        plugin = db.get(PluginRecord, channel.plugin_id) if channel else None
        view["plugin_static_capabilities"] = (plugin.manifest or {}).get("capabilities", []) if plugin else []
        out.append(view)
    return {"accounts": out}


@router.post("/accounts")
async def create_account(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    container = request.app.state.container
    body = await request.json()
    channel = db.get(Channel, str(body.get("channel_id") or ""))
    if channel is None:
        raise GatewayError(404, "channel_not_found", "渠道不存在")
    name = str(body.get("name") or "").strip()
    if not name:
        raise GatewayError(400, "invalid_account", "账号名称必填")
    auth_type = str(body.get("auth_type") or "api_key")
    plugin = container.registry.get(channel.plugin_id)
    if auth_type not in plugin.auth_types:
        raise GatewayError(400, "invalid_auth_type", f"插件 {channel.plugin_id} 支持的授权方式：{', '.join(plugin.auth_types)}")
    credential = body.get("credential") or {}
    if not isinstance(credential, dict):
        raise GatewayError(400, "invalid_account", "credential 必须是对象")
    ref = "cred_" + secrets.token_hex(12)
    try:
        timezone_name = str(body.get("timezone") or "Asia/Shanghai")
        from zoneinfo import ZoneInfo

        ZoneInfo(timezone_name)
    except Exception as exc:  # noqa: BLE001
        raise GatewayError(400, "invalid_account", "timezone 必须是有效的 IANA 时区") from exc
    account = Account(
        channel_id=channel.id,
        name=name,
        auth_type=auth_type,
        credential_ref=ref,
        timezone=timezone_name,
        max_concurrency=int(body.get("max_concurrency") or 4),
        priority=int(body.get("priority") or 100),
        weight=int(body.get("weight") or 100),
        auth_status="pending",
        capabilities=[],
        entitlement={},
    )
    db.add(account)
    db.flush()
    if credential:
        container.vault.put(ref, credential)
        hint_source = credential.get("api_key") or credential.get("access_token") or ""
        account.credential_hint = (str(hint_source)[:3] + "••••" + str(hint_source)[-4:]) if len(str(hint_source)) > 8 else "••••"
        account.auth_status = "pending"
    audit(db, admin.username, "account.create", "account", account.id, {"name": name, "channel_id": channel.id, "auth_type": auth_type})
    return {"id": account.id, "name": account.name, "auth_status": account.auth_status}


@router.patch("/accounts/{account_id}")
async def update_account(account_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    container = request.app.state.container
    account = db.get(Account, account_id)
    if account is None:
        raise GatewayError(404, "account_not_found", "账号不存在")
    body = await request.json()
    if "enabled" in body:
        account.enabled = bool(body["enabled"])
        if not account.enabled:
            for site in db.scalars(select(SiteSession).where(SiteSession.account_id == account.id, SiteSession.status == "active")).all():
                site.status = "revoked"
                site.revoked_at = utcnow()
    for field in ("name", "timezone", "priority", "weight", "max_concurrency"):
        if field in body:
            if field == "timezone":
                from zoneinfo import ZoneInfo

                try:
                    ZoneInfo(str(body[field]))
                except Exception as exc:  # noqa: BLE001
                    raise GatewayError(400, "invalid_account", "timezone 必须是有效的 IANA 时区") from exc
            setattr(account, field, int(body[field]) if field in ("priority", "weight", "max_concurrency") else body[field])
    if body.get("clear_cooldown"):
        account.cooldown_until = None
        account.cooldown_reason = None
    if "credential" in body and isinstance(body["credential"], dict) and body["credential"]:
        ref = account.credential_ref or ("cred_" + secrets.token_hex(12))
        container.vault.put(ref, body["credential"])
        account.credential_ref = ref
        hint_source = body["credential"].get("api_key") or body["credential"].get("access_token") or ""
        account.credential_hint = (str(hint_source)[:3] + "••••" + str(hint_source)[-4:]) if len(str(hint_source)) > 8 else "••••"
        account.auth_status = "pending"
        account.reauth_required = False
        account.last_error = None
    audit(db, admin.username, "account.update", "account", account.id, {k: v for k, v in body.items() if k != "credential"})
    return {"id": account.id, "enabled": account.enabled, "auth_status": account.auth_status}


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    account = db.get(Account, account_id)
    if account is None:
        raise GatewayError(404, "account_not_found", "账号不存在")
    request.app.state.container.vault.delete(account.credential_ref)
    for site in db.scalars(select(SiteSession).where(SiteSession.account_id == account.id, SiteSession.status == "active")).all():
        site.status = "revoked"
        site.revoked_at = utcnow()
    db.delete(account)
    audit(db, admin.username, "account.delete", "account", account_id, {"name": account.name})
    return {"deleted": True}


@router.get("/accounts/{account_id}/operations")
async def account_operations(
    account_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)
):
    account = db.get(Account, account_id)
    if account is None:
        raise GatewayError(404, "account_not_found", "账号不存在")
    channel = db.get(Channel, account.channel_id)
    plugin = request.app.state.container.registry.maybe_get(channel.plugin_id) if channel else None
    if plugin is None:
        raise GatewayError(404, "plugin_not_found", "插件未注册")
    static = set(plugin.static_capabilities)
    actual = set(account.capabilities or [])
    return {
        "plugin_id": plugin.plugin_id,
        "plugin_capabilities": sorted(static),
        "account_capabilities": sorted(actual),
        "effective_capabilities": sorted(static & actual) if actual else [],
        "capability_source": "plugin static ∩ account entitlement ∩ model route ∩ health",
        "operations": [op.to_dict() for op in plugin.operations()],
        "recent_tasks": [
            {
                "id": t.id,
                "operation_id": t.operation_id,
                "status": t.status,
                "created_at": _iso(t.created_at),
                "finished_at": _iso(t.finished_at),
                "last_error": t.last_error,
                "result": t.result,
            }
            for t in db.scalars(select(Task).where(Task.account_id == account.id).order_by(desc(Task.created_at)).limit(20)).all()
        ],
    }


@router.post("/accounts/{account_id}/operations/{operation_id}")
async def run_account_operation(
    account_id: str, operation_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)
):
    admin, _ = auth
    container = request.app.state.container
    account = db.get(Account, account_id)
    if account is None:
        raise GatewayError(404, "account_not_found", "账号不存在")
    body = await request.json() if await request.body() else {}
    params = body.get("params") or {}
    task, created = create_task(
        db,
        task_type="operation",
        operation_id=operation_id,
        account=account,
        registry=container.registry,
        params=params,
        trigger="manual",
        actor=admin.username,
    )
    audit(
        db,
        admin.username,
        f"operation.{operation_id}",
        "account",
        account.id,
        {"task_id": task.id, "created": created, "params": redact_mapping(params)},
    )
    db.flush()
    return {"task_id": task.id, "status": task.status, "created": created, "idempotency_key": task.idempotency_key}


@router.post("/accounts/{account_id}/test")
async def test_account(account_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    """Synchronous credential verification (connection test)."""
    admin, _ = auth
    container = request.app.state.container
    account = db.get(Account, account_id)
    if account is None:
        raise GatewayError(404, "account_not_found", "账号不存在")
    channel = db.get(Channel, account.channel_id)
    plugin = container.registry.get(channel.plugin_id)
    try:
        account_ref = account_ref_with_credentials(container.vault, account, channel)
        op_id = "check_account" if any(op.operation_id == "check_account" for op in plugin.operations()) else "check_auth"
        result = sanitize_result(await plugin.execute_operation(op_id, account_ref, dict(channel.config or {}), {}))
    except CredentialError as exc:
        raise GatewayError(400, "credential_missing", str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        from ..plugins.base import UpstreamCallError

        message = getattr(exc, "code", "upstream_connection_failed")
        account.last_error = message[:500]
        account.last_checked_at = utcnow()
        if isinstance(exc, UpstreamCallError) and (exc.challenge or exc.outcome == "auth_failed"):
            account.auth_status = "needs_reauth"
            account.reauth_required = True
        audit(db, admin.username, "account.test", "account", account.id, {"ok": False, "error": message[:200]}, outcome="failed")
        db.commit()
        raise GatewayError(400, "connection_test_failed", f"连接测试失败：{message}"[:400]) from exc
    account.last_checked_at = utcnow()
    if result.get("status") not in ("active", "ok", "valid"):
        account.auth_status = "needs_reauth"
        account.reauth_required = True
        audit(db, admin.username, "account.test", "account", account.id, {"ok": False}, outcome="failed")
        db.commit()
        raise GatewayError(400, "connection_test_failed", "上游账号授权未生效")
    account.last_error = None
    account.auth_status = "active"
    account.reauth_required = False
    account.cooldown_until = None
    account.cooldown_reason = None
    if result.get("capabilities"):
        account.capabilities = list(result["capabilities"])
    ent = dict(account.entitlement or {})
    for key in ("plan", "expires_at", "renews_at", "entitlements", "capabilities"):
        if key in result:
            ent[key] = result[key]
    account.entitlement = ent
    audit(db, admin.username, "account.test", "account", account.id, {"ok": True})
    return {"ok": True, "result": result, "auth_status": account.auth_status}


@router.post("/accounts/{account_id}/reauth")
async def reauth_account(account_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    """Start re-authorization: marks account pending and returns required steps (credential or OAuth URL)."""
    admin, _ = auth
    container = request.app.state.container
    account = db.get(Account, account_id)
    if account is None:
        raise GatewayError(404, "account_not_found", "账号不存在")
    channel = db.get(Channel, account.channel_id)
    body = await request.json() if await request.body() else {}
    if body.get("credential") and isinstance(body["credential"], dict):
        ref = account.credential_ref or ("cred_" + secrets.token_hex(12))
        container.vault.put(ref, body["credential"])
        account.credential_ref = ref
        hint_source = body["credential"].get("api_key") or body["credential"].get("access_token") or ""
        account.credential_hint = (str(hint_source)[:3] + "••••" + str(hint_source)[-4:]) if len(str(hint_source)) > 8 else "••••"
        account.auth_status = "pending"
        account.reauth_required = False
        account.last_error = None
        audit(db, admin.username, "account.reauth.credential", "account", account.id)
        return {"mode": "credential_submitted", "next": "run test connection to activate"}
    plugin = container.registry.get(channel.plugin_id)
    if "oauth" in plugin.auth_types and (channel.config or {}).get("oauth_authorize_url"):
        return await _start_oauth(request, db, admin, channel, account.name, account_id=account.id)
    account.auth_status = "needs_reauth"
    account.reauth_required = True
    audit(db, admin.username, "account.reauth.required", "account", account.id)
    return {"mode": "credential_required", "message": "请提交新的上游凭据或 API Key 后执行连接测试", "auth_types": plugin.auth_types}


# --------------------------------------------------------------------------- OAuth (PKCE)
async def _start_oauth(
    request: Request, db: Session, admin: Admin, channel: Channel, account_name: str, account_id: str | None = None
) -> dict[str, Any]:
    import json

    authenticated_admin, session = current_session(request, db)
    if authenticated_admin.id != admin.id:
        raise GatewayError(403, "oauth_state_mismatch", "管理员会话不匹配")
    config = channel.config or {}
    authorize_url = str(config.get("oauth_authorize_url") or "")
    client_id = str(config.get("oauth_client_id") or "")
    if not authorize_url or not client_id:
        raise GatewayError(400, "oauth_not_configured", "渠道未配置 oauth_authorize_url / oauth_client_id")
    verifier = generate_token(48)
    challenge = __import__("base64").urlsafe_b64encode(__import__("hashlib").sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = generate_token(24)
    redirect_uri = str(config.get("oauth_redirect_uri") or str(request.base_url).rstrip("/") + "/admin/api/auth/oauth/callback")
    state_row = OAuthState(
        state_hash=hash_secret(state),
        admin_session_id=session.id,
        channel_id=channel.id,
        account_name=account_name,
        # Versioned payload fits the existing column and binds reauth to an immutable account ID.
        code_verifier=json.dumps([1, verifier, account_id], separators=(",", ":")),
        redirect_uri=redirect_uri,
        expires_at=utcnow() + timedelta(minutes=10),
    )
    db.add(state_row)
    db.flush()
    scope = str(config.get("oauth_scope") or "")
    from urllib.parse import urlencode

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if scope:
        params["scope"] = scope
    url = authorize_url + ("&" if "?" in authorize_url else "?") + urlencode(params)
    audit(db, admin.username, "oauth.begin", "channel", channel.id, {"account_name": account_name})
    return {"mode": "oauth", "authorize_url": url, "state_expires_in": 600, "account_id": account_id}


@router.post("/channels/{channel_id}/oauth/begin")
async def begin_oauth(channel_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    channel = db.get(Channel, channel_id)
    if channel is None:
        raise GatewayError(404, "channel_not_found", "渠道不存在")
    body = await request.json() if await request.body() else {}
    name = str(body.get("account_name") or "").strip()
    if not name:
        raise GatewayError(400, "invalid_account", "account_name 必填")
    return await _start_oauth(request, db, admin, channel, name)


@router.get("/auth/oauth/callback")
async def oauth_callback(
    request: Request,
    code: str = Query(default=""),
    state: str = Query(default=""),
    db: Session = Depends(get_db, scope="function"),
    auth=Depends(current_session),
):
    """OAuth redirect endpoint. Exchanges the code server-side and stores tokens in the credential vault."""
    import json

    from sqlalchemy import update

    from ..plugins.transport import UpstreamTransport

    admin, session = auth
    container = request.app.state.container
    if not code or not state:
        raise GatewayError(400, "oauth_invalid_callback", "缺少 code 或 state")
    row = db.scalar(select(OAuthState).where(OAuthState.state_hash == hash_secret(state)))
    if row is None or row.consumed_at is not None or row.expires_at <= utcnow():
        raise GatewayError(400, "oauth_state_invalid", "授权状态无效、已使用或已过期，请重新发起授权")
    if not secrets.compare_digest(row.admin_session_id, session.id):
        raise GatewayError(403, "oauth_state_mismatch", "授权状态与当前管理员会话不匹配")
    try:
        version, verifier, account_id = json.loads(row.code_verifier)
        if version != 1 or not isinstance(verifier, str) or not verifier or (account_id is not None and not isinstance(account_id, str)):
            raise ValueError("invalid state payload")
    except (ValueError, TypeError):
        raise GatewayError(400, "oauth_state_invalid", "授权状态无效，请重新发起授权")
    channel = db.get(Channel, row.channel_id)
    if channel is None:
        raise GatewayError(404, "channel_not_found", "渠道不存在")
    config = channel.config or {}
    token_url = str(config.get("oauth_token_url") or "")
    client_id = str(config.get("oauth_client_id") or "")
    if not token_url or not client_id:
        raise GatewayError(400, "oauth_not_configured", "渠道未配置 oauth_token_url / oauth_client_id")
    account = db.get(Account, account_id) if account_id is not None else None
    if account_id is not None and (account is None or account.channel_id != channel.id):
        raise GatewayError(404, "account_not_found", "原授权账号不存在，请重新发起授权")
    # Commit the conditional claim before sending a one-use code to the provider.
    claimed = db.execute(
        update(OAuthState)
        .where(
            OAuthState.id == row.id,
            OAuthState.admin_session_id == session.id,
            OAuthState.consumed_at.is_(None),
            OAuthState.expires_at > utcnow(),
        )
        .values(consumed_at=utcnow())
    )
    if claimed.rowcount != 1:
        raise GatewayError(400, "oauth_state_invalid", "授权状态无效、已使用或已过期，请重新发起授权")
    redirect_uri = row.redirect_uri
    account_name = row.account_name
    db.commit()
    transport = UpstreamTransport(container.settings)
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    try:
        result = await transport.request("POST", token_url, headers=headers, form=form, timeout=20.0, redirect_policy="deny")
    except Exception as exc:  # noqa: BLE001
        raise GatewayError(502, "oauth_exchange_failed", "交换令牌失败，请重新发起授权") from exc
    data = result.data if isinstance(result.data, dict) else {}
    if not 200 <= result.status < 300 or not isinstance(data.get("access_token"), str) or not data["access_token"]:
        raise GatewayError(502, "oauth_exchange_failed", "上游未返回访问令牌")
    try:
        expires_at = utcnow() + timedelta(seconds=int(data["expires_in"])) if data.get("expires_in") is not None else None
    except (ValueError, TypeError, OverflowError) as exc:
        raise GatewayError(502, "oauth_exchange_failed", "上游返回的令牌有效期无效") from exc
    # Reload after the exchange so deleted or moved targets cannot be recreated.
    account = db.get(Account, account_id, populate_existing=True) if account_id is not None else None
    if account_id is not None and (account is None or account.channel_id != channel.id):
        raise GatewayError(404, "account_not_found", "原授权账号不存在，请重新发起授权")
    ref = "cred_" + secrets.token_hex(12)
    credential = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "token_type": data.get("token_type", "Bearer"),
        "expires_in": data.get("expires_in"),
        "scope": data.get("scope"),
    }
    container.vault.put(ref, credential)
    old_ref = account.credential_ref if account is not None else None
    if account is None:
        account = Account(
            channel_id=channel.id,
            name=account_name,
            auth_type="oauth",
            credential_ref=ref,
            credential_hint="oauth••••",
            auth_status="pending",
            timezone="UTC",
        )
        db.add(account)
    else:
        account.credential_ref = ref
        account.auth_type = "oauth"
        account.credential_hint = "oauth••••"
    account.credential_expires_at = expires_at
    account.auth_status = "active"
    account.reauth_required = False
    account.last_error = None
    try:
        db.flush()
        audit(db, admin.username, "oauth.complete", "account", account.id, {"channel_id": channel.id, "name": account.name})
        db.commit()
    except Exception:
        db.rollback()
        container.vault.delete(ref)
        raise
    container.vault.delete(old_ref)
    return {"ok": True, "account_id": account.id, "message": "授权完成，凭据已加密保存；请运行连接测试以同步权益。"}


# --------------------------------------------------------------------------- pools & routes
@router.get("/pools")
async def list_pools(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    pools = list(db.scalars(select(AccountPool).order_by(AccountPool.name)).all())
    out = []
    for pool in pools:
        members = list(db.scalars(select(PoolMember).where(PoolMember.pool_id == pool.id)).all())
        member_views = []
        for member in members:
            account = db.get(Account, member.account_id)
            channel = db.get(Channel, account.channel_id) if account else None
            member_views.append(
                {
                    "id": member.id,
                    "account_id": member.account_id,
                    "account_name": account.name if account else None,
                    "channel_name": channel.name if channel else None,
                    "plugin_id": channel.plugin_id if channel else None,
                    "auth_status": account.auth_status if account else None,
                    "enabled": member.enabled,
                    "account_enabled": account.enabled if account else False,
                    "priority": member.priority,
                    "weight": member.weight,
                    "health": "unavailable"
                    if (not account or not account.enabled or account.auth_status != "active" or account.reauth_required)
                    else ("cooling_down" if account.cooldown_until and account.cooldown_until > utcnow() else "healthy"),
                }
            )
        out.append(
            {"id": pool.id, "name": pool.name, "description": pool.description, "members": member_views, "member_count": len(member_views)}
        )
    return {"pools": out}


@router.post("/pools")
async def create_pool(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    body = await request.json()
    name = str(body.get("name") or "").strip()
    if not name:
        raise GatewayError(400, "invalid_pool", "账号池名称必填")
    if db.scalar(select(AccountPool).where(AccountPool.name == name)) is not None:
        raise GatewayError(409, "pool_exists", "账号池名称已存在")
    pool = AccountPool(name=name, description=body.get("description"))
    db.add(pool)
    db.flush()
    audit(db, admin.username, "pool.create", "pool", pool.id, {"name": name})
    return {"id": pool.id, "name": pool.name}


@router.patch("/pools/{pool_id}")
async def update_pool(pool_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    pool = db.get(AccountPool, pool_id)
    if pool is None:
        raise GatewayError(404, "pool_not_found", "账号池不存在")
    body = await request.json()
    if "name" in body:
        pool.name = str(body["name"]).strip()
    if "description" in body:
        pool.description = body["description"]
    audit(db, admin.username, "pool.update", "pool", pool_id)
    return {"id": pool.id, "name": pool.name}


@router.delete("/pools/{pool_id}")
async def delete_pool(pool_id: str, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    pool = db.get(AccountPool, pool_id)
    if pool is None:
        raise GatewayError(404, "pool_not_found", "账号池不存在")
    db.delete(pool)
    audit(db, admin.username, "pool.delete", "pool", pool_id, {"name": pool.name})
    return {"deleted": True}


@router.post("/pools/{pool_id}/members")
async def add_pool_member(pool_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    pool = db.get(AccountPool, pool_id)
    if pool is None:
        raise GatewayError(404, "pool_not_found", "账号池不存在")
    body = await request.json()
    account = db.get(Account, str(body.get("account_id") or ""))
    if account is None:
        raise GatewayError(404, "account_not_found", "账号不存在")
    existing = db.scalar(select(PoolMember).where(PoolMember.pool_id == pool_id, PoolMember.account_id == account.id))
    if existing is not None:
        raise GatewayError(409, "member_exists", "账号已在该账号池中")
    member = PoolMember(
        pool_id=pool_id,
        account_id=account.id,
        priority=int(body.get("priority") or 100),
        weight=int(body.get("weight") or 100),
        enabled=bool(body.get("enabled", True)),
    )
    db.add(member)
    db.flush()
    audit(db, admin.username, "pool.member.add", "pool", pool_id, {"account_id": account.id, "priority": member.priority})
    return {"id": member.id, "pool_id": pool_id, "account_id": account.id}


@router.patch("/pools/{pool_id}/members/{member_id}")
async def update_pool_member(
    pool_id: str, member_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)
):
    admin, _ = auth
    member = db.get(PoolMember, member_id)
    if member is None or member.pool_id != pool_id:
        raise GatewayError(404, "member_not_found", "账号池成员不存在")
    body = await request.json()
    for field in ("priority", "weight"):
        if field in body:
            setattr(member, field, int(body[field]))
    if "enabled" in body:
        member.enabled = bool(body["enabled"])
    audit(db, admin.username, "pool.member.update", "pool", pool_id, {"member_id": member_id, "enabled": member.enabled})
    return {"id": member.id, "enabled": member.enabled, "priority": member.priority, "weight": member.weight}


@router.delete("/pools/{pool_id}/members/{member_id}")
async def remove_pool_member(pool_id: str, member_id: str, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    member = db.get(PoolMember, member_id)
    if member is None or member.pool_id != pool_id:
        raise GatewayError(404, "member_not_found", "账号池成员不存在")
    db.delete(member)
    audit(db, admin.username, "pool.member.remove", "pool", pool_id, {"member_id": member_id})
    return {"deleted": True}


def _route_view(db: Session, route: ModelRoute) -> dict[str, Any]:
    pool = db.get(AccountPool, route.pool_id)
    return {
        "id": route.id,
        "public_model": route.public_model,
        "pool_id": route.pool_id,
        "pool_name": pool.name if pool else None,
        "upstream_model": route.upstream_model,
        "plugin_id": route.plugin_id,
        "channel_id": route.channel_id,
        "priority": route.priority,
        "weight": route.weight,
        "enabled": route.enabled,
        "capabilities": route.capabilities,
        "max_concurrency": route.max_concurrency,
        "fallback_allowed": route.fallback_allowed,
        "notes": route.notes,
        "created_at": _iso(route.created_at),
    }


@router.get("/routes")
async def list_routes(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    routes = list(db.scalars(select(ModelRoute).order_by(ModelRoute.public_model, ModelRoute.priority)).all())
    return {"routes": [_route_view(db, r) for r in routes]}


def _validate_route(db: Session, body: dict[str, Any]) -> None:
    if not str(body.get("public_model") or "").strip():
        raise GatewayError(400, "invalid_route", "public_model 必填")
    if not str(body.get("upstream_model") or "").strip():
        raise GatewayError(400, "invalid_route", "upstream_model 必填")
    pool = db.get(AccountPool, str(body.get("pool_id") or ""))
    if pool is None:
        raise GatewayError(404, "pool_not_found", "账号池不存在")
    if body.get("plugin_id"):
        if db.get(PluginRecord, str(body["plugin_id"])) is None:
            raise GatewayError(404, "plugin_not_found", "插件不存在")
    if body.get("channel_id"):
        if db.get(Channel, str(body["channel_id"])) is None:
            raise GatewayError(404, "channel_not_found", "渠道不存在")
    caps = body.get("capabilities") or []
    if not isinstance(caps, list):
        raise GatewayError(400, "invalid_route", "capabilities 必须是数组")


@router.post("/routes")
async def create_route(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    body = await request.json()
    _validate_route(db, body)
    route = ModelRoute(
        public_model=str(body["public_model"]).strip(),
        pool_id=str(body["pool_id"]),
        upstream_model=str(body["upstream_model"]).strip(),
        plugin_id=body.get("plugin_id") or None,
        channel_id=body.get("channel_id") or None,
        priority=int(body.get("priority") or 100),
        weight=int(body.get("weight") or 100),
        enabled=bool(body.get("enabled", True)),
        capabilities=list(body.get("capabilities") or []),
        max_concurrency=body.get("max_concurrency"),
        fallback_allowed=bool(body.get("fallback_allowed", True)),
        notes=body.get("notes"),
    )
    db.add(route)
    db.flush()
    audit(
        db,
        admin.username,
        "route.create",
        "route",
        route.id,
        {"public_model": route.public_model, "upstream_model": route.upstream_model, "pool_id": route.pool_id},
    )
    return _route_view(db, route)


@router.patch("/routes/{route_id}")
async def update_route(route_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    route = db.get(ModelRoute, route_id)
    if route is None:
        raise GatewayError(404, "route_not_found", "路由不存在")
    body = await request.json()
    merged = _route_view(db, route)
    merged.update(body)
    _validate_route(db, merged)
    for field in ("public_model", "upstream_model", "plugin_id", "channel_id", "notes"):
        if field in body:
            setattr(route, field, body[field])
    for field in ("pool_id",):
        if field in body:
            setattr(route, field, body[field])
    for field in ("priority", "weight", "max_concurrency"):
        if field in body:
            setattr(route, field, int(body[field]) if body[field] is not None else None)
    for field in ("enabled", "fallback_allowed"):
        if field in body:
            setattr(route, field, bool(body[field]))
    if "capabilities" in body:
        route.capabilities = list(body["capabilities"] or [])
    audit(db, admin.username, "route.update", "route", route.id, {"public_model": route.public_model, "enabled": route.enabled})
    return _route_view(db, route)


@router.delete("/routes/{route_id}")
async def delete_route(route_id: str, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    route = db.get(ModelRoute, route_id)
    if route is None:
        raise GatewayError(404, "route_not_found", "路由不存在")
    db.delete(route)
    audit(db, admin.username, "route.delete", "route", route_id, {"public_model": route.public_model})
    return {"deleted": True}


@router.post("/routes/simulate")
async def simulate_route(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    """Dry-run routing: returns candidate order, eligibility and reasons without calling upstream."""
    body = await request.json()
    public_model = str(body.get("public_model") or "")
    require_cap = body.get("capability") or None
    container = request.app.state.container
    from ..services.routing import build_candidate_plan

    plan = build_candidate_plan(db, public_model, registry=container.registry, require_capability=require_cap)
    return {
        "public_model": public_model,
        "route_count": plan.route_count,
        "candidates": [
            {
                "order": i + 1,
                "account_id": c.account.id,
                "account_name": c.account.name,
                "channel_id": c.channel.id,
                "channel_name": c.channel.name,
                "plugin_id": c.plugin_id,
                "upstream_model": c.upstream_model,
                "route_id": c.route.id,
                "priority": c.priority,
                "account_priority": c.account_priority,
                "weight": c.weight,
                "eligible": c.eligible,
            }
            for i, c in enumerate(plan.candidates)
        ],
        "excluded": [
            {
                "account_id": c.account.id,
                "account_name": c.account.name,
                "channel_name": c.channel.name,
                "plugin_id": c.plugin_id,
                "reason": c.skip_reason,
                "code": c.skip_code,
            }
            for c in plan.denied
        ],
    }


# --------------------------------------------------------------------------- gateway keys
def _key_view(key: GatewayKey) -> dict[str, Any]:
    return {
        "id": key.id,
        "name": key.name,
        "key_prefix": key.key_prefix,
        "status": key.status,
        "expires_at": _iso(key.expires_at),
        "allowed_models": key.allowed_models,
        "max_concurrency": key.max_concurrency,
        "rpm": key.rpm,
        "tpm": key.tpm,
        "daily_token_limit": key.daily_token_limit,
        "monthly_token_limit": key.monthly_token_limit,
        "daily_request_limit": key.daily_request_limit,
        "allowed_ips": key.allowed_ips,
        "last_used_at": _iso(key.last_used_at),
        "created_at": _iso(key.created_at),
    }


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except ValueError as exc:
        raise GatewayError(400, "invalid_datetime", "时间格式应为 ISO 8601") from exc


@router.get("/keys")
async def list_keys(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    keys = list(db.scalars(select(GatewayKey).order_by(desc(GatewayKey.created_at))).all())
    return {"keys": [_key_view(k) for k in keys]}


@router.post("/keys")
async def create_key(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    body = await request.json()
    name = str(body.get("name") or "").strip()
    if not name:
        raise GatewayError(400, "invalid_key", "Key 名称必填")
    raw, prefix, digest = generate_gateway_key()
    key = GatewayKey(
        name=name,
        key_prefix=prefix,
        key_hash=digest,
        status="active",
        expires_at=_parse_dt(body.get("expires_at")),
        allowed_models=body.get("allowed_models") if body.get("allowed_models") is not None else None,
        max_concurrency=int(body.get("max_concurrency") or request.app.state.container.settings.default_key_max_concurrency),
        rpm=body.get("rpm"),
        tpm=body.get("tpm"),
        daily_token_limit=body.get("daily_token_limit"),
        monthly_token_limit=body.get("monthly_token_limit"),
        daily_request_limit=body.get("daily_request_limit"),
        allowed_ips=body.get("allowed_ips"),
    )
    db.add(key)
    db.flush()
    audit(
        db,
        admin.username,
        "key.create",
        "gateway_key",
        key.id,
        {"name": name, "allowed_models": key.allowed_models, "rpm": key.rpm, "tpm": key.tpm},
    )
    view = _key_view(key)
    view["api_key"] = raw  # shown exactly once
    return view


@router.patch("/keys/{key_id}")
async def update_key(key_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    key = db.get(GatewayKey, key_id)
    if key is None:
        raise GatewayError(404, "key_not_found", "网关 Key 不存在")
    body = await request.json()
    if "name" in body:
        key.name = str(body["name"])
    if "status" in body:
        if body["status"] not in ("active", "disabled", "revoked"):
            raise GatewayError(400, "invalid_key", "status 必须为 active、disabled 或 revoked")
        key.status = body["status"]
    if "expires_at" in body:
        key.expires_at = _parse_dt(body["expires_at"])
    for field in ("rpm", "tpm", "daily_token_limit", "monthly_token_limit", "daily_request_limit", "max_concurrency"):
        if field in body:
            setattr(key, field, int(body[field]) if body[field] is not None else None)
    if "allowed_models" in body:
        key.allowed_models = body["allowed_models"]
    if "allowed_ips" in body:
        key.allowed_ips = body["allowed_ips"]
    audit(db, admin.username, "key.update", "gateway_key", key.id, {k: v for k, v in body.items()})
    return _key_view(key)


@router.post("/keys/{key_id}/rotate")
async def rotate_key(key_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    key = db.get(GatewayKey, key_id)
    if key is None:
        raise GatewayError(404, "key_not_found", "网关 Key 不存在")
    raw, prefix, digest = generate_gateway_key()
    key.key_prefix = prefix
    key.key_hash = digest
    key.status = "active"
    audit(db, admin.username, "key.rotate", "gateway_key", key.id, {"name": key.name})
    view = _key_view(key)
    view["api_key"] = raw
    return view


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: str, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    key = db.get(GatewayKey, key_id)
    if key is None:
        raise GatewayError(404, "key_not_found", "网关 Key 不存在")
    key.status = "revoked"
    audit(db, admin.username, "key.revoke", "gateway_key", key.id, {"name": key.name})
    return {"id": key.id, "status": key.status}


# --------------------------------------------------------------------------- web sessions
@router.get("/sessions")
async def list_sessions(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    sessions = list(db.scalars(select(SiteSession).order_by(desc(SiteSession.created_at))).all())
    out = []
    for site in sessions:
        account = db.get(Account, site.account_id)
        out.append(
            {
                "id": site.id,
                "account_id": site.account_id,
                "account_name": account.name if account else None,
                "channel_id": site.channel_id,
                "status": site.status,
                "model": site.model,
                "message_count": site.message_count,
                "gateway_key_id": site.gateway_key_id,
                "created_at": _iso(site.created_at),
                "last_used_at": _iso(site.last_used_at),
                "revoked_at": _iso(site.revoked_at),
                "expires_at": _iso(site.expires_at),
            }
        )
    return {"sessions": out}


@router.post("/sessions")
async def create_session_record(request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    container = request.app.state.container
    body = await request.json()
    public_model = str(body.get("model") or "").strip()
    key_id = body.get("gateway_key_id")
    if not public_model:
        raise GatewayError(400, "invalid_session", "model 必填")
    if not key_id:
        raise GatewayError(400, "invalid_session", "必须绑定网关 Key")
    key = db.get(GatewayKey, str(key_id))
    if key is None:
        raise GatewayError(404, "key_not_found", "指定的网关 Key 不存在")
    if (
        key.status != "active"
        or (key.expires_at and key.expires_at <= utcnow())
        or (key.allowed_models is not None and public_model not in key.allowed_models)
    ):
        raise GatewayError(409, "session_key_unavailable", "该 Key 无权访问此模型或已失效")
    from ..services.routing import build_candidate_plan

    plan = build_candidate_plan(
        db, public_model, registry=container.registry, gateway_key_id=key.id if key else None, require_capability=None
    )
    candidate = None
    for cand in plan.candidates:
        if not cand.eligible:
            continue
        plugin = container.registry.maybe_get(cand.plugin_id)
        if plugin is not None and plugin.supports_remote_sessions:
            candidate = cand
            break
    if candidate is None:
        raise GatewayError(409, "no_session_capable_account", "该模型当前没有支持远端会话的可用账号")
    # Create the remote session on the pinned upstream account now.
    plugin = container.registry.get(candidate.plugin_id)
    from ..services.accounts import new_context

    account_ref = account_ref_with_credentials(container.vault, candidate.account, candidate.channel)
    temp_session_id = "ss_" + secrets.token_hex(12)
    ctx = new_context(
        request_id="session-create-" + secrets.token_hex(6),
        public_model=public_model,
        upstream_model=candidate.upstream_model,
        account=account_ref,
        stream=False,
        timeout_seconds=container.settings.gateway_timeout_seconds,
        session_id=temp_session_id,
    )
    try:
        remote_ref = await plugin.create_remote_session(account_ref, ctx)
    except Exception as exc:  # noqa: BLE001
        raise GatewayError(502, "session_creation_failed", f"无法在上游创建会话：{getattr(exc, 'message', exc)}"[:300]) from exc
    site = SiteSession(
        id=temp_session_id,
        gateway_key_id=key.id if key else None,
        account_id=candidate.account.id,
        channel_id=candidate.channel.id,
        remote_session_ref=remote_ref,
        status="active",
        model=public_model,
        expires_at=utcnow() + timedelta(seconds=container.settings.session_ttl_seconds),
    )
    db.add(site)
    db.flush()
    audit(
        db,
        admin.username,
        "session.create",
        "site_session",
        site.id,
        {"account_id": candidate.account.id, "model": public_model, "gateway_key_id": key.id if key else None},
    )
    return {
        "id": site.id,
        "account_id": site.account_id,
        "account_name": candidate.account.name,
        "model": public_model,
        "status": site.status,
        "gateway_key_id": site.gateway_key_id,
        "expires_at": _iso(site.expires_at),
    }


@router.delete("/sessions/{session_id}")
async def revoke_session(session_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    container = request.app.state.container
    site = db.get(SiteSession, session_id)
    if site is None:
        raise GatewayError(404, "session_not_found", "会话不存在")
    account = db.get(Account, site.account_id)
    channel = db.get(Channel, site.channel_id)
    account_ref = None
    remote_ref = site.remote_session_ref
    plugin = container.registry.maybe_get(channel.plugin_id) if channel is not None else None
    if account is not None and channel is not None and plugin is not None and plugin.supports_remote_sessions and remote_ref:
        try:
            account_ref = account_ref_with_credentials(container.vault, account, channel)
        except GatewayError:
            account_ref = None
    # Local revocation is authoritative and short-lived. Never hold the SQLite
    # writer lock while waiting for a remote service; deletion is best effort.
    site.status = "revoked"
    site.revoked_at = utcnow()
    audit(db, admin.username, "session.revoke", "site_session", site.id, {"account_id": site.account_id})
    db.commit()
    session_id = site.id
    if account_ref is not None and remote_ref:
        try:
            await plugin.delete_remote_session(account_ref, remote_ref)
        except Exception:  # noqa: BLE001
            pass
    return {"id": session_id, "status": "revoked"}


# --------------------------------------------------------------------------- usage & ledger
def _range_bounds(start: str | None, end: str | None) -> tuple[datetime, datetime]:
    now = utcnow()
    end_dt = _parse_dt(end) if end else now
    start_dt = _parse_dt(start) if start else end_dt - timedelta(days=7)
    return start_dt, end_dt


@router.get("/usage/gateway")
async def gateway_usage(
    start: str | None = None,
    end: str | None = None,
    group_by: str = "model",
    db: Session = Depends(get_db, scope="function"),
    auth=Depends(current_session),
):
    start_dt, end_dt = _range_bounds(start, end)
    records = list(db.scalars(select(RequestRecord).where(RequestRecord.started_at >= start_dt, RequestRecord.started_at <= end_dt)).all())
    total = len(records)
    success = sum(1 for r in records if r.status == "success")
    errors = sum(1 for r in records if r.status in ("failed", "rejected", "unknown", "cancelled"))
    switched = sum(1 for r in records if r.switched)
    tokens_in = sum(r.input_tokens or 0 for r in records)
    tokens_out = sum(r.output_tokens or 0 for r in records)
    unknown_usage = sum(1 for r in records if r.usage_source == "unknown")
    estimated_usage = sum(1 for r in records if r.usage_source == "estimated")
    buckets: dict[str, dict[str, Any]] = {}
    for r in records:
        if group_by == "key":
            label = r.gateway_key_id or "unknown"
        elif group_by == "channel":
            label = r.final_channel_id or "unrouted"
        elif group_by == "plugin":
            label = r.plugin_id or "unrouted"
        else:
            label = r.public_model or "unknown"
        bucket = buckets.setdefault(
            label,
            {
                "label": label,
                "requests": 0,
                "success": 0,
                "errors": 0,
                "switched": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "unknown_usage": 0,
            },
        )
        bucket["requests"] += 1
        if r.status == "success":
            bucket["success"] += 1
        elif r.status in ("failed", "rejected", "unknown", "cancelled"):
            bucket["errors"] += 1
        if r.switched:
            bucket["switched"] += 1
        bucket["input_tokens"] += r.input_tokens or 0
        bucket["output_tokens"] += r.output_tokens or 0
        bucket["total_tokens"] += r.total_tokens or 0
        if r.usage_source == "unknown":
            bucket["unknown_usage"] += 1
    return {
        "scope": "gateway_usage",
        "note": "网关用量仅统计经过 NeoRouter 的请求，不代表上游账号在其它应用中的消费。",
        "range": {"start": _iso(start_dt), "end": _iso(end_dt)},
        "totals": {
            "requests": total,
            "success": success,
            "errors": errors,
            "success_rate": (success / total) if total else None,
            "switched": switched,
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "unknown_usage_requests": unknown_usage,
            "estimated_usage_requests": estimated_usage,
        },
        "buckets": sorted(buckets.values(), key=lambda b: -b["requests"]),
    }


@router.get("/usage/upstream")
async def upstream_usage(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    accounts = list(db.scalars(select(Account).order_by(Account.name)).all())
    out = []
    for account in accounts:
        channel = db.get(Channel, account.channel_id)
        latest = db.scalar(
            select(UpstreamUsageSnapshot)
            .where(UpstreamUsageSnapshot.account_id == account.id, UpstreamUsageSnapshot.metric == "quota")
            .order_by(desc(UpstreamUsageSnapshot.collected_at))
            .limit(1)
        )
        snapshots = list(
            db.scalars(
                select(UpstreamUsageSnapshot)
                .where(UpstreamUsageSnapshot.account_id == account.id)
                .order_by(desc(UpstreamUsageSnapshot.collected_at))
                .limit(20)
            ).all()
        )
        out.append(
            {
                "account_id": account.id,
                "account_name": account.name,
                "channel_name": channel.name if channel else None,
                "balance": account.balance,
                "balance_currency": account.balance_currency,
                "balance_updated_at": _iso(account.balance_updated_at),
                "latest_quota": {
                    "remaining": latest.remaining,
                    "total": latest.quota_total,
                    "unit": latest.unit,
                    "reset_at": _iso(latest.reset_at),
                    "collected_at": _iso(latest.collected_at),
                }
                if latest
                else None,
                "stale": True if latest is None or (utcnow() - latest.collected_at).total_seconds() > 3600 else False,
                "snapshots": [
                    {
                        "window_start": _iso(s.window_start),
                        "window_end": _iso(s.window_end),
                        "metric": s.metric,
                        "value": s.value,
                        "unit": s.unit,
                        "remaining": s.remaining,
                        "quota_total": s.quota_total,
                        "collected_at": _iso(s.collected_at),
                    }
                    for s in snapshots
                ],
            }
        )
    return {
        "scope": "upstream_quota",
        "note": "上游用量与额度来自账号查询接口，可能包含该账号在其它应用中的消费；与网关用量口径独立。",
        "accounts": out,
    }


@router.get("/usage/keys")
async def key_limits(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)
    keys = list(db.scalars(select(GatewayKey).order_by(GatewayKey.name)).all())
    out = []
    for key in keys:
        key_id = key.id

        def used(start: datetime, key_id: str = key_id) -> int:
            reserved = (
                db.scalar(
                    select(func.coalesce(func.sum(LedgerEntry.tokens), 0)).where(
                        LedgerEntry.gateway_key_id == key_id, LedgerEntry.entry_type == "reserve", LedgerEntry.created_at >= start
                    )
                )
                or 0
            )
            released = (
                db.scalar(
                    select(func.coalesce(func.sum(LedgerEntry.tokens), 0)).where(
                        LedgerEntry.gateway_key_id == key_id, LedgerEntry.entry_type == "release", LedgerEntry.created_at >= start
                    )
                )
                or 0
            )
            return int(reserved) - int(released)

        day_used = used(day_start)
        month_used = used(month_start)
        out.append(
            {
                "key_id": key.id,
                "key_name": key.name,
                "key_prefix": key.key_prefix,
                "status": key.status,
                "daily_token_limit": key.daily_token_limit,
                "monthly_token_limit": key.monthly_token_limit,
                "daily_tokens_reserved_or_used": day_used,
                "monthly_tokens_reserved_or_used": month_used,
                "daily_utilization": (day_used / key.daily_token_limit) if key.daily_token_limit else None,
                "monthly_utilization": (month_used / key.monthly_token_limit) if key.monthly_token_limit else None,
                "soft_threshold_alert": bool(
                    (key.daily_token_limit and day_used / key.daily_token_limit >= 0.8)
                    or (key.monthly_token_limit and month_used / key.monthly_token_limit >= 0.8)
                ),
            }
        )
    return {
        "scope": "downstream_limits",
        "note": "下游限额由管理员为网关 Key 设置，计量单位为 token（预留估算 + 结算差额释放）。",
        "keys": out,
    }


@router.get("/usage/ledger")
async def ledger(
    request_id: str | None = None,
    gateway_key_id: str | None = None,
    limit: int = Query(default=100, le=500),
    db: Session = Depends(get_db, scope="function"),
    auth=Depends(current_session),
):
    query = select(LedgerEntry).order_by(desc(LedgerEntry.created_at)).limit(limit)
    if request_id:
        query = query.where(LedgerEntry.request_id == request_id)
    if gateway_key_id:
        query = query.where(LedgerEntry.gateway_key_id == gateway_key_id)
    entries = list(db.scalars(query).all())
    return {
        "entries": [
            {
                "id": e.id,
                "request_id": e.request_id,
                "gateway_key_id": e.gateway_key_id,
                "entry_type": e.entry_type,
                "tokens": e.tokens,
                "amount": e.amount,
                "currency": e.currency,
                "quantity_unit": e.quantity_unit,
                "usage_source": e.usage_source,
                "idempotency_key": e.idempotency_key,
                "reason": e.reason,
                "meta": e.meta,
                "created_at": _iso(e.created_at),
            }
            for e in entries
        ]
    }


@router.get("/usage/requests")
async def request_list(
    status: str | None = None,
    limit: int = Query(default=50, le=200),
    db: Session = Depends(get_db, scope="function"),
    auth=Depends(current_session),
):
    query = select(RequestRecord).order_by(desc(RequestRecord.started_at)).limit(limit)
    if status:
        query = query.where(RequestRecord.status == status)
    records = list(db.scalars(query).all())
    return {"requests": [_request_view(db, r) for r in records]}


def _request_view(db: Session, r: RequestRecord) -> dict[str, Any]:
    attempts = list(db.scalars(select(RouteAttempt).where(RouteAttempt.request_id == r.id).order_by(RouteAttempt.attempt_no)).all())
    return {
        "request_id": r.id,
        "gateway_key_id": r.gateway_key_id,
        "public_model": r.public_model,
        "stream": r.stream,
        "status": r.status,
        "http_status": r.http_status,
        "error_code": r.error_code,
        "error_message": r.error_message,
        "final_account_id": r.final_account_id,
        "final_channel_id": r.final_channel_id,
        "final_route_id": r.final_route_id,
        "plugin_id": r.plugin_id,
        "attempt_count": r.attempt_count,
        "switched": r.switched,
        "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
        "total_tokens": r.total_tokens,
        "usage_source": r.usage_source,
        "reserved_tokens": r.reserved_tokens,
        "settled_tokens": r.settled_tokens,
        "started_at": _iso(r.started_at),
        "first_token_at": _iso(r.first_token_at),
        "finished_at": _iso(r.finished_at),
        "duration_ms": r.duration_ms,
        "client_ip": r.client_ip,
        "session_id": r.session_id,
        "attempts": [
            {
                "attempt_no": a.attempt_no,
                "account_id": a.account_id,
                "channel_id": a.channel_id,
                "plugin_id": a.plugin_id,
                "route_id": a.route_id,
                "upstream_model": a.upstream_model,
                "outcome": a.outcome,
                "reason": a.reason,
                "error_code": a.error_code,
                "http_status": a.http_status,
                "latency_ms": a.latency_ms,
                "retryable": a.retryable,
                "created_at": _iso(a.created_at),
            }
            for a in attempts
        ],
    }


@router.get("/requests/{request_id}")
async def request_detail(request_id: str, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    record = db.get(RequestRecord, request_id)
    if record is None:
        raise GatewayError(404, "request_not_found", "请求记录不存在")
    return _request_view(db, record)


# --------------------------------------------------------------------------- tasks & audit & overview
def _task_view(db: Session, task: Task) -> dict[str, Any]:
    account = db.get(Account, task.account_id) if task.account_id else None
    attempts = list(db.scalars(select(TaskAttempt).where(TaskAttempt.task_id == task.id).order_by(TaskAttempt.attempt_no)).all())
    return {
        "id": task.id,
        "task_type": task.task_type,
        "operation_id": task.operation_id,
        "account_id": task.account_id,
        "account_name": account.name if account else None,
        "channel_id": task.channel_id,
        "plugin_id": task.plugin_id,
        "plugin_version": task.plugin_version,
        "contract_version": task.contract_version,
        "operation_version": task.operation_version,
        "params": redact_mapping(task.params or {}),
        "idempotency_key": task.idempotency_key,
        "status": task.status,
        "trigger": task.trigger,
        "actor": task.actor,
        "attempts": task.attempts,
        "max_attempts": task.max_attempts,
        "scheduled_at": _iso(task.scheduled_at),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
        "next_attempt_at": _iso(task.next_attempt_at),
        "last_error": task.last_error,
        "result": task.result,
        "created_at": _iso(task.created_at),
        "task_attempts": [
            {
                "attempt_no": a.attempt_no,
                "status": a.status,
                "error": a.error,
                "started_at": _iso(a.started_at),
                "finished_at": _iso(a.finished_at),
                "duration_ms": a.duration_ms,
            }
            for a in attempts
        ],
    }


@router.get("/tasks")
async def list_tasks(
    status: str | None = None,
    limit: int = Query(default=100, le=300),
    db: Session = Depends(get_db, scope="function"),
    auth=Depends(current_session),
):
    query = select(Task).order_by(desc(Task.created_at)).limit(limit)
    if status:
        query = query.where(Task.status == status)
    tasks = list(db.scalars(query).all())
    return {"tasks": [_task_view(db, t) for t in tasks]}


@router.post("/tasks/{task_id}/retry")
async def retry_task(task_id: str, request: Request, db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    admin, _ = auth
    task = db.get(Task, task_id)
    if task is None:
        raise GatewayError(404, "task_not_found", "任务不存在")
    if task.status not in ("failed", "retry_wait", "needs_confirmation"):
        raise GatewayError(409, "task_not_retryable", f"任务状态 {task.status} 不允许重试")
    if not task_replay_allowed(request.app.state.container.registry, task):
        raise GatewayError(409, "task_not_retryable", "无法确认重试安全性，请人工核对上游结果")
    task.status = "pending"
    task.scheduled_at = utcnow()
    task.next_attempt_at = None
    task.lease_owner = None
    task.lease_expires_at = None
    task.attempts = 0
    task.finished_at = None
    audit(db, admin.username, "task.retry", "task", task.id, {"operation_id": task.operation_id})
    return {"id": task.id, "status": task.status}


@router.get("/audit")
async def list_audit(
    action: str | None = None,
    limit: int = Query(default=100, le=500),
    db: Session = Depends(get_db, scope="function"),
    auth=Depends(current_session),
):
    query = select(AuditLog).order_by(desc(AuditLog.created_at)).limit(limit)
    if action:
        query = query.where(AuditLog.action.like(f"{action}%"))
    logs = list(db.scalars(query).all())
    return {
        "entries": [
            {
                "id": l.id,
                "actor": l.actor,
                "action": l.action,
                "target_type": l.target_type,
                "target_id": l.target_id,
                "outcome": l.outcome,
                "detail": redact_mapping(l.detail or {}),
                "created_at": _iso(l.created_at),
            }
            for l in logs
        ]
    }


@router.get("/overview")
async def overview(db: Session = Depends(get_db, scope="function"), auth=Depends(current_session)):
    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    records = list(db.scalars(select(RequestRecord).where(RequestRecord.started_at >= day_start)).all())
    total = len(records)
    success = sum(1 for r in records if r.status == "success")
    switched = sum(1 for r in records if r.switched)
    auth_issues = list(db.scalars(select(Account).where(Account.auth_status.in_(("needs_reauth", "revoked")))).all())
    all_accounts = list(db.scalars(select(Account)).all())
    task_backlog = db.scalar(select(func.count()).select_from(Task).where(Task.status.in_(("pending", "retry_wait", "running")))) or 0
    failed_tasks = (
        db.scalar(select(func.count()).select_from(Task).where(Task.status.in_(("failed", "needs_user_action", "needs_confirmation")))) or 0
    )
    active_keys = db.scalar(select(func.count()).select_from(GatewayKey).where(GatewayKey.status == "active")) or 0
    plugins = list(db.scalars(select(PluginRecord)).all())
    workers = list(db.scalars(select(WorkerHeartbeat)).all())
    # Recent requests for a small sparkline (last 12 x 10-minute buckets).
    buckets = []
    for i in range(11, -1, -1):
        b_end = now - timedelta(minutes=10 * i)
        b_start = b_end - timedelta(minutes=10)
        in_bucket = [r for r in records if b_start <= r.started_at < b_end]
        buckets.append(
            {
                "start": _iso(b_start),
                "requests": len(in_bucket),
                "errors": sum(1 for r in in_bucket if r.status in ("failed", "rejected", "unknown", "cancelled")),
            }
        )
    # Downstream quota alerts
    alerts = []
    for key in db.scalars(select(GatewayKey).where(GatewayKey.status == "active")).all():
        if key.daily_token_limit:
            reserved = (
                db.scalar(
                    select(func.coalesce(func.sum(LedgerEntry.tokens), 0)).where(
                        LedgerEntry.gateway_key_id == key.id, LedgerEntry.entry_type == "reserve", LedgerEntry.created_at >= day_start
                    )
                )
                or 0
            )
            released = (
                db.scalar(
                    select(func.coalesce(func.sum(LedgerEntry.tokens), 0)).where(
                        LedgerEntry.gateway_key_id == key.id, LedgerEntry.entry_type == "release", LedgerEntry.created_at >= day_start
                    )
                )
                or 0
            )
            ratio = (int(reserved) - int(released)) / key.daily_token_limit
            if ratio >= 0.8:
                alerts.append(
                    {
                        "type": "quota",
                        "severity": "warning",
                        "message": f"网关 Key「{key.name}」今日 Token 用量已达 {int(ratio * 100)}%",
                        "target_id": key.id,
                    }
                )
    return {
        "requests_today": total,
        "success_today": success,
        "error_rate_today": ((total - success) / total) if total else 0.0,
        "switched_today": switched,
        "active_keys": active_keys,
        "accounts_total": len(all_accounts),
        "accounts_healthy": sum(1 for a in all_accounts if a.enabled and a.auth_status == "active" and not a.reauth_required),
        "auth_issues": [{"id": a.id, "name": a.name, "auth_status": a.auth_status, "last_error": a.last_error} for a in auth_issues],
        "task_backlog": task_backlog,
        "task_attention": failed_tasks,
        "quota_alerts": alerts,
        "plugins": [{"plugin_id": p.plugin_id, "status": p.status, "enabled": p.enabled, "version": p.version} for p in plugins],
        "workers": [{"worker_id": w.worker_id, "status": w.status, "last_seen_at": _iso(w.last_seen_at)} for w in workers],
        "worker_online": any((now - w.last_seen_at).total_seconds() < 30 for w in workers),
        "sparkline": buckets,
        "recent_requests": [_request_view(db, r) for r in sorted(records, key=lambda r: r.started_at, reverse=True)[:8]],
    }
