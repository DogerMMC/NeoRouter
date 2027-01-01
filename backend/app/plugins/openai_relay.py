"""OpenAI-compatible API relay plugin (real HTTP upstream)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..config import Settings, get_settings
from ..security import UnsafeURLError, validate_url_syntax
from .base import (
    CAPABILITY_JSON_MODE,
    CAPABILITY_STREAM,
    CAPABILITY_TOOLS,
    CAPABILITY_USAGE,
    CAPABILITY_VISION,
    AccountRef,
    CallResult,
    ChannelPlugin,
    OperationDescriptor,
    RequestContext,
    UpstreamCallError,
)
from .transport import TransportError, UpstreamTransport, iter_sse, join_url, safe_error_text

CHALLENGE_MARKERS = ("captcha", "challenge", "verify you are human", "verification required", "mfa required")


def _extract_usage(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    total = usage.get("total_tokens")
    if prompt is None and completion is None and total is None:
        return None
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


def _status_error(status: int, text: str, headers: dict[str, str] | None = None) -> UpstreamCallError:
    headers = headers or {}
    lowered = text.lower()
    challenge = status in (401, 403) and any(marker in lowered for marker in CHALLENGE_MARKERS)
    retry_after = None
    if headers.get("retry-after"):
        try:
            retry_after = max(0, int(float(headers["retry-after"])))
        except ValueError:
            retry_after = None
    if status == 429:
        return UpstreamCallError(
            f"upstream rate limited: {text}"[:400],
            status=429,
            code="upstream_rate_limited",
            sent=True,
            retryable=True,
            retry_after=retry_after or 30,
            outcome="rate_limited",
        )
    if challenge:
        return UpstreamCallError(
            f"upstream requires user action: {text}"[:400],
            status=status,
            code="requires_user_action",
            sent=True,
            retryable=False,
            outcome="auth_failed",
            challenge=True,
        )
    if status in (401, 403):
        return UpstreamCallError(
            f"upstream rejected credentials: {text}"[:400],
            status=status,
            code="upstream_auth_failed",
            sent=True,
            retryable=False,
            outcome="auth_failed",
        )
    if status >= 500:
        return UpstreamCallError(
            f"upstream server error: {text}"[:400],
            status=status,
            code="upstream_unavailable",
            sent=True,
            retryable=True,
            outcome="upstream_error",
        )
    return UpstreamCallError(
        f"upstream rejected request: {text}"[:400],
        status=status,
        code="upstream_bad_request",
        sent=True,
        retryable=False,
        outcome="upstream_error",
    )


class OpenAIChatRelayPlugin(ChannelPlugin):
    plugin_id = "openai-relay"
    version = "1.0.0"
    business_form = "api_relay"
    connection_type = "api_key"
    upstream_protocol = "openai"
    session_policy = "stateless"
    description = "OpenAI-compatible HTTP relay. Supports real API relays and native OpenAI endpoints."
    auth_types = ["api_key", "oauth"]
    static_capabilities = [
        CAPABILITY_STREAM,
        CAPABILITY_TOOLS,
        CAPABILITY_VISION,
        CAPABILITY_JSON_MODE,
        CAPABILITY_USAGE,
    ]
    limits = {"max_body_bytes": 2_000_000, "max_stream_seconds": 300}
    config_schema = {
        "type": "object",
        "required": ["base_url"],
        "properties": {
            "base_url": {"type": "string", "title": "上游 Base URL", "format": "uri"},
            "models_path": {"type": "string", "title": "模型列表路径", "default": "/v1/models"},
            "chat_path": {"type": "string", "title": "对话路径", "default": "/v1/chat/completions"},
            "billing_path": {"type": "string", "title": "额度查询路径", "default": "/dashboard/billing/subscription"},
            "auth_header": {"type": "string", "title": "认证头", "default": "Authorization"},
            "auth_prefix": {"type": "string", "title": "认证前缀", "default": "Bearer "},
        },
    }

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.transport = UpstreamTransport(self.settings)

    async def validate_config(self, channel_config: dict[str, Any]) -> None:
        base_url = str(channel_config.get("base_url") or "").strip()
        if not base_url:
            raise ValueError("base_url is required for openai-relay channels")
        try:
            validate_url_syntax(base_url)
        except UnsafeURLError as exc:
            raise ValueError(str(exc)) from exc

    def _headers(self, config: dict[str, Any], credentials: dict[str, Any] | None) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if credentials and credentials.get("api_key"):
            header = str(config.get("auth_header") or "Authorization")
            prefix = str(config.get("auth_prefix", "Bearer "))
            headers[header] = f"{prefix}{credentials['api_key']}"
        elif credentials and credentials.get("access_token"):
            header = str(config.get("auth_header") or "Authorization")
            prefix = str(config.get("auth_prefix", "Bearer "))
            headers[header] = f"{prefix}{credentials['access_token']}"
        extra = config.get("extra_headers")
        if isinstance(extra, dict):
            for key, value in extra.items():
                if str(key).lower() not in {"host", "content-length"}:
                    headers[str(key)] = str(value)
        return headers

    def _credential(self, account: AccountRef, credentials: dict[str, Any] | None) -> dict[str, Any]:
        if credentials is not None:
            return credentials
        raise UpstreamCallError("account credential is required", sent=False, code="account_not_authorized", outcome="auth_failed")

    async def list_models(self, account: AccountRef, ctx: RequestContext | None = None) -> list[dict[str, Any]]:
        config = account.config
        creds = self._credential(account, account.credentials)
        url = join_url(str(config["base_url"]), str(config.get("models_path") or "/v1/models"))
        try:
            result = await self.transport.request(
                "GET",
                url,
                headers=self._headers(config, creds),
                timeout=20.0,
                allowed_hosts=self.allowed_hosts,
                redirect_policy=self.redirect_policy,
            )
        except TransportError as exc:
            raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
        if result.status >= 400:
            raise _status_error(result.status, safe_error_text(result), result.headers)
        models: list[dict[str, Any]] = []
        data = result.data
        items = data.get("data") if isinstance(data, dict) else data if isinstance(data, list) else []
        for item in items or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            caps = [CAPABILITY_STREAM, CAPABILITY_TOOLS, CAPABILITY_VISION, CAPABILITY_JSON_MODE, CAPABILITY_USAGE]
            models.append({"id": str(item["id"]), "display_name": str(item.get("name") or item["id"]), "capabilities": caps})
        return models

    async def chat(self, account: AccountRef, ctx: RequestContext, payload: dict[str, Any]) -> CallResult:
        config = account.config
        creds = self._credential(account, account.credentials)
        url = join_url(str(config["base_url"]), str(config.get("chat_path") or "/v1/chat/completions"))
        body = dict(payload)
        body["model"] = ctx.upstream_model
        headers = self._headers(config, creds)
        if ctx.stream:
            headers["Accept"] = "text/event-stream"
        timeout = min(max(ctx.remaining_seconds(), 1.0), self.settings.gateway_timeout_seconds)
        if ctx.stream:
            return await self._chat_stream(url, body, headers, ctx, timeout)
        try:
            result = await self.transport.request(
                "POST",
                url,
                headers=headers,
                json_body=body,
                timeout=timeout,
                allowed_hosts=self.allowed_hosts,
                redirect_policy=self.redirect_policy,
            )
        except TransportError as exc:
            raise UpstreamCallError(
                exc.message,
                sent=exc.sent,
                code="upstream_timeout" if exc.timeout else "upstream_unreachable",
                retryable=True,
                outcome="failed_before_send" if not exc.sent else "upstream_error",
            ) from exc
        if result.status >= 400:
            raise _status_error(result.status, safe_error_text(result), result.headers)
        data = result.data
        if not isinstance(data, dict):
            raise UpstreamCallError("upstream returned a non-JSON response", sent=True, code="upstream_bad_response")
        if "model" in data:
            data["model"] = ctx.public_model
        usage = _extract_usage(data)
        return CallResult(body=data, usage=usage, upstream_status=result.status)

    async def _chat_stream(
        self,
        url: str,
        body: dict[str, Any],
        headers: dict[str, str],
        ctx: RequestContext,
        timeout: float,
    ) -> CallResult:
        try:
            client, response = await self.transport.open_stream(
                "POST",
                url,
                headers=headers,
                json_body=body,
                timeout=timeout,
                allowed_hosts=self.allowed_hosts,
                redirect_policy=self.redirect_policy,
            )
        except TransportError as exc:
            raise UpstreamCallError(
                exc.message,
                sent=exc.sent,
                code="upstream_timeout" if exc.timeout else "upstream_unreachable",
                retryable=True,
                outcome="failed_before_send" if not exc.sent else "upstream_error",
            ) from exc
        if response.status_code >= 400:
            try:
                raw = await response.aread()
            finally:
                await response.aclose()
                await client.aclose()
            from .transport import parse_json

            text = safe_error_text(
                type("R", (), {"data": parse_json(raw), "raw": raw, "status": response.status_code})()
            )
            raise _status_error(response.status_code, text, {k.lower(): v for k, v in response.headers.items()})

        async def generator() -> AsyncIterator[bytes]:
            ended = False
            try:
                async for _event, data in iter_sse(response):
                    if data.strip() == "[DONE]":
                        ended = True
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    if "error" in chunk:
                        raise UpstreamCallError("upstream stream error", code="upstream_stream_interrupted", outcome="stream_interrupted")
                    if not isinstance(chunk.get("choices"), list):
                        continue
                    chunk["model"] = ctx.public_model
                    if usage := _extract_usage(chunk):
                        ctx.extra["usage"] = usage
                        ctx.extra["usage_source"] = "upstream"
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
                if not ended:
                    raise UpstreamCallError("upstream closed without [DONE]", code="upstream_stream_interrupted", outcome="stream_interrupted")
                yield b"data: [DONE]\n\n"
            except (TransportError, httpx.TransportError, httpx.StreamError) as exc:
                raise UpstreamCallError(
                    "upstream stream interrupted",
                    sent=True,
                    code="upstream_stream_interrupted",
                    retryable=False,
                    outcome="stream_interrupted",
                ) from exc
            finally:
                await response.aclose()
                await client.aclose()

        return CallResult(stream=generator())

    def operations(self) -> list[OperationDescriptor]:
        return [
            OperationDescriptor(
                operation_id="check_account",
                display_name="检查账号状态",
                description="验证上游 API 凭据并返回授权健康状态。",
                scope="account",
                kind="query",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={"type": "object", "properties": {"status": {"type": "string"}}},
                idempotency="read_only",
                verification="direct_result",
            ),
            OperationDescriptor(
                operation_id="list_models",
                display_name="同步模型",
                description="拉取上游模型列表及可用能力。",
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
                display_name="查询额度",
                description="查询上游账户的余额或订阅额度（如站点提供）。",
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
            raise ValueError("account-scoped operation requires an account")
        config = account.config
        creds = credentials or account.credentials or {}
        headers = self._headers(config, creds)
        if operation_id == "check_account":
            models = await self.list_models(account)
            return {"status": "active", "model_count": len(models), "checked_at": _now_iso()}
        if operation_id == "list_models":
            models = await self.list_models(account)
            return {"models": models, "count": len(models)}
        if operation_id == "fetch_quota":
            url = join_url(str(config["base_url"]), str(config.get("billing_path") or "/dashboard/billing/subscription"))
            try:
                result = await self.transport.request(
                    "GET", url, headers=headers, timeout=20.0, allowed_hosts=self.allowed_hosts
                )
            except TransportError as exc:
                raise UpstreamCallError(exc.message, sent=exc.sent, code="upstream_unreachable", retryable=True) from exc
            if result.status in (404, 405):
                return {"supported": False, "note": "上游未提供额度查询接口", "collected_at": _now_iso()}
            if result.status >= 400:
                raise _status_error(result.status, safe_error_text(result), result.headers)
            data = result.data if isinstance(result.data, dict) else {}
            remaining = data.get("remaining")
            total = data.get("hard_limit_usd", data.get("total", data.get("limit")))
            if remaining is None and isinstance(data.get("balance"), (int, float)):
                remaining = data["balance"]
            reset_at = data.get("reset_at") or data.get("access_until")
            return {
                "supported": True,
                "remaining": remaining,
                "quota_total": total,
                "unit": "usd" if total is not None else "unknown",
                "currency": "USD",
                "reset_at": reset_at,
                "raw": {k: v for k, v in data.items() if k not in {"token", "key"}},
                "collected_at": _now_iso(),
            }
        raise ValueError(f"unknown operation {operation_id!r} for plugin {self.plugin_id}")


def _now_iso() -> str:
    from ..db import utcnow

    return utcnow().isoformat() + "Z"

