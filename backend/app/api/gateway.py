"""OpenAI-compatible data-plane endpoints."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from anyio import CancelScope, create_task_group
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select

from ..container import AppContainer
from ..db import lock_admission, utcnow
from ..models import GatewayKey, ModelRoute, RequestRecord, RouteAttempt, SiteSession
from ..plugins.base import (
    CAPABILITY_JSON_MODE,
    CAPABILITY_STREAM,
    CAPABILITY_TOOLS,
    CAPABILITY_VISION,
    GatewayError,
)
from ..services.admission import admit_request, authenticate_gateway_key, client_ip_from, ip_allowed
from ..services.routing import build_candidate_plan, effective_capabilities, execute_with_failover, finalize_failure, finalize_success

router = APIRouter(prefix="/v1", tags=["openai"])


class GatewayStream(StreamingResponse):
    async def __call__(self, scope, receive, send):
        # Also cancel while waiting on a silent upstream, not just on send errors.
        async with create_task_group() as group:
            async def watch_disconnect():
                await self.listen_for_disconnect(receive)
                group.cancel_scope.cancel()

            group.start_soon(watch_disconnect)
            try:
                await self.stream_response(send)
            finally:
                group.cancel_scope.cancel()

    async def stream_response(self, send):
        # A failed ASGI send can leave the generator suspended at yield.
        try:
            await super().stream_response(send)
        finally:
            with CancelScope(shield=True):
                await self.body_iterator.aclose()


def _error_response(exc: GatewayError) -> JSONResponse:
    headers = {}
    if exc.retry_after is not None:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse(exc.to_openai(), status_code=exc.status, headers=headers)


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key") or ""


def _required_capabilities(payload: dict[str, Any]) -> set[str]:
    required = {CAPABILITY_STREAM} if payload.get("stream") else set()
    if payload.get("tools") or payload.get("functions"):
        required.add(CAPABILITY_TOOLS)
    for message in payload.get("messages") or []:
        if message.get("tool_calls") or message.get("role") == "tool":
            required.add(CAPABILITY_TOOLS)
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            for part in message["content"]:
                if isinstance(part, dict) and part.get("type") in ("image_url", "input_image"):
                    required.add(CAPABILITY_VISION)
    if (payload.get("response_format") or {}).get("type") in ("json_object", "json_schema"):
        required.add(CAPABILITY_JSON_MODE)
    return required


def _validate_chat_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise GatewayError(400, "invalid_request", "请求体必须是 JSON 对象")
    if not isinstance(payload.get("model"), str) or not 0 < len(payload["model"]) <= 160:
        raise GatewayError(400, "missing_model", "缺少 model 字段", param="model")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise GatewayError(400, "invalid_messages", "messages 必须是非空数组", param="messages")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("system", "developer", "user", "assistant", "tool"):
            raise GatewayError(400, "invalid_messages", "messages 中存在无效的消息角色", param="messages")
        if message.get("tool_calls") is not None and not isinstance(message["tool_calls"], list):
            raise GatewayError(400, "invalid_messages", "tool_calls 必须是数组", param="messages")
    for field, expected in (("response_format", dict), ("neorouter_session", dict), ("tools", list), ("functions", list)):
        if payload.get(field) is not None and not isinstance(payload[field], expected):
            raise GatewayError(400, "invalid_parameter", f"无效参数：{field}", param=field)
    for numeric in ("temperature", "top_p"):
        if numeric in payload and payload[numeric] is not None:
            try:
                value = float(payload[numeric])
            except (TypeError, ValueError) as exc:
                raise GatewayError(400, "invalid_parameter", f"{numeric} 必须是数字", param=numeric) from exc
            if numeric == "temperature" and not (0 <= value <= 2):
                raise GatewayError(400, "invalid_parameter", "temperature 必须在 0 到 2 之间", param="temperature")
            if numeric == "top_p" and not (0 <= value <= 1):
                raise GatewayError(400, "invalid_parameter", "top_p 必须在 0 到 1 之间", param="top_p")
    for integer in ("max_tokens", "max_completion_tokens", "n"):
        if integer in payload and payload[integer] is not None:
            if type(payload[integer]) is not int or payload[integer] <= 0:
                raise GatewayError(400, "invalid_parameter", f"{integer} 必须是正整数", param=integer)
    if payload.get("n", 1) != 1:
        raise GatewayError(400, "unsupported_parameter", "首版仅支持 n=1", param="n")
    if "stream" in payload and not isinstance(payload["stream"], bool):
        raise GatewayError(400, "invalid_parameter", "stream 必须是布尔值", param="stream")
    if payload.get("stream_options"):
        opts = payload["stream_options"]
        if not isinstance(opts, dict) or any(k != "include_usage" for k in opts):
            raise GatewayError(400, "unsupported_parameter", "仅支持 stream_options.include_usage", param="stream_options")
    return payload


@router.get("/models")
async def list_models(request: Request):
    container: AppContainer = request.app.state.container
    key = authenticate_gateway_key_with_session(request, container)
    if not ip_allowed(_client_ip(request, container), key.allowed_ips):
        raise GatewayError(403, "ip_not_allowed", "来源 IP 不在该 Key 的允许列表中")
    with container.session_factory() as session:
        public_models = list(session.scalars(select(ModelRoute.public_model).where(ModelRoute.enabled.is_(True)).distinct()).all())
        data = []
        for public_model in sorted(set(public_models)):
            if not _key_allows(key, public_model):
                continue
            plan = build_candidate_plan(session, public_model, registry=container.registry, gateway_key_id=key.id)
            eligible = [c for c in plan.candidates if c.eligible]
            if not eligible:
                continue
            caps: set[str] = set()
            for cand in eligible:
                caps.update(effective_capabilities(container.registry, cand))
            data.append({"id": public_model, "object": "model", "created": 0, "owned_by": "neorouter", "capabilities": sorted(caps)})
        return {"object": "list", "data": data}


def _key_allows(key: GatewayKey, public_model: str) -> bool:
    return key.allowed_models is None or public_model in key.allowed_models


def authenticate_gateway_key_with_session(request: Request, container: AppContainer) -> GatewayKey:
    with container.session_factory() as session:
        return authenticate_gateway_key(session, _bearer(request))


def _client_ip(request: Request, container: AppContainer) -> str:
    return client_ip_from(dict(request.headers), request.client.host if request.client else None, container.settings.trust_proxy_headers)


@router.post("/chat/completions")
async def chat_completions(request: Request):
    container: AppContainer = request.app.state.container
    settings = container.settings
    raw_body = bytearray()
    async for chunk in request.stream():
        if len(raw_body) + len(chunk) > settings.max_body_bytes:
            return _error_response(GatewayError(413, "request_too_large", f"请求体超过上限 {settings.max_body_bytes} 字节"))
        raw_body.extend(chunk)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return _error_response(GatewayError(400, "invalid_json", "请求体不是合法的 JSON"))
    request_id = request.headers.get("x-request-id") or f"req_{uuid.uuid4().hex}"
    if len(request_id) > 48 or not request_id.isascii() or any(not (c.isalnum() or c in "-_.:") for c in request_id):
        return _error_response(GatewayError(400, "invalid_request_id", "X-Request-ID 过长"))
    client_ip = _client_ip(request, container)
    try:
        payload = _validate_chat_payload(payload)
        public_model = payload["model"]
        with container.session_factory() as session:
            lock_admission(session)
            key = authenticate_gateway_key(session, _bearer(request))
            admission = admit_request(session, key, payload, client_ip=client_ip, public_model=public_model, request_id=request_id)
            if not admission.is_new_request and admission.existing is not None:
                existing = admission.existing
                if existing.status == "success":
                    return _error_response(GatewayError(409, "request_already_completed", "该请求已完成；网关不存储正文，不能重放响应"))
                return _error_response(GatewayError(409, "request_in_progress", "相同 request_id 的请求正在处理中"))
            key_id = key.id
            reserved_tokens = admission.reserved_tokens
            session.commit()
    except GatewayError as exc:
        return _error_response(exc)

    session_extension = payload.pop("neorouter_session", None) if isinstance(payload.get("neorouter_session"), dict) else None
    try:
        async def wait_for_disconnect() -> None:
            while (await request.receive())["type"] != "http.disconnect":
                pass

        call = asyncio.create_task(_execute_chat(container, request, request_id=request_id, public_model=public_model, payload=payload, key_id=key_id, reserved_tokens=reserved_tokens, session_extension=session_extension))
        disconnect = asyncio.create_task(wait_for_disconnect())
        try:
            done, _ = await asyncio.wait({call, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if call in done:
                return await call
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            with container.session_factory() as session:
                finalize_failure(session, request_id=request_id, gateway_key_id=key_id, reserved_tokens=reserved_tokens, status="cancelled", error_code="client_cancelled", error_message=None, http_status=499)
                session.commit()
            return _error_response(GatewayError(499, "client_cancelled", "客户端已断开"))
        finally:
            for task in (call, disconnect):
                if not task.done():
                    task.cancel()
            await asyncio.gather(call, disconnect, return_exceptions=True)
    except GatewayError as exc:
        with container.session_factory() as session:
            status = "unknown" if exc.extra.get("execution_unknown") else "rejected" if exc.status < 500 else "failed"
            finalize_failure(session, request_id=request_id, gateway_key_id=key_id, reserved_tokens=reserved_tokens, status=status, error_code=exc.code, error_message=exc.message, http_status=exc.status)
            session.commit()
        return _error_response(exc)
    except asyncio.CancelledError:
        with container.session_factory() as session:
            finalize_failure(session, request_id=request_id, gateway_key_id=key_id, reserved_tokens=reserved_tokens, status="cancelled", error_code="client_cancelled", error_message=None, http_status=499)
            session.commit()
        raise


async def _execute_chat(
    container: AppContainer,
    request: Request,
    *,
    request_id: str,
    public_model: str,
    payload: dict[str, Any],
    key_id: str,
    reserved_tokens: int,
    session_extension: dict[str, Any] | None,
) -> Any:
    settings = container.settings
    stream = bool(payload.get("stream"))
    required_caps = _required_capabilities(payload)
    # Session resolution (remote-bound web chat) happens BEFORE routing so the account is pinned.
    pinned_account_id: str | None = None
    session_id: str | None = None
    remote_session_ref: str | None = None
    is_session_pinned = False
    if session_extension is not None:
        session_id = str(session_extension.get("session_id") or "")
        with container.session_factory() as session:
            lock_admission(session)
            site = session.get(SiteSession, session_id)
            if site is None:
                raise GatewayError(404, "session_not_found", "指定的网页会话不存在")
            if site.gateway_key_id != key_id:
                raise GatewayError(403, "session_forbidden", "该会话不属于当前网关 Key")
            if site.status != "active":
                raise GatewayError(409, "session_unavailable", f"会话状态为 {site.status}，不可继续调用")
            if site.expires_at and site.expires_at <= utcnow():
                site.status = "expired"
                session.commit()
                raise GatewayError(409, "session_unavailable", "会话已过期，请创建新会话")
            if site.model and site.model != public_model:
                raise GatewayError(400, "session_model_mismatch", f"该会话绑定模型 {site.model}，不能用于 {public_model}")
            plugin = container.registry.maybe_get(site.channel_id and _channel_plugin_id(container, site.channel_id) or "")
            if plugin is None or not plugin.supports_remote_sessions:
                raise GatewayError(400, "session_not_supported", "该会话所属渠道不支持远端绑定会话")
            pinned_account_id = site.account_id
            remote_session_ref = site.remote_session_ref
            is_session_pinned = True
            if not remote_session_ref:
                raise GatewayError(409, "session_unavailable", "会话未绑定有效的上游引用")
            busy = session.scalar(select(RequestRecord.id).where(RequestRecord.session_id == session_id, RequestRecord.finished_at.is_(None)).limit(1))
            if busy:
                raise GatewayError(429, "session_busy", "同一会话只能串行追加消息", retry_after=1)
            session.get(RequestRecord, request_id).session_id = session_id
            session.commit()
    with container.session_factory() as session:
        plan = build_candidate_plan(session, public_model, registry=container.registry, gateway_key_id=key_id, require_capability=None, pinned_account_id=pinned_account_id)
        if not plan.candidates and not plan.denied and plan.route_count == 0:
            raise GatewayError(404, "model_not_found", f"公开模型 {public_model} 不存在或未启用路由")
        eligible = [c for c in plan.candidates if c.eligible]
        if not eligible:
            if is_session_pinned:
                raise GatewayError(409, "session_unavailable", "会话绑定的上游账号当前不可用")
            raise GatewayError(503, "no_eligible_account", f"模型 {public_model} 当前没有可用账号")
        if not any(required_caps <= effective_capabilities(container.registry, c) for c in eligible):
            raise GatewayError(400, "capability_not_supported", f"没有候选上游同时支持：{', '.join(sorted(required_caps))}")

    outcome = await execute_with_failover(
        container.session_factory,
        settings,
        container.registry,
        container.vault,
        request_id=request_id,
        public_model=public_model,
        payload=payload,
        gateway_key_id=key_id,
        required_capabilities=required_caps,
        pinned_account_id=pinned_account_id,
        session_id=session_id,
        remote_session_ref=remote_session_ref,
        is_session_pinned=is_session_pinned,
    )
    if outcome.error is not None or outcome.result is None or outcome.candidate is None or outcome.context is None:
        exc = outcome.error or GatewayError(502, "upstream_error", "上游未返回结果")
        if outcome.execution_unknown:
            exc.extra["execution_unknown"] = True
        if outcome.attempts:
            exc.extra["attempts"] = outcome.attempts
        raise exc
    result = outcome.result
    ctx = outcome.context
    if not stream:
        usage = result.usage or ctx.extra.get("usage")
        source = ctx.extra.get("usage_source") or ("upstream" if usage else "unknown")
        body = result.body or {}
        if isinstance(body, dict):
            body["model"] = public_model
            body.pop("neorouter_session_ref", None)
        with container.session_factory() as session:
            finalize_success(session, request_id=request_id, gateway_key_id=key_id, reserved_tokens=reserved_tokens, status="success", usage=usage, usage_source=source)
            record = session.get(RequestRecord, request_id)
            if record is not None:
                record.http_status = result.upstream_status
            if session_id:
                _update_session_after_turn(session, session_id, ctx, payload, stream=False)
            session.commit()
        headers = {"X-Request-ID": request_id, "X-NeoRouter-Attempts": str(len(outcome.attempts) + 1), "X-NeoRouter-Switched": "true" if outcome.attempts else "false"}
        return JSONResponse(body, headers=headers)

    assert result.stream is not None

    async def downstream() -> AsyncIterator[bytes]:
        final_status = "success"
        usage: dict[str, Any] | None = None
        usage_source = "unknown"
        try:
            while True:
                try:
                    async with asyncio.timeout(ctx.remaining_seconds()):
                        chunk = await anext(result.stream)
                except StopAsyncIteration:
                    break
                if chunk.startswith(b"data: ") and b"[DONE]" not in chunk:
                    if "first_token_at" not in ctx.extra:
                        ctx.extra["first_token_at"] = utcnow()
                yield chunk
        except (asyncio.CancelledError, GeneratorExit):
            final_status = "cancelled"
            ctx.cancel_event.set()
            raise
        except Exception:
            final_status = "unknown"
            err = {"error": {"message": "上游流中断", "type": "api_error", "code": "upstream_stream_interrupted"}}
            yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n".encode()
        finally:
            usage = ctx.extra.get("usage")
            usage_source = ctx.extra.get("usage_source") or ("upstream" if usage else "unknown")
            with container.session_factory() as session:
                record = session.get(RequestRecord, request_id)
                if final_status == "success":
                    finalize_success(session, request_id=request_id, gateway_key_id=key_id, reserved_tokens=reserved_tokens, status="success", usage=usage, usage_source=usage_source)
                    if record is not None:
                        record.http_status = 200
                        if ctx.extra.get("first_token_at"):
                            record.first_token_at = ctx.extra["first_token_at"]
                    if session_id:
                        _update_session_after_turn(session, session_id, ctx, payload, stream=True)
                elif final_status == "cancelled":
                    finalize_failure(session, request_id=request_id, gateway_key_id=key_id, reserved_tokens=reserved_tokens, status="cancelled", error_code="client_cancelled", error_message="downstream disconnected or cancelled", http_status=499)
                else:
                    attempt = session.scalar(select(RouteAttempt).where(RouteAttempt.request_id == request_id, RouteAttempt.attempt_no == ctx.attempt_no))
                    if attempt is not None:
                        attempt.outcome = "stream_interrupted"
                        attempt.error_code = "upstream_stream_interrupted"
                    finalize_failure(session, request_id=request_id, gateway_key_id=key_id, reserved_tokens=reserved_tokens, status="unknown", error_code="upstream_stream_interrupted", error_message="stream interrupted after output", http_status=502)
                session.commit()
            with CancelScope(shield=True):
                await result.stream.aclose()

    return GatewayStream(
        downstream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Request-ID": request_id,
            "X-NeoRouter-Attempts": str(len(outcome.attempts) + 1),
            "X-NeoRouter-Switched": "true" if outcome.attempts else "false",
        },
    )


def _channel_plugin_id(container: AppContainer, channel_id: str) -> str:
    from ..models import Channel

    with container.session_factory() as session:
        channel = session.get(Channel, channel_id)
        return channel.plugin_id if channel else ""


def _update_session_after_turn(session, session_id: str, ctx, payload: dict[str, Any], *, stream: bool) -> None:
    site = session.get(SiteSession, session_id)
    if site is None:
        return
    site.message_count = (site.message_count or 0) + 1
    site.last_used_at = utcnow()
    new_ref = ctx.extra.get("session_ref")
    if new_ref and new_ref != site.remote_session_ref:
        # The plugin may rotate the remote reference; keep the binding updated.
        site.remote_session_ref = new_ref
