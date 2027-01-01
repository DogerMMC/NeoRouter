"""Plugin contract: manifests, call interface, site operations and the runtime registry."""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from ..config import VERSION
from ..db import utcnow

CONTRACT_VERSION = "1.0"
SUPPORTED_CONTRACT_MAJOR = 1

# Canonical capabilities a channel plugin may statically declare.
CAPABILITY_TOOLS = "chat.tools"
CAPABILITY_VISION = "chat.vision"
CAPABILITY_STREAM = "chat.stream"
CAPABILITY_JSON_MODE = "chat.json_mode"
CAPABILITY_USAGE = "usage.tokens"
CAPABILITY_REMOTE_SESSION = "session.remote"

ALL_CAPABILITIES = [
    CAPABILITY_TOOLS,
    CAPABILITY_VISION,
    CAPABILITY_STREAM,
    CAPABILITY_JSON_MODE,
    CAPABILITY_USAGE,
    CAPABILITY_REMOTE_SESSION,
]


class GatewayError(Exception):
    """Stable, OpenAI-compatible error raised anywhere in the gateway."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        error_type: str | None = None,
        retry_after: int | None = None,
        param: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.error_type = error_type or _default_type(status)
        self.retry_after = retry_after
        self.param = param
        self.extra = extra or {}

    def to_openai(self) -> dict[str, Any]:
        return {
            "error": {
                "message": self.message,
                "type": self.error_type,
                "code": self.code,
                "param": self.param,
            }
        }


def _default_type(status: int) -> str:
    if status == 400:
        return "invalid_request_error"
    if status in (401, 403):
        return "authentication_error"
    if status == 404:
        return "not_found_error"
    if status == 409:
        return "conflict_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "api_error"
    return "invalid_request_error"


@dataclass
class AccountRef:
    id: str
    channel_id: str
    plugin_id: str
    name: str
    auth_type: str
    credential_ref: str | None
    config: dict[str, Any]
    capabilities: list[str] = field(default_factory=list)
    entitlement: dict[str, Any] = field(default_factory=dict)
    timezone: str = "UTC"
    remote_session_ref: str | None = None
    credentials: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class RequestContext:
    request_id: str
    deadline_monotonic: float
    cancel_event: asyncio.Event
    public_model: str
    upstream_model: str
    account: AccountRef
    stream: bool
    client_key_id: str | None = None
    attempt_no: int = 1
    session_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_monotonic - time.monotonic())


class UpstreamCallError(Exception):
    """Failure reported by an adapter. `sent` tells the router whether the upstream may have executed."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str = "upstream_error",
        sent: bool = True,
        retryable: bool = False,
        retry_after: int | None = None,
        outcome: str = "upstream_error",
        challenge: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.sent = sent
        self.retryable = retryable
        self.retry_after = retry_after
        self.outcome = outcome
        self.challenge = challenge


@dataclass
class CallResult:
    """A non-streaming result, or a streaming handle returned by `chat`."""

    body: dict[str, Any] | None = None
    stream: AsyncIterator[bytes] | None = None
    usage: dict[str, Any] | None = None
    upstream_status: int = 200
    upstream_cost: float | None = None


@dataclass
class OperationDescriptor:
    operation_id: str
    display_name: str
    description: str
    scope: str  # account|channel
    kind: str  # query|idempotent_mutation|high_impact
    input_schema: dict[str, Any]
    result_schema: dict[str, Any]
    required_permission: str = "operator"
    timeout_seconds: int = 30
    idempotency: str = "read_only"  # read_only|idempotent|upstream_key|unsafe
    verification: str = "direct_result"  # direct_result|query_after|manual
    schedule_allowed: bool = False
    batch_allowed: bool = True
    params_version: str = "1"
    requires_confirmation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "display_name": self.display_name,
            "description": self.description,
            "scope": self.scope,
            "kind": self.kind,
            "input_schema": self.input_schema,
            "result_schema": self.result_schema,
            "required_permission": self.required_permission,
            "timeout_seconds": self.timeout_seconds,
            "idempotency": self.idempotency,
            "verification": self.verification,
            "schedule_allowed": self.schedule_allowed,
            "batch_allowed": self.batch_allowed,
            "params_version": self.params_version,
            "requires_confirmation": self.requires_confirmation,
        }


class ChannelPlugin(ABC):
    """In-process implementation of the OpenAI-compatible call contract plus site operations."""

    plugin_id: str = ""
    version: str = "0.1.0"
    contract_version: str = CONTRACT_VERSION
    business_form: str = "api_relay"  # subscription|api_relay|web_chat
    connection_type: str = "api_key"  # api_key|oauth|sdk|authorized_http|browser
    upstream_protocol: str = "openai"  # openai|native_json|sse|websocket|web_text
    session_policy: str = "stateless"  # stateless|remote_bound
    description: str = ""
    allowed_hosts: list[str] = []
    redirect_policy: str = "same_host_only"
    egress_policy: str = "configured_endpoint"
    challenge_policy: str = "requires_user_action"
    auth_types: list[str] = ["api_key"]
    static_capabilities: list[str] = []
    limits: dict[str, Any] = {}
    config_schema: dict[str, Any] = {}

    # ---- call contract -------------------------------------------------
    @abstractmethod
    async def list_models(self, account: AccountRef, ctx: RequestContext | None = None) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def chat(
        self,
        account: AccountRef,
        ctx: RequestContext,
        payload: dict[str, Any],
    ) -> CallResult:
        ...

    # ---- management contract -------------------------------------------
    def operations(self) -> list[OperationDescriptor]:
        return []

    @abstractmethod
    async def execute_operation(
        self,
        operation_id: str,
        account: AccountRef | None,
        channel_config: dict[str, Any],
        params: dict[str, Any],
        *,
        credentials: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    # ---- optional remote session lifecycle (web-chat style upstreams) ----
    supports_remote_sessions: bool = False

    async def create_remote_session(self, account: AccountRef, ctx: RequestContext) -> str:
        raise UpstreamCallError(
            "plugin does not support remote sessions", sent=False, code="session_not_supported", outcome="failed_before_send"
        )

    async def delete_remote_session(self, account: AccountRef, remote_ref: str) -> None:
        return None

    # ---- validation ----------------------------------------------------
    async def validate_config(self, channel_config: dict[str, Any]) -> None:
        return None

    def manifest(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "version": self.version,
            "contract_version": self.contract_version,
            "description": self.description,
            "business_form": self.business_form,
            "connection_type": self.connection_type,
            "upstream_protocol": self.upstream_protocol,
            "session_policy": self.session_policy,
            "capabilities": list(self.static_capabilities),
            "auth_types": list(self.auth_types),
            "limits": {"max_body_bytes": 2_000_000, **self.limits},
            "allowed_hosts": list(self.allowed_hosts),
            "redirect_policy": self.redirect_policy,
            "egress_policy": self.egress_policy,
            "challenge_policy": self.challenge_policy,
            "operations": [op.to_dict() for op in self.operations()],
            "config_schema": self.config_schema,
        }


class PluginRegistry:
    def __init__(self) -> None:
        self._plugins: dict[str, ChannelPlugin] = {}

    def register(self, plugin: ChannelPlugin) -> None:
        self._plugins[plugin.plugin_id] = plugin

    def get(self, plugin_id: str) -> ChannelPlugin:
        plugin = self._plugins.get(plugin_id)
        if not plugin:
            raise GatewayError(404, "plugin_not_found", f"plugin {plugin_id!r} is not registered")
        return plugin

    def maybe_get(self, plugin_id: str) -> ChannelPlugin | None:
        return self._plugins.get(plugin_id)

    def all(self) -> list[ChannelPlugin]:
        return list(self._plugins.values())

    def manifests(self) -> list[dict[str, Any]]:
        return [plugin.manifest() for plugin in self._plugins.values()]


def contract_major(version: str) -> int | None:
    try:
        return int(str(version).split(".")[0])
    except (ValueError, AttributeError):
        return None


def build_registry(settings=None) -> PluginRegistry:
    from .openai_relay import OpenAIChatRelayPlugin
    from .subscription import SubscriptionPlugin
    from .web_chat import WebChatSimulatorPlugin

    registry = PluginRegistry()
    registry.register(OpenAIChatRelayPlugin(settings))
    registry.register(SubscriptionPlugin(settings))
    registry.register(WebChatSimulatorPlugin(settings))
    return registry


__all__ = [
    "ALL_CAPABILITIES",
    "CAPABILITY_JSON_MODE",
    "CAPABILITY_REMOTE_SESSION",
    "CAPABILITY_STREAM",
    "CAPABILITY_TOOLS",
    "CAPABILITY_USAGE",
    "CAPABILITY_VISION",
    "CONTRACT_VERSION",
    "AccountRef",
    "CallResult",
    "ChannelPlugin",
    "GatewayError",
    "OperationDescriptor",
    "PluginRegistry",
    "RequestContext",
    "SUPPORTED_CONTRACT_MAJOR",
    "UpstreamCallError",
    "VERSION",
    "build_registry",
    "contract_major",
    "utcnow",
]
