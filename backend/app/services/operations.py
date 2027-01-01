"""Site operations: schema validation, permission/confirmation checks, task creation and execution."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..db import lock_admission, utcnow
from ..models import Account, Channel, PluginRecord, Schedule, Task, TaskAttempt, UpstreamUsageSnapshot
from ..plugins.base import GatewayError, OperationDescriptor, UpstreamCallError, contract_major
from ..security import redact_mapping
from .accounts import account_ref_with_credentials

SENSITIVE_KEYS = {"token", "access_token", "refresh_token", "api_key", "secret", "password", "cookie", "authorization", "session_cookie"}


def sanitize_result(result: Any) -> Any:
    if isinstance(result, dict):
        out = {}
        for key, value in result.items():
            if key.lower() in SENSITIVE_KEYS:
                out[key] = "***"
            elif key == "raw" and isinstance(value, dict):
                out[key] = redact_mapping(value, SENSITIVE_KEYS)
            else:
                out[key] = sanitize_result(value)
        return out
    if isinstance(result, list):
        return [sanitize_result(item) for item in result]
    return result


def business_date(account: Account, now: datetime | None = None) -> str:
    try:
        tz = ZoneInfo(account.timezone or "UTC")
    except Exception:  # noqa: BLE001
        tz = timezone.utc
    moment = now or utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(tz)
    return moment.strftime("%Y-%m-%d")


def find_operation(registry, plugin_id: str, operation_id: str) -> OperationDescriptor:
    plugin = registry.maybe_get(plugin_id)
    if plugin is None:
        raise GatewayError(404, "plugin_not_found", f"插件 {plugin_id} 未注册")
    for op in plugin.operations():
        if op.operation_id == operation_id:
            return op
    raise GatewayError(404, "operation_not_found", f"插件 {plugin_id} 不提供操作 {operation_id}")


def _validate_params(schema: dict[str, Any], params: dict[str, Any]) -> None:
    """Minimal JSON-schema validation for operation inputs (type/required/enum/additionalProperties)."""
    if not isinstance(params, dict):
        raise GatewayError(400, "invalid_operation_params", "操作参数必须是对象")
    for required in schema.get("required") or []:
        if required not in params:
            raise GatewayError(400, "invalid_operation_params", f"缺少必填参数：{required}")
    if schema.get("additionalProperties") is False:
        allowed = set((schema.get("properties") or {}).keys())
        extra = set(params.keys()) - allowed
        if extra:
            raise GatewayError(400, "invalid_operation_params", f"不支持的参数：{', '.join(sorted(extra))}")
    for key, value in params.items():
        spec = (schema.get("properties") or {}).get(key)
        if not isinstance(spec, dict):
            continue
        expected = spec.get("type")
        type_ok = {
            "string": isinstance(value, str),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
        }.get(expected, True)
        if not type_ok:
            raise GatewayError(400, "invalid_operation_params", f"参数 {key} 类型应为 {expected}")
        if "enum" in spec and value not in spec["enum"]:
            raise GatewayError(400, "invalid_operation_params", f"参数 {key} 必须是 {spec['enum']} 之一")


def create_task(
    db: Session,
    *,
    task_type: str,
    operation_id: str | None,
    account: Account | None,
    registry,
    params: dict[str, Any] | None = None,
    trigger: str = "manual",
    actor: str | None = None,
    idempotency_key: str | None = None,
    scheduled_at: datetime | None = None,
    max_attempts: int = 3,
    channel_id: str | None = None,
) -> tuple[Task, bool]:
    """Create a task or return the existing task with the same idempotency key. Returns (task, created)."""
    params = dict(params or {})
    plugin_id = None
    plugin_version = None
    contract_version = None
    operation_version = None
    if account is not None:
        channel = db.get(Channel, account.channel_id)
        if channel is None:
            raise GatewayError(404, "channel_not_found", "账号所属渠道不存在")
        plugin_id = channel.plugin_id
        plugin = registry.maybe_get(plugin_id)
        if plugin is None:
            raise GatewayError(404, "plugin_not_found", f"插件 {plugin_id} 未注册")
        record = db.get(PluginRecord, plugin_id)
        if record is None or not record.enabled or record.status != "ready":
            raise GatewayError(409, "plugin_unavailable", f"插件 {plugin_id} 不可用或契约不兼容")
        plugin_version = plugin.version
        contract_version = plugin.contract_version
        if operation_id:
            op = find_operation(registry, plugin_id, operation_id)
            if op.scope != "account":
                raise GatewayError(400, "invalid_operation_scope", "此操作不适用于账号")
            _validate_params(op.input_schema, params)
            operation_version = op.params_version
            if op.requires_confirmation and not params.get("confirm"):
                raise GatewayError(400, "confirmation_required", f"操作 {op.display_name} 需要显式确认（confirm=true）")
            if trigger == "schedule" and (not op.schedule_allowed or op.kind == "high_impact" or op.requires_confirmation):
                raise GatewayError(400, "operation_not_schedulable", f"操作 {op.display_name} 不允许定时执行")
        if operation_id == "check_in":
            # One check-in per account per business date (upstream timezone).
            bdate = business_date(account, scheduled_at)
            params["business_date"] = bdate
            # The business date is the idempotency boundary.  Do not allow a
            # scheduler occurrence key (which contains a minute) to create a
            # second check-in task later on the same local day.
            checkin_key = f"checkin:{account.id}:{bdate}"
            params["idempotency_key"] = checkin_key
            idempotency_key = checkin_key
        elif idempotency_key is None:
            idempotency_key = f"{task_type}:{account.id}:{operation_id or 'default'}:{utcnow().isoformat()}"
    else:
        idempotency_key = idempotency_key or f"{task_type}:{channel_id or 'global'}:{utcnow().isoformat()}"
    existing = db.scalar(select(Task).where(Task.idempotency_key == idempotency_key))
    if existing is not None:
        return existing, False
    task = Task(
        task_type=task_type,
        operation_id=operation_id,
        account_id=account.id if account else None,
        channel_id=account.channel_id if account else channel_id,
        plugin_id=plugin_id,
        plugin_version=plugin_version,
        contract_version=contract_version,
        operation_version=operation_version,
        params=params,
        idempotency_key=idempotency_key,
        trigger=trigger,
        actor=actor,
        max_attempts=max_attempts,
        scheduled_at=scheduled_at or utcnow(),
    )
    db.add(task)
    db.flush()
    return task, True


def claim_next_task(db: Session, worker_id: str, lease_seconds: int) -> Task | None:
    """Atomically lease the next due task. Short transaction; never calls upstream inside."""
    if not worker_claim_enabled():
        return None
    now = utcnow()
    eligible = (Task.status.in_(("pending", "retry_wait")), Task.scheduled_at <= now, Task.attempts < Task.max_attempts)
    candidate = (
        select(Task.id)
        .where(*eligible)
        .order_by(Task.scheduled_at.asc(), Task.created_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    task = db.scalar(
        update(Task)
        .where(Task.id == candidate, *eligible)
        .values(
            status="running",
            lease_owner=worker_id,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            started_at=now,
            last_heartbeat_at=now,
            attempts=Task.attempts + 1,
            updated_at=now,
            next_attempt_at=None,
        )
        .returning(Task)
        .execution_options(populate_existing=True)
    )
    return task


def worker_claim_enabled() -> bool:
    """Honor deployment smoke-test gating for every task-claim call path."""
    env_value = os.environ.get("NEOROUTER_WORKER_CLAIM_ENABLED")
    if env_value is not None and env_value.strip().lower() in {"0", "false", "no", "off", "disabled"}:
        return False
    marker = Path.cwd() / "deploy" / "worker-claim-enabled"
    if marker.exists():
        try:
            value = marker.read_text(encoding="utf-8").strip().lower()
        except OSError:
            return False
        if value in {"0", "false", "no", "off", "disabled"}:
            return False
    return True


def _task_operation(registry, task: Task) -> OperationDescriptor:
    plugin = registry.maybe_get(task.plugin_id or "")
    if (
        plugin is None
        or contract_major(plugin.contract_version) != contract_major(task.contract_version)
        or contract_major(plugin.version) != contract_major(task.plugin_version)
    ):
        raise GatewayError(409, "task_contract_changed", "任务与当前插件契约或主版本不兼容")
    operation = find_operation(registry, plugin.plugin_id, task.operation_id or "")
    if operation.params_version != task.operation_version:
        raise GatewayError(409, "task_contract_changed", "任务操作参数版本已变化")
    return operation


def _can_replay(operation: OperationDescriptor, params: dict[str, Any]) -> bool:
    if operation.kind == "high_impact" or operation.requires_confirmation:
        return False
    key = params.get("idempotency_key")
    return (
        operation.kind == "query"
        or operation.idempotency == "idempotent"
        or (operation.idempotency == "upstream_key" and isinstance(key, str) and bool(key.strip()))
    )


def task_replay_allowed(registry, task: Task) -> bool:
    try:
        return _can_replay(_task_operation(registry, task), task.params or {})
    except GatewayError:
        return False


def _record_attempt(db: Session, task: Task, finished_at: datetime, *, result=None) -> None:
    started_at = task.started_at or finished_at
    db.add(TaskAttempt(
        task_id=task.id,
        attempt_no=task.attempts,
        worker_id=task.lease_owner,
        status=task.status,
        result=result,
        error=task.last_error,
        started_at=started_at,
        finished_at=finished_at,
        duration_ms=int((finished_at - started_at).total_seconds() * 1000),
    ))
    task.lease_owner = None
    task.lease_expires_at = None
    task.updated_at = finished_at
    if task.status != "retry_wait":
        task.finished_at = finished_at
        task.next_attempt_at = None


def reclaim_expired_leases(db: Session, registry) -> int:
    """Recover lost attempts without blindly re-executing ambiguous operations."""
    lock_admission(db)
    now = utcnow()
    expired = list(db.scalars(select(Task).where(Task.status == "running", Task.lease_expires_at <= now).with_for_update()).all())
    for task in expired:
        if not task_replay_allowed(registry, task):
            task.status = "needs_confirmation"
            task.last_error = "worker lease expired mid-execution; result must be verified before retry"
        elif task.attempts >= task.max_attempts:
            task.status = "failed"
            task.last_error = "worker lease expired; retry limit reached"
        else:
            task.status = "retry_wait"
            task.scheduled_at = now
            task.next_attempt_at = now
            task.last_error = "worker lease expired; idempotent operation will be retried"
        _record_attempt(db, task, now)
    db.flush()
    return len(expired)


def _backoff_seconds(attempts: int) -> int:
    import random

    base = min(300, 5 * (2 ** max(0, attempts - 1)))
    return int(base + random.uniform(0, min(5, base * 0.2)))


async def run_task(container, worker_id: str, task_id: str) -> dict[str, Any]:
    """Execute a claimed task. Uses its own short DB transactions around the upstream call."""
    factory = container.session_factory
    registry = container.registry
    with factory() as db:
        task = db.get(Task, task_id)
        if task is None or task.status != "running" or task.lease_owner != worker_id or (
            task.lease_expires_at is None or task.lease_expires_at <= utcnow()
        ):
            return {"status": "skipped", "reason": "task not leased by this worker"}
        account = db.get(Account, task.account_id) if task.account_id else None
        channel = db.get(Channel, task.channel_id) if task.channel_id else None
        operation_id = task.operation_id or ""
        plugin_id = task.plugin_id
        params = dict(task.params or {})
        record = db.get(PluginRecord, plugin_id) if plugin_id else None
        try:
            operation = _task_operation(registry, task)
            if not record or not record.enabled or record.status != "ready":
                raise GatewayError(409, "plugin_unavailable", "plugin disabled or unavailable")
            if not channel or not channel.enabled or channel.plugin_id != plugin_id:
                raise GatewayError(409, "channel_unavailable", "channel disabled, missing or changed")
            if operation.scope != "account" or not account or not account.enabled or account.channel_id != channel.id:
                raise GatewayError(409, "account_unavailable", "account disabled, missing or changed")
            if account.reauth_required or account.auth_status != "active" or (
                account.credential_expires_at is not None and account.credential_expires_at <= utcnow()
            ):
                raise GatewayError(409, "account_unavailable", "account authorization is inactive or expired")
            account_ref = account_ref_with_credentials(container.vault, account, channel)
        except GatewayError as exc:
            task.status = "needs_user_action"
            task.last_error = exc.message[:1000]
            _record_attempt(db, task, utcnow())
            db.commit()
            return {"status": task.status, "error": task.last_error}
        channel_config = dict(channel.config or {})
        attempt_no = task.attempts
    plugin = registry.get(plugin_id or "")
    try:
        async with asyncio.timeout(operation.timeout_seconds):
            result = await plugin.execute_operation(operation_id, account_ref, channel_config, params, credentials=account_ref.credentials)
        result = sanitize_result(result)
        with factory() as db:
            task = _owned_attempt(db, task_id, worker_id, attempt_no)
            if task is None:
                return {"status": "lost"}
            task.result = result
            task.last_error = None
            if operation_id == "check_in":
                outcome = result.get("outcome")
                if outcome in ("success", "already_checked_in"):
                    task.status = "succeeded"
                elif outcome == "needs_reauth":
                    task.status = "needs_user_action"
                    task.last_error = "check-in requires re-authorization"
                elif outcome == "temporary_failure":
                    raise UpstreamCallError("check-in reported a temporary failure", retryable=True)
                else:
                    task.status = "needs_confirmation"
                    task.last_error = "check-in outcome could not be confirmed"
            else:
                task.status = "succeeded"
            _record_attempt(db, task, utcnow(), result=result)
            persisted_account = db.get(Account, task.account_id) if task.account_id else None
            if persisted_account is not None:
                _apply_operation_result(db, task, persisted_account, operation_id, result)
                if operation_id == "check_in" and task.status == "needs_user_action":
                    persisted_account.auth_status = "needs_reauth"
                    persisted_account.reauth_required = True
            db.commit()
            return {"status": task.status, "result": result}
    except TimeoutError:
        error = UpstreamCallError("site operation timed out", code="operation_timeout", retryable=True)
        return _fail_task(container, worker_id, task_id, attempt_no, operation, error)
    except Exception as exc:  # noqa: BLE001
        return _fail_task(container, worker_id, task_id, attempt_no, operation, exc)


def _owned_attempt(db: Session, task_id: str, worker_id: str, attempt_no: int) -> Task | None:
    lock_admission(db)
    return db.scalar(select(Task).where(
        Task.id == task_id,
        Task.status == "running",
        Task.lease_owner == worker_id,
        Task.attempts == attempt_no,
        Task.lease_expires_at > utcnow(),
    ).with_for_update())


def _fail_task(container, worker_id: str, task_id: str, attempt_no: int, operation: OperationDescriptor, exc: Exception) -> dict[str, Any]:
    retryable = isinstance(exc, UpstreamCallError) and exc.retryable
    challenge = isinstance(exc, UpstreamCallError) and exc.challenge
    retry_after = getattr(exc, "retry_after", None) if isinstance(exc, UpstreamCallError) else None
    possibly_sent = not isinstance(exc, UpstreamCallError) or exc.sent
    with container.session_factory() as db:
        task = _owned_attempt(db, task_id, worker_id, attempt_no)
        if task is None:
            return {"status": "lost"}
        # Exception messages from plugins or transport may contain upstream response text.
        message = exc.code if isinstance(exc, UpstreamCallError) else type(exc).__name__
        now = utcnow()
        task.last_error = message
        if challenge:
            task.status = "needs_user_action"
            account = db.get(Account, task.account_id) if task.account_id else None
            if account is not None:
                account.auth_status = "needs_reauth"
                account.reauth_required = True
                account.last_error = message
        elif possibly_sent and not _can_replay(operation, task.params or {}):
            task.status = "needs_confirmation"
        elif retryable and task.attempts < task.max_attempts and operation.kind != "high_impact" and not operation.requires_confirmation:
            delay = max(_backoff_seconds(task.attempts), retry_after or 0)
            task.status = "retry_wait"
            task.next_attempt_at = now + timedelta(seconds=delay)
            task.scheduled_at = task.next_attempt_at
        else:
            task.status = "failed"
        _record_attempt(db, task, now)
        db.commit()
        return {"status": task.status, "error": message}


def _apply_operation_result(db: Session, task: Task, account: Account, operation_id: str, result: dict[str, Any]) -> None:
    now = utcnow()
    if operation_id in ("check_account", "check_auth"):
        status = result.get("status")
        account.last_checked_at = now
        account.last_error = None
        account.reauth_required = False
        if status in ("active", "ok", "valid"):
            account.auth_status = "active"
        elif status in ("needs_reauth", "expired", "revoked"):
            account.auth_status = "needs_reauth"
            account.reauth_required = True
        if result.get("capabilities"):
            account.capabilities = list(result["capabilities"])
        ent = dict(account.entitlement or {})
        for key in ("plan", "expires_at", "renews_at", "entitlements", "capabilities"):
            if key in result:
                ent[key] = result[key]
        account.entitlement = ent
    elif operation_id == "list_models":
        ent = dict(account.entitlement or {})
        models = result.get("models") or []
        ent["models"] = [{"id": m.get("id"), "capabilities": m.get("capabilities", [])} for m in models if isinstance(m, dict)]
        ent["models_synced_at"] = now.isoformat() + "Z"
        account.entitlement = ent
        account.last_checked_at = now
    elif operation_id == "fetch_quota":
        account.last_checked_at = now
        if result.get("remaining") is not None:
            account.balance = float(result["remaining"])
            account.balance_currency = result.get("currency") or result.get("unit") or "unit"
            account.balance_updated_at = now
        if result.get("quota_total") is not None or result.get("remaining") is not None:
            dedupe_key = f"quota:{account.id}:{now.strftime('%Y-%m-%d')}"
            snapshot = db.scalar(
                select(UpstreamUsageSnapshot)
                .where(
                    UpstreamUsageSnapshot.account_id == account.id,
                    UpstreamUsageSnapshot.metric == "quota",
                    UpstreamUsageSnapshot.dedupe_key == dedupe_key,
                )
                .limit(1)
            )
            values = {
                "window_start": now.replace(hour=0, minute=0, second=0, microsecond=0),
                "window_end": now,
                "value": result.get("remaining"),
                "unit": str(result.get("unit") or "unknown"),
                "remaining": result.get("remaining"),
                "quota_total": result.get("quota_total"),
                "reset_at": _parse_dt(result.get("reset_at")),
                "raw": result.get("raw") or {},
                "dedupe_key": dedupe_key,
                "collected_at": now,
            }
            if snapshot is None:
                db.add(UpstreamUsageSnapshot(account_id=account.id, metric="quota", **values))
            else:
                for key, value in values.items():
                    setattr(snapshot, key, value)
    elif operation_id == "fetch_usage":
        for bucket in result.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            start = _parse_dt(bucket.get("start"))
            end = _parse_dt(bucket.get("end"))
            if start is None or end is None:
                continue
            metric = str(bucket.get("metric") or "requests")
            dedupe_key = f"usage:{account.id}:{int(start.timestamp())}:{int(end.timestamp())}"
            snapshot = db.scalar(
                select(UpstreamUsageSnapshot)
                .where(
                    UpstreamUsageSnapshot.account_id == account.id,
                    UpstreamUsageSnapshot.metric == metric,
                    UpstreamUsageSnapshot.dedupe_key == dedupe_key,
                )
                .limit(1)
            )
            values = {
                "window_start": start,
                "window_end": end,
                "metric": metric,
                "value": bucket.get("units", bucket.get("value")),
                "unit": str(bucket.get("unit") or "count"),
                "raw": bucket,
                "dedupe_key": dedupe_key,
                "collected_at": now,
            }
            if snapshot is None:
                db.add(UpstreamUsageSnapshot(account_id=account.id, **values))
            else:
                for key, value in values.items():
                    setattr(snapshot, key, value)
        account.last_checked_at = now


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except ValueError:
        return None


def run_due_schedules(container) -> int:
    """Create one batch per due schedule; skip missed occurrences instead of replaying them."""
    now = utcnow()
    created = 0
    with container.session_factory() as db:
        lock_admission(db)
        due = list(db.scalars(select(Schedule).where(Schedule.enabled.is_(True), Schedule.next_run_at <= now)).all())
        if not due:
            return 0
        accounts = list(db.scalars(select(Account).where(
            Account.enabled.is_(True),
            Account.auth_status == "active",
            Account.reauth_required.is_(False),
            Account.credential_ref.is_not(None),
            (Account.credential_expires_at.is_(None) | (Account.credential_expires_at > now)),
        )).all())
        for schedule in due:
            operation_id = "fetch_usage" if schedule.task_type == "usage_sync" else schedule.operation_id
            previous_run = schedule.next_run_at
            interval = timedelta(seconds=schedule.interval_seconds)
            occurrence = previous_run + ((now - previous_run) // interval) * interval
            for account in accounts:
                channel = account.channel
                if not channel.enabled or not operation_id:
                    continue
                try:
                    op = find_operation(container.registry, channel.plugin_id, operation_id)
                    params = {}
                    if schedule.task_type == "usage_sync":
                        # Send bounds only if the plugin declares support for them.
                        properties = op.input_schema.get("properties") or {}
                        params = {name: value.isoformat() + "Z" for name, value in (
                            ("window_start", occurrence - interval), ("window_end", occurrence),
                        ) if name in properties}
                    _, was_created = create_task(
                        db,
                        task_type=schedule.task_type,
                        operation_id=operation_id,
                        account=account,
                        registry=container.registry,
                        params=params,
                        trigger="schedule",
                        actor=f"schedule:{schedule.id}",
                        idempotency_key=f"schedule:{schedule.id}:{account.id}:{occurrence.isoformat()}",
                        scheduled_at=now,
                        max_attempts=3,
                    )
                    if was_created:
                        created += 1
                except GatewayError:
                    continue
            schedule.last_run_at = now
            schedule.next_run_at = occurrence + interval
            schedule.updated_at = now
        db.commit()
    return created
