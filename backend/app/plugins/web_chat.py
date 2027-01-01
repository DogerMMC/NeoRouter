"""Web chat simulator plugin: remote-bound conversation sessions over a web-style JSON API.

This adapter targets a simulator upstream (see backend/app/simulator.py) that behaves like an
authorized web chat service: opaque remote session IDs, cookie-bound account sessions, and
whole-message responses. It is the regression vehicle for the browser/session adapter class
until a real authorized web channel is onboarded; it never bypasses authentication or CAPTCHAs.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

from ..config import Settings, get_settings
from ..security import UnsafeURLError, validate_url_syntax
from .base import (
    CAPABILITY_REMOTE_SESSION,
    AccountRef,
    CallResult,
    ChannelPlugin,
    OperationDescriptor,
    RequestContext,
    UpstreamCallError,
)
from .openai_relay import _now_iso, _status_error
from .transport import TransportError, UpstreamTransport, join_url, safe_error_text


class WebChatSimulatorPlugin(ChannelPlugin):
    plugin_id = "webchat-sim"
    version = "1.0.0"
    business_form = "web_chat"
    connection_type = "authorized_http"
    upstream_protocol = "web_text"
    session_policy = "remote_bound"
    description = "Authorized web-chat session adapter (remote-bound sessions, whole-message output)."
    auth_types = ["api_key", "oauth"]
    supports_remote_sessions = True
    # Whole-message upstream: cannot faithfully stream partial deltas or native tool calls.
    static_capabilities = [CAPABILITY_REMOTE_SESSION]
    config_schema = {
        "type": "object",
        "required": ["base_url"],
        "properties": {
            "base_url": {"type": "string", "title": "网页聊天网关 Base URL", "format": "uri"},
            "session_path": {"type": "string", "title": "创建会话路径", "default": "/web/sessions"},
            "message_path": {"type": "string", "title": "发送消息路径", "default": "/web/sessions/{session_ref}/messages"},
            "models_path": {"type": "string", "title": "可用模型路径", "default": "/web/models"},
            "quota_path": {"type": "string", "title": "站点额度路径", "default": "/web/quota"},
        },
    }

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.transport = UpstreamTransport(self.settings)

    async def validate_config(self, channel_config: dict[str, Any]) -> None:
        base_url = str(channel_config.get("base_url") or "").strip()
        if not base_url:
            raise ValueError("base_url is required for webchat-sim channels")
        try:
            validate_url_syntax(base_url)
        except UnsafeURLError as exc:
            raise ValueError(str(exc)) from exc

    def _headers(self, config: dict[str, Any], credentials: dict[str, Any]) -> dict[str, str]:
        token = credentials.get("api_key") or credentials.get("access_token")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if credentials.get("session_cookie"):
            headers["X-Site-Session"] = str(credentials["session_cookie"])
        return headers

    async def list_models(self, account: AccountRef, ctx: RequestContext | None = None) -> list[dict[str, Any]]:
        creds = account.credentials or {}
        config = account.config
        url = join_url(str(config["base_url"]), str(config.get("models_path") or "/web/models"))
        try:
            result = await self.transport.request("GET", url, headers=self._headers(config, creds), timeout=20.0)
        except TransportError as exc:
            raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
        if result.status >= 400:
            raise _status_error(result.status, safe_error_text(result), result.headers)
        data = result.data if isinstance(result.data, dict) else {}
        out = []
        for item in data.get("models") or []:
            if isinstance(item, dict) and item.get("id"):
                caps = set(item.get("capabilities") or self.static_capabilities) & set(self.static_capabilities)
                out.append({"id": str(item["id"]), "display_name": str(item.get("name") or item["id"]), "capabilities": sorted(caps)})
        return out

    async def create_remote_session(self, account: AccountRef, ctx: RequestContext) -> str:
        creds = account.credentials or {}
        config = account.config
        url = join_url(str(config["base_url"]), str(config.get("session_path") or "/web/sessions"))
        try:
            result = await self.transport.request(
                "POST",
                url,
                headers=self._headers(config, creds),
                json_body={"model": ctx.upstream_model, "gateway_session_id": ctx.session_id, "request_ref": ctx.request_id},
                timeout=20.0,
            )
        except TransportError as exc:
            raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
        if result.status >= 400:
            raise _status_error(result.status, safe_error_text(result), result.headers)
        data = result.data if isinstance(result.data, dict) else {}
        ref = data.get("session_ref")
        if not ref:
            raise UpstreamCallError("web upstream did not return a session_ref", sent=True, code="upstream_bad_response")
        return str(ref)

    async def delete_remote_session(self, account: AccountRef, remote_ref: str) -> None:
        creds = account.credentials or {}
        config = account.config
        base = str(config["base_url"])
        session_path = str(config.get("session_path") or "/web/sessions")
        try:
            await self.transport.request("DELETE", join_url(base, f"{session_path}/{quote(remote_ref, safe='')}"), headers=self._headers(config, creds), timeout=15.0)
        except TransportError:
            return None
        return None

    async def chat(self, account: AccountRef, ctx: RequestContext, payload: dict[str, Any]) -> CallResult:
        creds = account.credentials or {}
        config = account.config
        if ctx.stream or payload.get("tools"):
            raise UpstreamCallError("web chat upstream does not support native tool calls", sent=False, code="capability_not_supported")
        if ctx.extra.get("response_format") not in (None, "text"):
            raise UpstreamCallError("web chat upstream does not support structured output", sent=False, code="capability_not_supported")
        remote_ref = ctx.extra.get("remote_session_ref")
        base_url = str(config["base_url"])
        headers = self._headers(config, creds)
        temporary = not remote_ref
        if temporary:
            remote_ref = await self.create_remote_session(account, ctx)
        path = str(config.get("message_path") or "/web/sessions/{session_ref}/messages").replace("{session_ref}", quote(remote_ref, safe=""))
        url = join_url(base_url, path)
        body: dict[str, Any] = {"model": ctx.upstream_model, "messages": _flatten_messages(payload.get("messages") or [])}
        if ctx.session_id:
            body["gateway_session_id"] = ctx.session_id
        try:
            result = await self.transport.request("POST", url, headers=headers, json_body=body, timeout=min(max(ctx.remaining_seconds(), 1), self.settings.gateway_timeout_seconds))
        except TransportError as exc:
            raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True,
                                    outcome="failed_before_send" if not exc.sent else "upstream_error") from exc
        finally:
            if temporary:
                await self.delete_remote_session(account, remote_ref)
        if result.status >= 400:
            raise _status_error(result.status, safe_error_text(result), result.headers)
        data = result.data if isinstance(result.data, dict) else {}
        text = data.get("reply")
        if not isinstance(text, str):
            raise UpstreamCallError("web upstream returned an invalid reply", code="upstream_bad_response")
        usage = data.get("usage")
        out_usage = None
        if isinstance(usage, dict):
            out_usage = {"input_tokens": usage.get("input"), "output_tokens": usage.get("output"), "total_tokens": usage.get("total")}
        completion = {
            "id": f"chatcmpl-{ctx.request_id[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": ctx.public_model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": (out_usage or {}).get("input_tokens"), "completion_tokens": (out_usage or {}).get("output_tokens"), "total_tokens": (out_usage or {}).get("total_tokens")},
        }
        return CallResult(body=completion, usage=out_usage)

    def operations(self) -> list[OperationDescriptor]:
        return [
            OperationDescriptor(
                operation_id="check_auth",
                display_name="检查会话授权",
                description="验证站点会话授权是否仍然有效。",
                scope="account",
                kind="query",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={"type": "object", "properties": {"status": {"type": "string"}}},
                idempotency="read_only",
                verification="direct_result",
                schedule_allowed=True,
            ),
            OperationDescriptor(
                operation_id="list_models",
                display_name="查询可用模型",
                description="读取站点会话当前可用的模型。",
                scope="account",
                kind="query",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={"type": "object", "properties": {"models": {"type": "array"}}},
                idempotency="read_only",
                verification="direct_result",
            ),
            OperationDescriptor(
                operation_id="fetch_quota",
                display_name="同步站点额度",
                description="读取站点账号的额度信息。",
                scope="account",
                kind="query",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={"type": "object", "properties": {"remaining": {"type": "number"}}},
                idempotency="read_only",
                verification="direct_result",
                schedule_allowed=True,
            ),
        ]

    async def execute_operation(
        self,
        operation_id: str,
        account: AccountRef | None,
        channel_config: dict[str, Any],
        params: dict[str, Any],
        *,
        credentials: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if account is None:
            raise ValueError("webchat operations require an account")
        creds = credentials or account.credentials or {}
        config = account.config
        if operation_id in ("check_auth", "check_account"):
            url = join_url(str(config["base_url"]), str(config.get("models_path") or "/web/models"))
            try:
                result = await self.transport.request("GET", url, headers=self._headers(config, creds), timeout=20.0)
            except TransportError as exc:
                raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
            if result.status >= 400:
                raise _status_error(result.status, safe_error_text(result), result.headers)
            data = result.data if isinstance(result.data, dict) else {}
            return {"status": "active", "account": data.get("account"), "checked_at": _now_iso()}
        if operation_id == "list_models":
            models = await self.list_models(account)
            return {"models": models, "count": len(models)}
        if operation_id == "fetch_quota":
            url = join_url(str(config["base_url"]), str(config.get("quota_path") or "/web/quota"))
            try:
                result = await self.transport.request("GET", url, headers=self._headers(config, creds), timeout=20.0)
            except TransportError as exc:
                raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
            if result.status >= 400:
                raise _status_error(result.status, safe_error_text(result), result.headers)
            data = result.data if isinstance(result.data, dict) else {}
            return {"supported": True, "remaining": data.get("remaining"), "quota_total": data.get("total"), "unit": data.get("unit", "messages"), "reset_at": data.get("reset_at"), "collected_at": _now_iso()}
        raise ValueError(f"unknown operation {operation_id!r} for plugin {self.plugin_id}")


def _flatten_messages(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            text = "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        else:
            text = str(content or "")
        out.append({"role": str(message.get("role", "user")), "content": text})
    return out
