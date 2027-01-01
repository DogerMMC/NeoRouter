"""Request admission: key authentication, IP/model checks, concurrency, token buckets and reservations."""

from __future__ import annotations

import ipaddress
import time
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import GatewayKey, LedgerEntry, RateBucket, RequestRecord
from ..plugins.base import GatewayError
from ..security import hash_secret


@dataclass
class Admission:
    gateway_key: GatewayKey
    reserved_tokens: int
    is_new_request: bool
    existing: RequestRecord | None = None


def estimate_prompt_tokens(payload: dict) -> int:
    """Rough, deterministic token estimate for admission reservation (never reported as exact usage)."""
    total_chars = 0
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            total_chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if isinstance(part.get("text"), str):
                        total_chars += len(part["text"])
                    elif part.get("type") == "image_url":
                        total_chars += 400  # image placeholder estimate
        for call in message.get("tool_calls") or []:
            total_chars += len(str(call))
    if payload.get("tools"):
        total_chars += len(str(payload["tools"]))
    return max(1, total_chars // 4)


def estimate_reservation(payload: dict) -> int:
    prompt = estimate_prompt_tokens(payload)
    max_tokens = payload.get("max_tokens") or payload.get("max_completion_tokens") or 512
    try:
        max_tokens = int(max_tokens)
    except (TypeError, ValueError):
        max_tokens = 512
    return prompt + max(16, min(max_tokens, 8192))


def client_ip_from(request_headers: dict[str, str], peer: str | None, trust_proxy: bool) -> str:
    if trust_proxy and request_headers.get("x-forwarded-for"):
        return request_headers["x-forwarded-for"].split(",")[0].strip()
    return peer or "unknown"


def ip_allowed(ip: str, allowed: list[str] | None) -> bool:
    if not allowed:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in allowed:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def authenticate_gateway_key(session: Session, raw_key: str) -> GatewayKey:
    if not raw_key:
        raise GatewayError(401, "missing_api_key", "缺少网关 API Key，请在 Authorization 头中提供 Bearer Key")
    key = session.scalar(select(GatewayKey).where(GatewayKey.key_hash == hash_secret(raw_key)))
    if not key:
        raise GatewayError(401, "invalid_api_key", "网关 API Key 无效")
    if key.status != "active":
        raise GatewayError(401, "api_key_revoked", f"网关 API Key 已停用（状态：{key.status}）")
    if key.expires_at and key.expires_at <= utcnow():
        raise GatewayError(401, "api_key_expired", "网关 API Key 已过期")
    return key


def key_can_access_model(key: GatewayKey, public_model: str) -> bool:
    if key.allowed_models is None:
        return True
    return public_model in key.allowed_models


def _consume_bucket(session: Session, bucket_key: str, capacity: int, rate_per_minute: int, cost: float, now_epoch: float) -> tuple[bool, int]:
    """Token bucket in DB. Returns (allowed, retry_after_seconds)."""
    refill = rate_per_minute / 60.0
    bucket = session.get(RateBucket, bucket_key)
    if bucket is None:
        bucket = RateBucket(bucket_key=bucket_key, tokens=float(capacity), capacity=float(capacity), refill_per_second=refill, updated_at=utcnow())
        session.add(bucket)
        session.flush()
    else:
        elapsed = max(0.0, now_epoch - bucket.updated_at.replace(tzinfo=__import__("datetime").timezone.utc).timestamp())
        bucket.tokens = min(bucket.capacity, bucket.tokens + elapsed * bucket.refill_per_second)
        bucket.capacity = float(capacity)
        bucket.refill_per_second = refill
    if bucket.tokens >= cost:
        bucket.tokens -= cost
        bucket.updated_at = utcnow()
        return True, 0
    needed = cost - bucket.tokens
    retry = int(needed / refill) + 1 if refill > 0 else 60
    bucket.updated_at = utcnow()
    return False, max(1, retry)


def admit_request(
    session: Session,
    key: GatewayKey,
    payload: dict,
    *,
    client_ip: str,
    public_model: str,
    request_id: str,
) -> Admission:
    """Admission checks in a short transaction. Creates the request row + reservation if new."""
    if not ip_allowed(client_ip, key.allowed_ips):
        raise GatewayError(403, "ip_not_allowed", f"来源 IP {client_ip} 不在该 Key 的允许列表中")
    if not key_can_access_model(key, public_model):
        raise GatewayError(403, "model_not_allowed", f"该网关 Key 无权访问模型 {public_model}")

    existing = session.get(RequestRecord, request_id)
    if existing is not None:
        if existing.gateway_key_id != key.id:
            raise GatewayError(409, "request_id_conflict", "request_id 已被其他 Key 使用")
        if existing.status in ("success", "started", "in_progress"):
            # Idempotent replay: do not re-reserve or re-execute.
            return Admission(gateway_key=key, reserved_tokens=existing.reserved_tokens, is_new_request=False, existing=existing)
        raise GatewayError(409, "request_id_conflict", "request_id 已用于一次已结束的请求，请使用新的 request_id")

    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)

    # Concurrency: request rows are authoritative; in-flight = started with no finished_at.
    inflight = session.scalar(
        select(func.count()).select_from(RequestRecord).where(
            RequestRecord.gateway_key_id == key.id, RequestRecord.finished_at.is_(None)
        )
    ) or 0
    if inflight >= key.max_concurrency:
        raise GatewayError(429, "key_concurrency_limit", f"网关 Key 并发已达上限（{key.max_concurrency}）", retry_after=1)

    if key.rpm:
        allowed, retry = _consume_bucket(session, f"rpm:key:{key.id}", max(1, key.rpm), key.rpm, 1.0, time.time())
        if not allowed:
            raise GatewayError(429, "rate_limit_exceeded", f"网关 Key 请求速率超限（{key.rpm} RPM）", retry_after=retry)

    estimate = estimate_reservation(payload)
    if key.tpm:
        allowed, retry = _consume_bucket(session, f"tpm:key:{key.id}", max(1, key.tpm), key.tpm, float(estimate), time.time())
        if not allowed:
            raise GatewayError(429, "token_rate_limit_exceeded", f"网关 Key Token 速率超限（{key.tpm} TPM）", retry_after=retry)

    # Quota windows count settled + reserved tokens (conservative).
    def window_tokens(start) -> int:
        used = session.scalar(
            select(func.coalesce(func.sum(LedgerEntry.tokens), 0)).where(
                LedgerEntry.gateway_key_id == key.id,
                LedgerEntry.entry_type == "reserve",
                LedgerEntry.created_at >= start,
            )
        ) or 0
        released = session.scalar(
            select(func.coalesce(func.sum(LedgerEntry.tokens), 0)).where(
                LedgerEntry.gateway_key_id == key.id,
                LedgerEntry.entry_type == "release",
                LedgerEntry.created_at >= start,
            )
        ) or 0
        return int(used) - int(released)

    if key.daily_token_limit is not None:
        used = window_tokens(day_start)
        if used + estimate > key.daily_token_limit:
            raise GatewayError(429, "daily_quota_exceeded", f"该 Key 今日 Token 额度不足（已预留/使用 {used}，上限 {key.daily_token_limit}）", retry_after=60)
    if key.monthly_token_limit is not None:
        used = window_tokens(month_start)
        if used + estimate > key.monthly_token_limit:
            raise GatewayError(429, "monthly_quota_exceeded", f"该 Key 本月 Token 额度不足（已预留/使用 {used}，上限 {key.monthly_token_limit}）", retry_after=3600)
    if key.daily_request_limit is not None:
        used_req = session.scalar(
            select(func.count()).select_from(RequestRecord).where(
                RequestRecord.gateway_key_id == key.id, RequestRecord.started_at >= day_start
            )
        ) or 0
        if used_req >= key.daily_request_limit:
            raise GatewayError(429, "daily_request_limit", f"该 Key 今日请求数已达上限（{key.daily_request_limit}）", retry_after=60)

    record = RequestRecord(
        id=request_id,
        gateway_key_id=key.id,
        public_model=public_model,
        endpoint="/v1/chat/completions",
        stream=bool(payload.get("stream")),
        status="started",
        started_at=now,
        client_ip=client_ip,
        reserved_tokens=estimate,
    )
    session.add(record)
    session.flush()
    session.add(
        LedgerEntry(
            request_id=request_id,
            gateway_key_id=key.id,
            entry_type="reserve",
            tokens=estimate,
            quantity_unit="tokens",
            usage_source="estimated",
            idempotency_key="reserve:initial",
            reason="request admission reservation",
        )
    )
    key.last_used_at = now
    session.flush()
    return Admission(gateway_key=key, reserved_tokens=estimate, is_new_request=True, existing=record)


def record_usage_and_settle(
    session: Session,
    request_id: str,
    *,
    gateway_key_id: str | None,
    reserved_tokens: int,
    usage: dict | None,
    usage_source: str,
    status: str,
    final_status: str,
    actual_usage_is_final: bool = True,
) -> None:
    """Write immutable usage + settle + release events exactly once per request_id."""
    existing = session.scalar(
        select(LedgerEntry).where(LedgerEntry.request_id == request_id, LedgerEntry.entry_type == "settle")
    )
    if existing is not None:
        return
    record = session.get(RequestRecord, request_id)
    if usage:
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        total = usage.get("total_tokens")
        if total is None and (input_tokens is not None or output_tokens is not None):
            total = (input_tokens or 0) + (output_tokens or 0)
    else:
        input_tokens = output_tokens = total = None
    if usage_source == "upstream" and total is not None:
        settled = int(total)
    elif usage_source == "estimated" and total is not None:
        settled = int(total)
    elif usage_source == "unknown" and total is None:
        settled = None
    else:
        settled = int(total) if total is not None else None
    if settled is None:
        # Unknown usage: do not pretend zero. Release full reservation but mark unknown.
        settled_for_release = 0
    else:
        settled_for_release = settled
    if record is not None:
        record.input_tokens = input_tokens
        record.output_tokens = output_tokens
        record.total_tokens = total
        record.usage_source = usage_source
        record.settled_tokens = settled if settled is not None else 0
        record.status = status
        record.finished_at = record.finished_at or utcnow()
        if record.started_at and record.finished_at:
            record.duration_ms = int((record.finished_at - record.started_at).total_seconds() * 1000)
    if settled is not None and settled > 0:
        session.add(
            LedgerEntry(
                request_id=request_id,
                gateway_key_id=gateway_key_id,
                entry_type="usage",
                tokens=settled,
                usage_source=usage_source,
                idempotency_key="usage:final",
                reason="final usage report",
            )
        )
    delta = reserved_tokens - settled_for_release
    if delta > 0:
        session.add(
            LedgerEntry(
                request_id=request_id,
                gateway_key_id=gateway_key_id,
                entry_type="release",
                tokens=delta,
                usage_source="estimated",
                idempotency_key="release:settle",
                reason="unused reservation released at settlement",
            )
        )
    elif delta < 0:
        session.add(
            LedgerEntry(
                request_id=request_id,
                gateway_key_id=gateway_key_id,
                entry_type="reserve",
                tokens=-delta,
                usage_source=usage_source,
                idempotency_key="reserve:overage",
                reason="settled usage exceeded initial reservation",
            )
        )
    session.add(
        LedgerEntry(
            request_id=request_id,
            gateway_key_id=gateway_key_id,
            entry_type="settle",
            tokens=settled or 0,
            usage_source=usage_source,
            idempotency_key="settle:final",
            reason=f"settlement status={status}",
            meta={"status": status, "reserved": reserved_tokens, "actual": settled},
        )
    )
    session.flush()


def release_on_failure(session: Session, request_id: str, *, gateway_key_id: str | None, reserved_tokens: int, reason: str, status: str) -> None:
    """Release reservation for a request that produced no billable usage (rejected/cancelled/failed before output)."""
    existing = session.scalar(
        select(LedgerEntry).where(LedgerEntry.request_id == request_id, LedgerEntry.entry_type == "settle")
    )
    if existing is not None:
        return
    if reserved_tokens > 0:
        session.add(
            LedgerEntry(
                request_id=request_id,
                gateway_key_id=gateway_key_id,
                entry_type="release",
                tokens=reserved_tokens,
                usage_source="estimated",
                idempotency_key="release:failure",
                reason=reason,
            )
        )
    session.add(
        LedgerEntry(
            request_id=request_id,
            gateway_key_id=gateway_key_id,
            entry_type="settle",
            tokens=0,
            usage_source="unknown",
            idempotency_key="settle:final",
            reason=f"settlement status={status}: {reason}",
            meta={"status": status, "reserved": reserved_tokens, "actual": None},
        )
    )
    record = session.get(RequestRecord, request_id)
    if record is not None:
        record.status = status
        record.usage_source = "unknown"
        record.finished_at = record.finished_at or utcnow()
        if record.started_at and record.finished_at:
            record.duration_ms = int((record.finished_at - record.started_at).total_seconds() * 1000)
    session.flush()
