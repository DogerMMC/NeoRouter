"""SQLAlchemy models for NeoRouter's control plane, data plane and ledger."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, utcnow


def new_id(prefix: str = "") -> str:
    value = uuid.uuid4().hex
    return f"{prefix}{value}" if prefix else value


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class Admin(TimestampMixin, Base):
    __tablename__ = "admins"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("adm_"))
    username: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    password_salt: Mapped[str] = mapped_column(String(64), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("ses_"))
    admin_id: Mapped[str] = mapped_column(ForeignKey("admins.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class GatewayKey(TimestampMixin, Base):
    __tablename__ = "gateway_keys"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("key_"))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(24), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)  # active|disabled|revoked
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    allowed_models: Mapped[list[str] | None] = mapped_column(JSON)  # None = all public models
    max_concurrency: Mapped[int] = mapped_column(Integer, default=8, nullable=False)
    rpm: Mapped[int | None] = mapped_column(Integer)
    tpm: Mapped[int | None] = mapped_column(Integer)
    daily_token_limit: Mapped[int | None] = mapped_column(Integer)
    monthly_token_limit: Mapped[int | None] = mapped_column(Integer)
    allowed_ips: Mapped[list[str] | None] = mapped_column(JSON)
    daily_request_limit: Mapped[int | None] = mapped_column(Integer)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)


class PluginRecord(TimestampMixin, Base):
    __tablename__ = "plugins"
    plugin_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    version: Mapped[str] = mapped_column(String(30), nullable=False)
    contract_version: Mapped[str] = mapped_column(String(20), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="ready", nullable=False)  # ready|disabled|incompatible
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime)


class Channel(TimestampMixin, Base):
    __tablename__ = "channels"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("ch_"))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    plugin_id: Mapped[str] = mapped_column(String(80), ForeignKey("plugins.plugin_id"), index=True)
    region: Mapped[str] = mapped_column(String(40), default="default", nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    max_concurrency: Mapped[int] = mapped_column(Integer, default=16, nullable=False)
    rpm: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)


class Account(TimestampMixin, Base):
    __tablename__ = "accounts"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("acc_"))
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    auth_type: Mapped[str] = mapped_column(String(30), default="api_key", nullable=False)
    credential_ref: Mapped[str | None] = mapped_column(String(60))
    credential_hint: Mapped[str | None] = mapped_column(String(60))
    credential_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    auth_status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    # pending|active|needs_reauth|disabled|revoked
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    timezone: Mapped[str] = mapped_column(String(60), default="Asia/Shanghai", nullable=False)
    max_concurrency: Mapped[int] = mapped_column(Integer, default=4, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    weight: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    balance: Mapped[float | None] = mapped_column(Float)
    balance_currency: Mapped[str | None] = mapped_column(String(10))
    balance_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    entitlement: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    reauth_required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime)
    cooldown_reason: Mapped[str | None] = mapped_column(String(120))

    channel: Mapped[Channel] = relationship(lazy="joined")


class AccountPool(TimestampMixin, Base):
    __tablename__ = "account_pools"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("pool_"))
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)


class PoolMember(Base):
    __tablename__ = "pool_members"
    __table_args__ = (UniqueConstraint("pool_id", "account_id", name="uq_pool_account"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("pm_"))
    pool_id: Mapped[str] = mapped_column(ForeignKey("account_pools.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    weight: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ModelRoute(TimestampMixin, Base):
    __tablename__ = "model_routes"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("rt_"))
    public_model: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    pool_id: Mapped[str] = mapped_column(ForeignKey("account_pools.id", ondelete="CASCADE"), index=True)
    upstream_model: Mapped[str] = mapped_column(String(160), nullable=False)
    plugin_id: Mapped[str | None] = mapped_column(String(80))
    channel_id: Mapped[str | None] = mapped_column(String(40))
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)  # lower = preferred tier
    weight: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    max_concurrency: Mapped[int | None] = mapped_column(Integer)
    fallback_allowed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)


class SiteSession(TimestampMixin, Base):
    __tablename__ = "site_sessions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("ss_"))
    gateway_key_id: Mapped[str | None] = mapped_column(String(40), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    channel_id: Mapped[str] = mapped_column(String(40), nullable=False)
    remote_session_ref: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)  # active|revoked|expired
    model: Mapped[str | None] = mapped_column(String(160))
    message_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class RequestRecord(Base):
    __tablename__ = "requests"
    __table_args__ = (
        Index("ix_requests_started", "started_at"),
        Index("ix_requests_key_started", "gateway_key_id", "started_at"),
    )
    id: Mapped[str] = mapped_column(String(48), primary_key=True)  # request_id from caller or generated
    gateway_key_id: Mapped[str | None] = mapped_column(String(40), index=True)
    public_model: Mapped[str | None] = mapped_column(String(160))
    endpoint: Mapped[str] = mapped_column(String(80), default="/v1/chat/completions", nullable=False)
    stream: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="started", nullable=False)
    # started|success|failed|rejected|cancelled|unknown|in_progress
    http_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(Text)
    final_account_id: Mapped[str | None] = mapped_column(String(40))
    final_channel_id: Mapped[str | None] = mapped_column(String(40))
    final_route_id: Mapped[str | None] = mapped_column(String(40))
    plugin_id: Mapped[str | None] = mapped_column(String(80))
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    switched: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    usage_source: Mapped[str] = mapped_column(String(20), default="unknown", nullable=False)  # upstream|estimated|unknown
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    first_token_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    client_ip: Mapped[str | None] = mapped_column(String(64))
    session_id: Mapped[str | None] = mapped_column(String(40))
    reserved_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    settled_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_amount: Mapped[float | None] = mapped_column(Float)
    cost_currency: Mapped[str | None] = mapped_column(String(10))


class RouteAttempt(Base):
    __tablename__ = "route_attempts"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("att_"))
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[str | None] = mapped_column(String(40), index=True)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    account_id: Mapped[str | None] = mapped_column(String(40))
    channel_id: Mapped[str | None] = mapped_column(String(40))
    plugin_id: Mapped[str | None] = mapped_column(String(80))
    plugin_version: Mapped[str | None] = mapped_column(String(30))
    route_id: Mapped[str | None] = mapped_column(String(40))
    public_model: Mapped[str | None] = mapped_column(String(160))
    upstream_model: Mapped[str | None] = mapped_column(String(160))
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    # succeeded|failed_before_send|upstream_error|rate_limited|auth_failed|stream_interrupted|skipped|cancelled
    reason: Mapped[str | None] = mapped_column(String(200))
    http_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(80))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    retryable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    upstream_cost: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class UpstreamUsageSnapshot(Base):
    __tablename__ = "upstream_usage_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "window_start", "window_end", "metric", "dedupe_key", name="uq_usage_snapshot"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("us_"))
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    window_start: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    metric: Mapped[str] = mapped_column(String(60), default="requests", nullable=False)
    value: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(30), default="count", nullable=False)
    remaining: Mapped[float | None] = mapped_column(Float)
    quota_total: Mapped[float | None] = mapped_column(Float)
    reset_at: Mapped[datetime | None] = mapped_column(DateTime)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False)
    collected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class LedgerEntry(Base):
    """Append-only accounting events. Rows are never updated or deleted."""

    __tablename__ = "ledger_entries"
    __table_args__ = (UniqueConstraint("request_id", "entry_type", "idempotency_key", name="uq_ledger_event"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("led_"))
    request_id: Mapped[str] = mapped_column(String(48), index=True, nullable=False)
    gateway_key_id: Mapped[str | None] = mapped_column(String(40), index=True)
    account_id: Mapped[str | None] = mapped_column(String(40))
    entry_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # reserve|usage|settle|release|adjust
    tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    amount: Mapped[float | None] = mapped_column(Float)
    currency: Mapped[str | None] = mapped_column(String(10))
    quantity_unit: Mapped[str] = mapped_column(String(20), default="tokens", nullable=False)
    usage_source: Mapped[str] = mapped_column(String(20), default="unknown", nullable=False)
    price_version: Mapped[str | None] = mapped_column(String(40))
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(200))
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_task_idempotency"),
        Index("ix_tasks_claim", "status", "scheduled_at"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("task_"))
    task_type: Mapped[str] = mapped_column(String(60), nullable=False)
    operation_id: Mapped[str | None] = mapped_column(String(80))
    account_id: Mapped[str | None] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    channel_id: Mapped[str | None] = mapped_column(String(40))
    plugin_id: Mapped[str | None] = mapped_column(String(80))
    plugin_version: Mapped[str | None] = mapped_column(String(30))
    contract_version: Mapped[str | None] = mapped_column(String(20))
    operation_version: Mapped[str | None] = mapped_column(String(20))
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    # pending|running|succeeded|retry_wait|needs_user_action|needs_confirmation|failed|cancelled
    trigger: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)  # manual|schedule|system
    actor: Mapped[str | None] = mapped_column(String(120))
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    lease_owner: Mapped[str | None] = mapped_column(String(80))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class TaskAttempt(Base):
    __tablename__ = "task_attempts"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("ta_"))
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"
    worker_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    version: Mapped[str] = mapped_column(String(30), nullable=False)
    build_sha: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="idle", nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    processed_tasks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    current_task_id: Mapped[str | None] = mapped_column(String(40))


class RateBucket(Base):
    """Persisted token bucket for RPM/TPM admission control (short transactions only)."""

    __tablename__ = "rate_buckets"
    bucket_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    tokens: Mapped[float] = mapped_column(Float, nullable=False)
    capacity: Mapped[float] = mapped_column(Float, nullable=False)
    refill_per_second: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Schedule(Base):
    __tablename__ = "schedules"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("sch_"))
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    task_type: Mapped[str] = mapped_column(String(60), nullable=False)
    operation_id: Mapped[str | None] = mapped_column(String(80))
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_created", "created_at"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("aud_"))
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(60))
    target_id: Mapped[str | None] = mapped_column(String(80))
    outcome: Mapped[str] = mapped_column(String(20), default="ok", nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class OAuthState(Base):
    __tablename__ = "oauth_states"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("oa_"))
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    admin_session_id: Mapped[str] = mapped_column(String(40), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(40), nullable=False)
    account_name: Mapped[str] = mapped_column(String(120), nullable=False)
    code_verifier: Mapped[str] = mapped_column(String(160), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String(300), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ConfigVersion(Base):
    __tablename__ = "config_versions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("cfg_"))
    entity_type: Mapped[str] = mapped_column(String(60), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    actor: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
