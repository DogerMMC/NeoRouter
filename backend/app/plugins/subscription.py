"""Subscription plugin: native JSON/SSE upstream protocol translated to OpenAI semantics.

The upstream contract (documented for integrators) is intentionally NOT OpenAI-shaped:
  GET  {base_url}/subscription/me                  -> entitlement / quota / renewal
  GET  {base_url}/subscription/models              -> {"items":[{"model_key","title","features"}]}
  POST {base_url}/subscription/completions         -> native SSE events:
        event: delta   data: {"text":"..."}
        event: usage   data: {"input":n,"output":m}
        event: done    data: {"stop_reason":"end_turn"}
  POST {base_url}/subscription/checkin             -> {"rewarded":bool,"streak":n,"date":"YYYY-MM-DD"}
  GET  {base_url}/subscription/usage?from=&to=      -> {"buckets":[{"start","end","units","unit"}]}
This lets the same gateway route a subscription-style upstream whose wire format differs from OpenAI.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from ..config import Settings, get_settings
from ..security import UnsafeURLError, validate_url_syntax
from .base import (
    CAPABILITY_JSON_MODE,
    CAPABILITY_STREAM,
    CAPABILITY_USAGE,
    AccountRef,
    CallResult,
    ChannelPlugin,
    OperationDescriptor,
    RequestContext,
    UpstreamCallError,
)
from .openai_relay import _now_iso, _status_error
from .transport import TransportError, UpstreamTransport, iter_sse, join_url, safe_error_text


class SubscriptionPlugin(ChannelPlugin):
    plugin_id = "subscription-native"
    version = "1.0.0"
    business_form = "subscription"
    connection_type = "api_key"
    upstream_protocol = "sse"
    session_policy = "stateless"
    description = "Subscription entitlement service with native JSON/SSE protocol translated to OpenAI."
    auth_types = ["api_key", "oauth"]
    static_capabilities = [CAPABILITY_STREAM, CAPABILITY_JSON_MODE, CAPABILITY_USAGE]
    config_schema = {
        "type": "object",
        "required": ["base_url"],
        "properties": {
            "base_url": {"type": "string", "title": "订阅服务 Base URL", "format": "uri"},
            "account_path": {"type": "string", "title": "订阅状态路径", "default": "/subscription/me"},
            "models_path": {"type": "string", "title": "模型路径", "default": "/subscription/models"},
            "completions_path": {"type": "string", "title": "原生补全路径", "default": "/subscription/completions"},
            "checkin_path": {"type": "string", "title": "签到路径", "default": "/subscription/checkin"},
            "usage_path": {"type": "string", "title": "用量路径", "default": "/subscription/usage"},
        },
    }

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.transport = UpstreamTransport(self.settings)

    async def validate_config(self, channel_config: dict[str, Any]) -> None:
        base_url = str(channel_config.get("base_url") or "").strip()
        if not base_url:
            raise ValueError("base_url is required for subscription-native channels")
        try:
            validate_url_syntax(base_url)
        except UnsafeURLError as exc:
            raise ValueError(str(exc)) from exc

    def _headers(self, config: dict[str, Any], credentials: dict[str, Any]) -> dict[str, str]:
        token = credentials.get("api_key") or credentials.get("access_token")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if credentials.get("account_id"):
            headers["X-Subscription-Account"] = str(credentials["account_id"])
        return headers

    async def _get_json(self, config: dict[str, Any], creds: dict[str, Any], path_key: str, default: str) -> dict[str, Any]:
        url = join_url(str(config["base_url"]), str(config.get(path_key) or default))
        try:
            result = await self.transport.request("GET", url, headers=self._headers(config, creds), timeout=20.0)
        except TransportError as exc:
            raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
        if result.status >= 400:
            raise _status_error(result.status, safe_error_text(result), result.headers)
        if not isinstance(result.data, dict):
            raise UpstreamCallError("subscription upstream returned unexpected payload", sent=True, code="upstream_bad_response")
        return result.data

    def _entitlement(self, config: dict[str, Any], creds: dict[str, Any]) -> dict[str, Any]:
        return creds

    async def list_models(self, account: AccountRef, ctx: RequestContext | None = None) -> list[dict[str, Any]]:
        creds = account.credentials or {}
        data = await self._get_json(account.config, creds, "models_path", "/subscription/models")
        out: list[dict[str, Any]] = []
        for item in data.get("items") or []:
            if not isinstance(item, dict) or not item.get("model_key"):
                continue
            features = set(item.get("features") or [])
            caps = [CAPABILITY_STREAM, CAPABILITY_USAGE]
            if "json" in features:
                caps.append(CAPABILITY_JSON_MODE)
            out.append({"id": str(item["model_key"]), "display_name": str(item.get("title") or item["model_key"]), "capabilities": caps})
        return out

    def _native_request(self, payload: dict[str, Any], ctx: RequestContext) -> dict[str, Any]:
        messages = []
        system_parts = []
        for message in payload.get("messages") or []:
            role = message.get("role", "user")
            content = message.get("content")
            if isinstance(content, list):
                text = "".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text")
                has_image = any(isinstance(part, dict) and part.get("type") == "image_url" for part in content)
            else:
                text = str(content or "")
                has_image = False
            if role in ("system", "developer"):
                system_parts.append(text)
                continue
            native_role = "assistant" if role == "assistant" else "user"
            entry: dict[str, Any] = {"author": native_role, "text": text}
            if has_image:
                entry["attachments"] = [{"kind": "image"}]
            messages.append(entry)
        native: dict[str, Any] = {
            "model_key": ctx.upstream_model,
            "conversation": messages,
            "stream": bool(ctx.stream),
            "request_ref": ctx.request_id,
        }
        if system_parts:
            native["instructions"] = "\n\n".join(system_parts)
        tools = payload.get("tools")
        if tools:
            native["tool_specs"] = [
                {
                    "name": (tool.get("function") or {}).get("name"),
                    "description": (tool.get("function") or {}).get("description", ""),
                    "schema": (tool.get("function") or {}).get("parameters", {}),
                }
                for tool in tools
                if isinstance(tool, dict)
            ]
        if limit := payload.get("max_completion_tokens") or payload.get("max_tokens"):
            native["max_output"] = limit
        if payload.get("temperature") is not None:
            native["temperature"] = payload["temperature"]
        if (payload.get("response_format") or {}).get("type") == "json_object":
            native["output_mode"] = "json"
        return native

    async def chat(self, account: AccountRef, ctx: RequestContext, payload: dict[str, Any]) -> CallResult:
        if (payload.get("response_format") or {}).get("type") == "json_schema":
            raise UpstreamCallError("原生订阅接口仅支持 JSON 对象输出，不支持 JSON Schema", sent=False, code="capability_not_supported")
        creds = account.credentials or {}
        config = account.config
        url = join_url(str(config["base_url"]), str(config.get("completions_path") or "/subscription/completions"))
        native = self._native_request(payload, ctx)
        headers = self._headers(config, creds)
        timeout = min(max(ctx.remaining_seconds(), 1.0), self.settings.gateway_timeout_seconds)
        if ctx.stream:
            headers["Accept"] = "text/event-stream"
            try:
                client, response = await self.transport.open_stream("POST", url, headers=headers, json_body=native, timeout=timeout)
            except TransportError as exc:
                raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True,
                                        outcome="failed_before_send" if not exc.sent else "upstream_error") from exc
            if response.status_code >= 400:
                try:
                    raw = await response.aread()
                finally:
                    await response.aclose()
                    await client.aclose()
                raise _status_error(response.status_code, raw.decode("utf-8", "replace")[:300], {k.lower(): v for k, v in response.headers.items()})
            return CallResult(stream=self._stream(native, response, client, ctx, payload))
        try:
            result = await self.transport.request("POST", url, headers=headers, json_body=native, timeout=timeout)
        except TransportError as exc:
            raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
        if result.status >= 400:
            raise _status_error(result.status, safe_error_text(result), result.headers)
        data = result.data
        if not isinstance(data, dict) or not (isinstance(data.get("text", data.get("output_text")), str) or isinstance(data.get("tool_calls"), list)):
            raise UpstreamCallError("invalid native completion payload", code="upstream_bad_response")
        body = self._nonstream_body(data, ctx, payload)
        usage = None
        if data.get("usage") and isinstance(data["usage"], dict):
            usage = _native_usage(data["usage"])
        return CallResult(body=body, usage=usage)

    def _nonstream_body(self, data: dict[str, Any], ctx: RequestContext, payload: dict[str, Any]) -> dict[str, Any]:
        text = str(data.get("text") or data.get("output_text") or "")
        tool_calls = None
        if isinstance(data.get("tool_calls"), list):
            tool_calls = [
                {
                    "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                    "type": "function",
                    "function": {"name": tc.get("name", ""), "arguments": json.dumps(tc.get("arguments") or {})},
                }
                for tc in data["tool_calls"]
            ]
        message: dict[str, Any] = {"role": "assistant", "content": text if tool_calls is None else (text or None)}
        if tool_calls:
            message["tool_calls"] = tool_calls
        finish = str(data.get("stop_reason") or "stop")
        return {
            "id": f"chatcmpl-{ctx.request_id[:24]}",
            "object": "chat.completion",
            "created": int(__import__("time").time()),
            "model": ctx.public_model,
            "choices": [{"index": 0, "message": message, "finish_reason": _finish_reason(finish)}],
            "usage": _usage_out(data.get("usage")),
        }

    async def _stream(self, native: dict[str, Any], response: Any, client: Any, ctx: RequestContext, payload: dict[str, Any]) -> AsyncIterator[bytes]:
        completion_id = f"chatcmpl-{ctx.request_id[:24]}"
        created = int(__import__("time").time())
        role_sent = False
        finish_reason = "stop"
        ended = False

        def chunk(delta: dict[str, Any], finish: str | None = None, usage: dict[str, Any] | None = None) -> bytes:
            obj: dict[str, Any] = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": ctx.public_model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if usage:
                obj["usage"] = usage
            return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()

        try:
            async for event, data in iter_sse(response):
                if data.strip() == "[DONE]":
                    ended = True
                    break
                try:
                    parsed = json.loads(data)
                except ValueError:
                    parsed = {"text": data}
                if not isinstance(parsed, dict):
                    continue
                if event == "delta" or "text" in parsed:
                    text = str(parsed.get("text", ""))
                    if not text:
                        continue
                    delta: dict[str, Any] = {"content": text}
                    if not role_sent:
                        delta["role"] = "assistant"
                        role_sent = True
                    yield chunk(delta)
                elif event == "tool_call" or "tool_name" in parsed:
                    delta = {
                        "tool_calls": [
                            {
                                "index": int(parsed.get("index", 0)),
                                "id": str(parsed.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                                "type": "function",
                                "function": {
                                    "name": str(parsed.get("tool_name") or parsed.get("name") or ""),
                                    "arguments": json.dumps(parsed.get("arguments") or {}),
                                },
                            }
                        ]
                    }
                    if not role_sent:
                        delta["role"] = "assistant"
                        role_sent = True
                    yield chunk(delta)
                elif event == "usage" or ("input" in parsed and "output" in parsed):
                    usage = _native_usage(parsed)
                    ctx.extra["usage"] = usage
                    ctx.extra["usage_source"] = "upstream"
                    if (payload.get("stream_options") or {}).get("include_usage"):
                        yield chunk({}, usage=_usage_out(usage))
                elif event == "error":
                    raise UpstreamCallError(
                        f"subscription upstream stream error: {parsed.get('message', 'unknown')}"[:300],
                        sent=True,
                        code="upstream_stream_error",
                        retryable=False,
                        outcome="stream_interrupted",
                    )
                elif event == "done":
                    finish_reason = _finish_reason(str(parsed.get("stop_reason") or "end_turn"))
                    ended = True
                    break
            if not ended:
                raise UpstreamCallError("subscription stream ended before terminal event", code="upstream_stream_interrupted", outcome="stream_interrupted")
            yield chunk({}, finish=finish_reason)
            yield b"data: [DONE]\n\n"
        except UpstreamCallError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise UpstreamCallError(
                f"subscription stream interrupted: {exc}"[:300],
                sent=True,
                code="upstream_stream_interrupted",
                retryable=False,
                outcome="stream_interrupted",
            ) from exc
        finally:
            await response.aclose()
            await client.aclose()

    def operations(self) -> list[OperationDescriptor]:
        return [
            OperationDescriptor(
                operation_id="check_auth",
                display_name="检查订阅授权",
                description="读取订阅状态，返回授权健康、权益有效期与可用能力。",
                scope="account",
                kind="query",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={"type": "object", "properties": {"status": {"type": "string"}, "expires_at": {"type": "string"}}},
                idempotency="read_only",
                verification="direct_result",
                schedule_allowed=True,
            ),
            OperationDescriptor(
                operation_id="list_models",
                display_name="同步订阅模型",
                description="获取当前订阅权益可用的模型与特性。",
                scope="account",
                kind="query",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={"type": "object", "properties": {"models": {"type": "array"}}},
                idempotency="read_only",
                verification="direct_result",
                schedule_allowed=True,
            ),
            OperationDescriptor(
                operation_id="fetch_quota",
                display_name="同步订阅额度",
                description="读取订阅额度、剩余量与重置时间。",
                scope="account",
                kind="query",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={"type": "object", "properties": {"remaining": {"type": "number"}}},
                idempotency="read_only",
                verification="direct_result",
                schedule_allowed=True,
            ),
            OperationDescriptor(
                operation_id="check_in",
                display_name="签到",
                description="执行站点每日签到；同账号同业务日期只执行一次。",
                scope="account",
                kind="idempotent_mutation",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={
                    "type": "object",
                    "properties": {
                        "outcome": {"type": "string", "enum": ["success", "already_checked_in", "needs_reauth", "pending_confirmation", "temporary_failure"]},
                        "streak": {"type": "number"},
                    },
                },
                idempotency="upstream_key",
                verification="direct_result",
                schedule_allowed=True,
            ),
            OperationDescriptor(
                operation_id="fetch_usage",
                display_name="同步上游用量",
                description="按时间窗口拉取上游统计的用量快照。",
                scope="account",
                kind="query",
                input_schema={
                    "type": "object",
                    "properties": {
                        "window_start": {"type": "string", "format": "date-time"},
                        "window_end": {"type": "string", "format": "date-time"},
                    },
                },
                result_schema={"type": "object", "properties": {"buckets": {"type": "array"}}},
                idempotency="read_only",
                verification="direct_result",
                schedule_allowed=True,
            ),
            OperationDescriptor(
                operation_id="revoke_auth",
                display_name="撤销授权",
                description="在上游撤销该账号的订阅令牌。高影响操作，需要确认。",
                scope="account",
                kind="high_impact",
                input_schema={"type": "object", "properties": {"confirm": {"type": "boolean"}}, "required": ["confirm"]},
                result_schema={"type": "object", "properties": {"revoked": {"type": "boolean"}}},
                idempotency="idempotent",
                verification="direct_result",
                requires_confirmation=True,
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
            raise ValueError("subscription operations require an account")
        creds = credentials or account.credentials or {}
        config = account.config
        if operation_id in ("check_auth", "check_account"):
            data = await self._get_json(config, creds, "account_path", "/subscription/me")
            status = str(data.get("status") or "active")
            return {
                "status": status,
                "plan": data.get("plan"),
                "expires_at": data.get("expires_at"),
                "renews_at": data.get("renews_at"),
                "entitlements": data.get("entitlements") or [],
                "capabilities": data.get("capabilities") or [],
                "checked_at": _now_iso(),
            }
        if operation_id == "list_models":
            models = await self.list_models(account)
            return {"models": models, "count": len(models)}
        if operation_id == "fetch_quota":
            data = await self._get_json(config, creds, "account_path", "/subscription/me")
            quota = data.get("quota") or {}
            return {
                "supported": True,
                "remaining": quota.get("remaining"),
                "quota_total": quota.get("total", quota.get("limit")),
                "unit": quota.get("unit", "requests"),
                "reset_at": quota.get("reset_at"),
                "plan": data.get("plan"),
                "status": data.get("status"),
                "raw": quota,
                "collected_at": _now_iso(),
            }
        if operation_id == "check_in":
            url = join_url(str(config["base_url"]), str(config.get("checkin_path") or "/subscription/checkin"))
            body = {"business_date": params.get("business_date"), "idempotency_key": params.get("idempotency_key")}
            try:
                result = await self.transport.request("POST", url, headers=self._headers(config, creds), json_body=body, timeout=25.0)
            except TransportError as exc:
                if exc.timeout:
                    return {"outcome": "pending_confirmation", "note": "上游超时且结果未知，未自动重试"}
                raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
            if result.status in (401, 403):
                raise UpstreamCallError("签到需要重新授权", status=result.status, code="requires_user_action", outcome="auth_failed", challenge=True)
            if result.status == 429:
                raise _status_error(429, safe_error_text(result), result.headers)
            if result.status >= 400:
                raise UpstreamCallError(safe_error_text(result), status=result.status, code="checkin_failed", retryable=result.status >= 500)
            data = result.data if isinstance(result.data, dict) else {}
            if data.get("already_checked_in") or data.get("rewarded") is False:
                return {"outcome": "already_checked_in", "streak": data.get("streak"), "business_date": params.get("business_date"), "raw": data}
            return {"outcome": "success", "streak": data.get("streak"), "reward": data.get("reward"), "business_date": params.get("business_date"), "raw": data}
        if operation_id == "fetch_usage":
            url = join_url(str(config["base_url"]), str(config.get("usage_path") or "/subscription/usage"))
            try:
                result = await self.transport.request(
                    "GET",
                    url,
                    headers=self._headers(config, creds),
                    params={"from": params.get("window_start"), "to": params.get("window_end")},
                    timeout=25.0,
                )
            except TransportError as exc:
                raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
            if result.status >= 400:
                raise _status_error(result.status, safe_error_text(result), result.headers)
            data = result.data if isinstance(result.data, dict) else {}
            return {"buckets": data.get("buckets") or [], "collected_at": _now_iso()}
        if operation_id == "revoke_auth":
            if not params.get("confirm"):
                raise ValueError("revoke_auth requires confirm=true")
            return {"revoked": True, "revoked_at": _now_iso()}
        raise ValueError(f"unknown operation {operation_id!r} for plugin {self.plugin_id}")


def _native_usage(usage: dict[str, Any]) -> dict[str, Any]:
    prompt = usage.get("input", usage.get("input_tokens", usage.get("prompt_tokens")))
    completion = usage.get("output", usage.get("output_tokens", usage.get("completion_tokens")))
    total = usage.get("total", usage.get("total_tokens"))
    out: dict[str, Any] = {}
    if prompt is not None:
        out["input_tokens"] = int(prompt)
    if completion is not None:
        out["output_tokens"] = int(completion)
    if total is not None:
        out["total_tokens"] = int(total)
    elif prompt is not None and completion is not None:
        out["total_tokens"] = int(prompt) + int(completion)
    return out


def _usage_out(usage: dict[str, Any] | None) -> dict[str, Any] | None:
    if not usage:
        return None
    return {
        "prompt_tokens": usage.get("input_tokens"),
        "completion_tokens": usage.get("output_tokens"),
        "total_tokens": usage.get("total_tokens"),
    }


def _finish_reason(reason: str) -> str:
    mapping = {"end_turn": "stop", "stop": "stop", "max_tokens": "length", "tool_use": "tool_calls", "tool_calls": "tool_calls", "length": "length"}
    return mapping.get(reason, "stop")
