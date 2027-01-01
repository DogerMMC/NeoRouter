"""Account references, credential resolution and plugin registry access."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import Account, Channel, PluginRecord
from ..plugins.base import (
    CONTRACT_VERSION,
    SUPPORTED_CONTRACT_MAJOR,
    AccountRef,
    GatewayError,
    PluginRegistry,
    RequestContext,
    contract_major,
)
from ..security import CredentialError, CredentialVault


def to_account_ref(account: Account, channel: Channel, credentials: dict[str, Any] | None = None) -> AccountRef:
    config = dict(channel.config or {})
    entitlement = dict(account.entitlement or {})
    return AccountRef(
        id=account.id,
        channel_id=channel.id,
        plugin_id=channel.plugin_id,
        name=account.name,
        auth_type=account.auth_type,
        credential_ref=account.credential_ref,
        config=config,
        capabilities=list(account.capabilities or []),
        entitlement=entitlement,
        timezone=account.timezone,
        remote_session_ref=None,
        credentials=dict(credentials or {}),
    )


def resolve_credentials(vault: CredentialVault, account: Account) -> dict[str, Any]:
    try:
        return vault.get(account.credential_ref)
    except CredentialError as exc:
        raise GatewayError(503, "account_credential_unavailable", str(exc)) from exc


def account_ref_with_credentials(vault: CredentialVault, account: Account, channel: Channel) -> AccountRef:
    return to_account_ref(account, channel, resolve_credentials(vault, account))


def refresh_plugin_records(session: Session, registry: PluginRegistry) -> list[PluginRecord]:
    """Register manifests into DB and mark incompatible plugins disabled."""
    records: list[PluginRecord] = []
    for plugin in registry.all():
        manifest = plugin.manifest()
        record = session.get(PluginRecord, plugin.plugin_id)
        major = contract_major(plugin.contract_version)
        compatible = major == SUPPORTED_CONTRACT_MAJOR
        if record is None:
            record = PluginRecord(plugin_id=plugin.plugin_id, version=plugin.version, contract_version=plugin.contract_version)
            session.add(record)
        record.version = plugin.version
        record.contract_version = plugin.contract_version
        record.manifest = manifest
        record.ready_at = utcnow()
        record.status = "ready" if compatible else "incompatible"
        if not compatible:
            record.enabled = False
        records.append(record)
    return records


def new_context(
    *,
    request_id: str,
    public_model: str,
    upstream_model: str,
    account: AccountRef,
    stream: bool,
    timeout_seconds: float,
    client_key_id: str | None = None,
    attempt_no: int = 1,
    session_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> RequestContext:
    return RequestContext(
        request_id=request_id,
        deadline_monotonic=time.monotonic() + timeout_seconds,
        cancel_event=asyncio.Event(),
        public_model=public_model,
        upstream_model=upstream_model,
        account=account,
        stream=stream,
        client_key_id=client_key_id,
        attempt_no=attempt_no,
        session_id=session_id,
        extra=extra or {},
    )


def load_active_plugins(session: Session) -> dict[str, PluginRecord]:
    return {r.plugin_id: r for r in session.scalars(select(PluginRecord)).all()}


__all__ = [
    "CONTRACT_VERSION",
    "account_ref_with_credentials",
    "load_active_plugins",
    "new_context",
    "refresh_plugin_records",
    "resolve_credentials",
    "to_account_ref",
]
