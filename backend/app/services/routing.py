"""Routing: candidate selection, account health/cooldowns, and the failover execution loop."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, AsyncIterator

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import lock_admission, utcnow
from ..models import (
    Account,
    Channel,
    ModelRoute,
    PluginRecord,
    PoolMember,
    RequestRecord,
    RouteAttempt,
)
from ..plugins.base import (
    AccountRef,
    CallResult,
    GatewayError,
    PluginRegistry,
    RequestContext,
    UpstreamCallError,
)
from ..security import CredentialVault
from .accounts import account_ref_with_credentials, new_context
from .admission import _consume_bucket, record_usage_and_settle, release_on_failure


@dataclass
class Candidate:
    route: ModelRoute
    account: Account
    channel: Channel
    plugin_id: str
    upstream_model: str
    priority: int
    weight: int
    account_priority: int
    eligible: bool = True
    skip_reason: str | None = None
    skip_code: str | None = None


@dataclass
class CandidatePlan:
    public_model: str
    candidates: list[Candidate] = field(default_factory=list)
    denied: list[Candidate] = field(default_factory=list)
    route_count: int = 0


def effective_capabilities(registry: PluginRegistry, cand: Candidate) -> set[str]:
    plugin = registry.maybe_get(cand.plugin_id)
    caps = set(plugin.static_capabilities) if plugin else set()
    if cand.account.capabilities:
        caps.intersection_update(cand.account.capabilities)
    if cand.route.capabilities:
        caps.intersection_update(cand.route.capabilities)
    for model in cand.account.entitlement.get("models", []):
        if model.get("id") == cand.upstream_model:
            caps.intersection_update(model.get("capabilities", []))
            break
    return caps


def build_candidate_plan(
    session: Session,
    public_model: str,
    *,
    gateway_key_id: str | None = None,
    registry: PluginRegistry | None = None,
    require_capability: str | None = None,
    required_capabilities: set[str] | None = None,
    pinned_account_id: str | None = None,
) -> CandidatePlan:
    """Resolve public model -> candidate accounts across pools/routes, ordered by preference."""
    plan = CandidatePlan(public_model=public_model)
    routes = list(
        session.scalars(
            select(ModelRoute).where(ModelRoute.public_model == public_model, ModelRoute.enabled.is_(True)).order_by(ModelRoute.priority.asc(), ModelRoute.id.asc())
        ).all()
    )
    plan.route_count = len(routes)
    now = utcnow()
    required = (required_capabilities or set()) | ({require_capability} if require_capability else set())
    for route in routes:
        members = list(
            session.scalars(
                select(PoolMember).where(PoolMember.pool_id == route.pool_id, PoolMember.enabled.is_(True))
            ).all()
        )
        for member in members:
            account = session.get(Account, member.account_id)
            if account is None:
                continue
            channel = session.get(Channel, account.channel_id)
            if channel is None:
                continue
            if route.plugin_id and channel.plugin_id != route.plugin_id:
                continue
            if route.channel_id and channel.id != route.channel_id:
                continue
            if pinned_account_id and account.id != pinned_account_id:
                continue
            cand = Candidate(
                route=route,
                account=account,
                channel=channel,
                plugin_id=channel.plugin_id,
                upstream_model=route.upstream_model,
                priority=route.priority,
                weight=route.weight * member.weight * account.weight,
                account_priority=member.priority,
                skip_reason=None,
                skip_code=None,
            )
            reason, code = _ineligible_reason(session, cand, now, required, registry)
            if reason:
                cand.eligible = False
                cand.skip_reason = reason
                cand.skip_code = code
                plan.denied.append(cand)
                continue
            plan.candidates.append(cand)
    # Preferred first: lower route priority, then lower account priority, then higher weight.
    plan.candidates.sort(key=lambda c: (c.priority, c.account_priority, c.account.priority, -c.weight, c.account.id))
    return plan


def _ineligible_reason(
    session: Session,
    cand: Candidate,
    now,
    required_capabilities: set[str],
    registry: PluginRegistry | None,
) -> tuple[str | None, str | None]:
    account = cand.account
    plugin = registry.maybe_get(cand.plugin_id) if registry else None
    record = session.get(PluginRecord, cand.plugin_id)
    if record is None or not record.enabled or record.status != "ready":
        return "插件不可用或契约不兼容", "plugin_unavailable"
    if plugin is None:
        return "插件未注册", "plugin_unavailable"
    if not account.enabled:
        return "账号已停用", "account_disabled"
    if not cand.channel.enabled:
        return "渠道已停用", "channel_disabled"
    if account.reauth_required or account.auth_status in ("needs_reauth", "revoked", "pending", "disabled"):
        return f"账号授权状态为 {account.auth_status}，需要重新授权", "account_not_authorized"
    if account.auth_status != "active":
        return f"账号授权状态为 {account.auth_status}", "account_not_authorized"
    if account.cooldown_until and account.cooldown_until > now:
        return f"账号冷却中：{account.cooldown_reason or 'upstream rate limited'}", "account_cooling_down"
    if account.credential_expires_at and account.credential_expires_at <= now:
        return "账号凭据已过期", "account_credential_expired"
    if account.balance is not None and account.balance <= 0:
        return "上游额度已耗尽", "account_quota_exhausted"
    if registry and (missing := required_capabilities - effective_capabilities(registry, cand)):
        return f"不支持能力 {', '.join(sorted(missing))}", "capability_not_supported"
    for label, column, target, limit in (
        ("route", RequestRecord.final_route_id, cand.route.id, cand.route.max_concurrency),
        ("account", RequestRecord.final_account_id, account.id, account.max_concurrency),
        ("channel", RequestRecord.final_channel_id, cand.channel.id, cand.channel.max_concurrency),
    ):
        if limit is not None:
            count = session.scalar(select(func.count()).select_from(RequestRecord).where(column == target, RequestRecord.finished_at.is_(None))) or 0
            if count >= limit:
                return f"{label} 并发已满（{limit}）", f"{label}_concurrency_full"
    return None, None


def choose_next(plan: CandidatePlan, tried: set[str], pin_account: str | None) -> Candidate | None:
    for cand in plan.candidates:
        if cand.account.id in tried:
            continue
        if pin_account and cand.account.id != pin_account:
            continue
        if not cand.eligible:
            continue
        return cand
    return None


@dataclass
class ExecutionOutcome:
    result: CallResult | None = None
    candidate: Candidate | None = None
    context: RequestContext | None = None
    account_ref: AccountRef | None = None
    attempts: list[dict[str, Any]] = field(default_factory=list)
    error: GatewayError | None = None
    committed: bool = False
    execution_unknown: bool = False


def _openai_error_from_upstream(exc: UpstreamCallError) -> GatewayError:
    if exc.challenge or exc.outcome == "auth_failed":
        return GatewayError(502, "upstream_auth_failed", "上游账号授权失效，已从路由池摘除；请管理员重新授权", error_type="authentication_error")
    if exc.outcome == "rate_limited":
        return GatewayError(429, "upstream_rate_limited", "上游请求速率受限", retry_after=exc.retry_after or 30)
    if exc.code == "capability_not_supported":
        return GatewayError(400, "capability_not_supported", exc.message)
    if exc.outcome == "stream_interrupted":
        return GatewayError(502, "upstream_stream_interrupted", exc.message)
    if exc.outcome == "failed_before_send":
        return GatewayError(502, "upstream_unreachable", exc.message)
    return GatewayError(502, exc.code if exc.code.startswith("upstream") else "upstream_error", "上游未返回有效结果")


async def execute_with_failover(
    session_factory,
    settings: Settings,
    registry: PluginRegistry,
    vault: CredentialVault,
    *,
    request_id: str,
    public_model: str,
    payload: dict[str, Any],
    gateway_key_id: str | None,
    required_capabilities: set[str] | None = None,
    pinned_account_id: str | None = None,
    session_id: str | None = None,
    remote_session_ref: str | None = None,
    is_session_pinned: bool = False,
    max_attempts: int | None = None,
) -> ExecutionOutcome:
    """Try candidates until one produces a usable result or the budget is exhausted.

    Switch only on pre-send failure or explicit auth/rate rejection. An ambiguous failure
    after sending is never replayed. Streams remain bound after their first event.
    """
    max_attempts = max_attempts or settings.max_route_attempts
    tried: set[str] = set()
    attempts_log: list[dict[str, Any]] = []
    outcome = ExecutionOutcome()
    last_error: GatewayError | None = None
    pin = pinned_account_id if is_session_pinned else None
    blocked_channels: set[str] = set()
    deadline = time.monotonic() + (settings.stream_timeout_seconds if payload.get("stream") else settings.gateway_timeout_seconds)
    for attempt_no in range(1, max_attempts + 1):
        with session_factory() as session:
            lock_admission(session)
            plan = build_candidate_plan(
                session,
                public_model,
                gateway_key_id=gateway_key_id,
                registry=registry,
                required_capabilities=required_capabilities,
                pinned_account_id=pin,
            )
            if pin and not plan.candidates and not any(c.account.id == pin for c in plan.denied):
                # Pinned session's account no longer participates in the route.
                plan.denied.append(
                    Candidate(
                        route=ModelRoute(id="", pool_id="", upstream_model=""),
                        account=Account(id=pin, channel_id="", name="pinned", auth_status="disabled"),
                        channel=Channel(id="", plugin_id="", name=""),
                        plugin_id="",
                        upstream_model="",
                        priority=0,
                        weight=0,
                        account_priority=0,
                        eligible=False,
                        skip_reason="会话绑定的账号已不在该模型的路由中",
                        skip_code="session_account_unavailable",
                    )
                )
            cand = next((c for c in plan.candidates if c.account.id not in tried and c.channel.id not in blocked_channels), None)
            if cand is None:
                if not plan.candidates and not plan.denied:
                    last_error = last_error or GatewayError(404, "model_not_found", f"公开模型 {public_model} 未配置可用路由")
                elif not attempts_log:
                    reasons = "; ".join(f"{c.account.name}: {c.skip_reason}" for c in plan.denied[:4]) or "无可用账号"
                    last_error = GatewayError(503, "no_eligible_account", f"模型 {public_model} 当前没有可用账号（{reasons}）")
                break
            tried.add(cand.account.id)
            if cand.channel.rpm:
                allowed, retry = _consume_bucket(session, f"rpm:channel:{cand.channel.id}", cand.channel.rpm, cand.channel.rpm, 1, time.time())
                if not allowed:
                    blocked_channels.add(cand.channel.id)
                    last_error = GatewayError(429, "channel_rate_limit", "渠道请求速率受限", retry_after=retry)
                    continue
            try:
                account_ref = account_ref_with_credentials(vault, cand.account, cand.channel)
            except GatewayError as exc:
                last_error = exc
                attempts_log.append({"attempt_no": attempt_no, "account_id": cand.account.id, "account": cand.account.name, "channel": cand.channel.name, "plugin_id": cand.plugin_id, "outcome": "failed_before_send", "reason": exc.message, "error_code": exc.code, "http_status": None})
                _record_attempt(session, request_id, attempt_no, cand, "failed_before_send", exc.message, exc.code, None, 0, False)
                session.commit()
                continue
            plugin = registry.get(cand.plugin_id)
            if remote_session_ref:
                account_ref.remote_session_ref = remote_session_ref
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                last_error = GatewayError(504, "gateway_timeout", "请求已达到截止时间")
                break
            ctx = new_context(
                request_id=request_id,
                public_model=public_model,
                upstream_model=cand.upstream_model,
                account=account_ref,
                stream=bool(payload.get("stream")),
                timeout_seconds=timeout,
                client_key_id=gateway_key_id,
                attempt_no=attempt_no,
                session_id=session_id,
                extra={"response_format": (payload.get("response_format") or {}).get("type")},
            )
            if remote_session_ref:
                ctx.extra["remote_session_ref"] = remote_session_ref
            record = session.get(RequestRecord, request_id)
            record.final_account_id = cand.account.id
            record.final_channel_id = cand.channel.id
            record.final_route_id = cand.route.id
            record.plugin_id = cand.plugin_id
            session.commit()  # no write transaction spans upstream I/O
            started = time.monotonic()
            try:
                async with asyncio.timeout_at(asyncio.get_running_loop().time() + ctx.remaining_seconds()):
                    call_result: CallResult = await plugin.chat(account_ref, ctx, payload)
                if call_result.stream is not None:
                    # Consume the first valid upstream event BEFORE committing the account.
                    # If the stream fails here, nothing was sent to the downstream client and
                    # failover remains possible for retryable failures.
                    async with asyncio.timeout(ctx.remaining_seconds()):
                        first_chunk = await _first_stream_item(call_result.stream)
                    async def replay(first=first_chunk, rest=call_result.stream) -> AsyncIterator[bytes]:
                        try:
                            yield first
                            async for item in rest:
                                yield item
                        finally:
                            await rest.aclose()
                    call_result.stream = replay()
                    ctx.extra["first_chunk_at"] = utcnow()
                latency_ms = int((time.monotonic() - started) * 1000)
                _record_attempt(session, request_id, attempt_no, cand, "succeeded", None, None, call_result.upstream_status, latency_ms, False)
                session.commit()
                outcome.result = call_result
                outcome.candidate = cand
                outcome.context = ctx
                outcome.account_ref = account_ref
                outcome.attempts = attempts_log
                outcome.committed = True
                return outcome
            except UpstreamCallError as exc:
                latency_ms = int((time.monotonic() - started) * 1000)
                if isinstance(exc.__cause__, asyncio.CancelledError):
                    raise exc.__cause__
                _record_attempt(session, request_id, attempt_no, cand, exc.outcome, exc.code, exc.code, exc.status, latency_ms, exc.retryable, session_id=session_id)
                attempts_log.append({"attempt_no": attempt_no, "account_id": cand.account.id, "account": cand.account.name, "channel": cand.channel.name, "plugin_id": cand.plugin_id, "outcome": exc.outcome, "reason": exc.message, "error_code": exc.code, "http_status": exc.status})
                _apply_failure_side_effects(session, cand, exc)
                last_error = _openai_error_from_upstream(exc)
                explicit_rejection = exc.outcome in ("auth_failed", "rate_limited") or bool(exc.status and 400 <= exc.status < 500)
                outcome.execution_unknown = exc.sent and not explicit_rejection
                session.commit()
                if is_session_pinned or not cand.route.fallback_allowed or exc.challenge:
                    break
                if exc.outcome == "rate_limited":
                    blocked_channels.add(cand.channel.id)
                if not exc.sent or exc.outcome in ("auth_failed", "rate_limited"):
                    continue
                break
            except GatewayError as exc:
                latency_ms = int((time.monotonic() - started) * 1000)
                _record_attempt(session, request_id, attempt_no, cand, "failed_before_send", exc.message, exc.code, None, latency_ms, False)
                attempts_log.append({"attempt_no": attempt_no, "account_id": cand.account.id, "account": cand.account.name, "channel": cand.channel.name, "plugin_id": cand.plugin_id, "outcome": "failed_before_send", "reason": exc.message, "error_code": exc.code, "http_status": None})
                last_error = exc
                session.commit()
                break
            except Exception as exc:  # noqa: BLE001
                latency_ms = int((time.monotonic() - started) * 1000)
                code = "gateway_timeout" if isinstance(exc, TimeoutError) else "plugin_internal_error"
                _record_attempt(session, request_id, attempt_no, cand, "unknown", code, code, None, latency_ms, False)
                last_error = GatewayError(504 if isinstance(exc, TimeoutError) else 502, code, "上游调用未确认完成")
                outcome.execution_unknown = True
                session.commit()
                break
    outcome.attempts = attempts_log
    outcome.error = last_error or GatewayError(502, "upstream_error", "所有候选账号均不可用")
    return outcome


async def _first_stream_item(stream: AsyncIterator[bytes]) -> bytes:
    try:
        return await stream.__anext__()
    except StopAsyncIteration as exc:
        raise UpstreamCallError("upstream returned an empty stream", code="upstream_stream_interrupted", outcome="stream_interrupted") from exc


def _record_attempt(session, request_id: str, attempt_no: int, cand: Candidate, outcome: str, reason: str | None, error_code: str | None, http_status: int | None, latency_ms: int, retryable: bool, session_id: str | None = None) -> None:
    session.add(
        RouteAttempt(
            request_id=request_id,
            session_id=session_id,
            attempt_no=attempt_no,
            account_id=cand.account.id,
            channel_id=cand.channel.id,
            plugin_id=cand.plugin_id,
            plugin_version=(entry.version if (entry := session.get(PluginRecord, cand.plugin_id)) else None),
            route_id=cand.route.id,
            public_model=cand.route.public_model,
            upstream_model=cand.upstream_model,
            outcome=outcome,
            reason=(reason or "")[:200] or None,
            http_status=http_status,
            error_code=error_code,
            latency_ms=latency_ms,
            retryable=retryable,
        )
    )
    record = session.get(RequestRecord, request_id)
    if record is not None:
        record.attempt_count = max(record.attempt_count, attempt_no)
        if outcome == "succeeded":
            record.final_account_id = cand.account.id
            record.final_channel_id = cand.channel.id
            record.final_route_id = cand.route.id
            record.plugin_id = cand.plugin_id
            record.status = "in_progress"
            if attempt_no > 1:
                record.switched = True


def _apply_failure_side_effects(session: Session, cand: Candidate, exc: UpstreamCallError) -> None:
    now = utcnow()
    account = session.get(Account, cand.account.id)
    if account is None:
        return
    if exc.challenge or exc.outcome == "auth_failed":
        account.auth_status = "needs_reauth"
        account.reauth_required = True
        account.last_error = exc.code
        account.last_checked_at = now
        # Do not delete credentials automatically; reauth replaces them.
    elif exc.outcome == "rate_limited":
        retry = exc.retry_after or 30
        account.cooldown_until = now + timedelta(seconds=min(retry, 3600))
        account.cooldown_reason = f"HTTP 429 from {cand.channel.name}"
        account.last_error = exc.code
    else:
        account.last_error = exc.code
        account.last_checked_at = now


def finalize_success(
    session: Session,
    *,
    request_id: str,
    gateway_key_id: str | None,
    reserved_tokens: int,
    status: str,
    usage: dict | None,
    usage_source: str,
) -> None:
    record_usage_and_settle(
        session,
        request_id,
        gateway_key_id=gateway_key_id,
        reserved_tokens=reserved_tokens,
        usage=usage,
        usage_source=usage_source,
        status=status,
        final_status=status,
    )


def finalize_failure(
    session: Session,
    *,
    request_id: str,
    gateway_key_id: str | None,
    reserved_tokens: int,
    status: str,
    error_code: str | None,
    error_message: str | None,
    http_status: int | None,
) -> None:
    record = session.get(RequestRecord, request_id)
    if record is not None:
        record.error_code = error_code
        record.error_message = (error_message or "")[:1000] or None
        record.http_status = http_status
    release_on_failure(session, request_id, gateway_key_id=gateway_key_id, reserved_tokens=reserved_tokens, reason=error_code or status, status=status)
