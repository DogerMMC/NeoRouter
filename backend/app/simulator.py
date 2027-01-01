"""Local simulator upstream for NeoRouter development and contract regression.

Run:  uv run uvicorn app.simulator:app --port 18080
It emulates three authorized upstream shapes:
  * OpenAI-compatible relay           (/v1/models, /v1/chat/completions)
  * Subscription service (native)     (/subscription/*)
  * Web chat service (remote sessions)(/web/*)
Token conventions for deterministic failure drills:
  any token containing "expired"  -> HTTP 401
  any token containing "ratelimit" -> HTTP 429 with Retry-After
  any token containing "challenge" -> HTTP 403 requiring user action
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="NeoRouter Simulator Upstream", version="1.0.0")

OPENAI_MODELS = [
    {
        "id": "gpt-4o-mini",
        "name": "GPT-4o mini (sim)",
        "capabilities": ["chat.stream", "chat.tools", "chat.vision", "chat.json_mode", "usage.tokens"],
    },
    {
        "id": "gpt-4o",
        "name": "GPT-4o (sim)",
        "capabilities": ["chat.stream", "chat.tools", "chat.vision", "chat.json_mode", "usage.tokens"],
    },
    {"id": "o4-mini", "name": "o4-mini (sim)", "capabilities": ["chat.stream", "chat.tools", "chat.json_mode", "usage.tokens"]},
]
SUB_MODELS = [
    {"model_key": "sub-standard", "title": "Subscription Standard", "features": ["stream", "tools", "vision", "json"]},
    {"model_key": "sub-lite", "title": "Subscription Lite", "features": ["stream"]},
]
WEB_MODELS = [
    {"id": "web-chat", "name": "Web Chat (sim)", "capabilities": ["session.remote", "chat.stream"]},
]
CHECKINS: dict[tuple[str, str], dict[str, Any]] = {}
SESSIONS: dict[str, dict[str, Any]] = {}
REQUESTS_SEEN: list[dict[str, Any]] = []
USAGE_REQUESTS: list[dict[str, Any]] = []


def _auth_failure(token: str | None) -> JSONResponse | None:
    if not token:
        return JSONResponse({"error": {"message": "missing upstream credential"}}, status_code=401)
    if "expired" in token:
        return JSONResponse({"error": {"message": "credential expired"}}, status_code=401)
    if "challenge" in token:
        return JSONResponse({"error": {"message": "captcha challenge required"}}, status_code=403)
    if "ratelimit" in token:
        return JSONResponse({"error": {"message": "rate limit exceeded"}}, status_code=429, headers={"Retry-After": "1"})
    return None


def _token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    return authorization[7:].strip() if authorization.lower().startswith("bearer ") else authorization.strip()


def _estimate(messages: list[dict[str, Any]], reply: str) -> dict[str, int]:
    prompt_chars = sum(len(json.dumps(m.get("content", ""), ensure_ascii=False)) for m in messages)
    inp = max(1, prompt_chars // 4)
    out = max(1, len(reply) // 4)
    return {"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out}


def _reply_for(messages: list[dict[str, Any]], model: str) -> str:
    last_user = ""
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, list):
                last_user = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
            else:
                last_user = str(content or "")
            break
    return f"[sim:{model}] 收到：{last_user[:120]}"


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "service": "neorouter-simulator", "version": "1.0.0"}


@app.get("/sim/requests")
async def seen_requests() -> dict[str, Any]:
    return {"count": len(REQUESTS_SEEN), "requests": REQUESTS_SEEN[-50:]}


@app.get("/sim/usage-requests")
async def seen_usage_requests() -> dict[str, Any]:
    return {"count": len(USAGE_REQUESTS), "requests": list(USAGE_REQUESTS)}


@app.post("/sim/reset")
async def reset() -> dict[str, bool]:
    CHECKINS.clear()
    SESSIONS.clear()
    REQUESTS_SEEN.clear()
    USAGE_REQUESTS.clear()
    return {"reset": True}


# --------------------------------------------------------------------------- OpenAI relay
@app.get("/v1/models")
async def openai_models(authorization: str | None = Header(default=None)):
    failure = _auth_failure(_token(authorization))
    if failure:
        return failure
    return {
        "object": "list",
        "data": [{"id": m["id"], "object": "model", "owned_by": "simulator", "name": m["name"]} for m in OPENAI_MODELS],
    }


@app.post("/v1/chat/completions")
async def openai_chat(request: Request, authorization: str | None = Header(default=None)):
    token = _token(authorization)
    failure = _auth_failure(token)
    if failure:
        return failure
    payload = await request.json()
    REQUESTS_SEEN.append({"endpoint": "/v1/chat/completions", "model": payload.get("model"), "stream": bool(payload.get("stream"))})
    if token == "local-reject-chat":
        return JSONResponse({"error": {"message": "credential expired"}}, status_code=401)
    messages = payload.get("messages") or []
    model = str(payload.get("model") or "gpt-4o-mini")
    reply = _reply_for(messages, model)
    usage = _estimate(messages, reply)
    completion_id = f"chatcmpl-sim-{uuid.uuid4().hex[:16]}"
    created = int(time.time())
    if payload.get("stream"):

        async def gen():
            first = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(first)}\n\n".encode()
            if payload.get("user") == "sim-pause-after-first":
                await asyncio.sleep(2)
            step = max(1, len(reply) // 4)
            for i in range(0, len(reply), step):
                chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {"content": reply[i : i + step]}, "finish_reason": None}],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
                await asyncio.sleep(0.01)
            last = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": usage["input_tokens"],
                    "completion_tokens": usage["output_tokens"],
                    "total_tokens": usage["total_tokens"],
                },
            }
            yield f"data: {json.dumps(last)}\n\n".encode()
            yield b"data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": usage["input_tokens"],
            "completion_tokens": usage["output_tokens"],
            "total_tokens": usage["total_tokens"],
        },
    }


@app.get("/dashboard/billing/subscription")
async def openai_billing(authorization: str | None = Header(default=None)):
    token = _token(authorization)
    failure = _auth_failure(token)
    if failure:
        return failure
    return {"hard_limit_usd": 100.0, "remaining": 73.5, "access_until": 1893456000, "reset_at": "2027-01-01T00:00:00Z"}


# --------------------------------------------------------------------------- subscription native
@app.get("/subscription/me")
async def sub_me(authorization: str | None = Header(default=None), x_subscription_account: str | None = Header(default=None)):
    token = _token(authorization)
    failure = _auth_failure(token)
    if failure:
        return failure
    return {
        "status": "active",
        "plan": "Pro Monthly",
        "expires_at": "2027-01-01T00:00:00Z",
        "renews_at": "2026-12-20T00:00:00Z",
        "entitlements": ["sub-standard", "sub-lite", "priority-support"],
        "capabilities": ["chat.stream", "chat.tools", "chat.vision", "chat.json_mode", "usage.tokens"],
        "quota": {"remaining": 850, "total": 1000, "unit": "requests", "reset_at": "2026-12-20T00:00:00Z"},
    }


@app.get("/subscription/models")
async def sub_models(authorization: str | None = Header(default=None)):
    failure = _auth_failure(_token(authorization))
    if failure:
        return failure
    return {"items": SUB_MODELS}


@app.post("/subscription/checkin")
async def sub_checkin(
    request: Request, authorization: str | None = Header(default=None), x_subscription_account: str | None = Header(default=None)
):
    token = _token(authorization)
    failure = _auth_failure(token)
    if failure:
        return failure
    body = await request.json()
    business_date = str(body.get("business_date") or time.strftime("%Y-%m-%d"))
    key = (token or "", business_date)
    if key in CHECKINS:
        return {"already_checked_in": True, "rewarded": False, "streak": CHECKINS[key]["streak"], "date": business_date}
    CHECKINS[key] = {"streak": len(CHECKINS) + 1, "date": business_date}
    return {
        "already_checked_in": False,
        "rewarded": True,
        "streak": CHECKINS[key]["streak"],
        "reward": {"unit": "points", "amount": 10},
        "date": business_date,
    }


@app.get("/subscription/usage")
async def sub_usage(
    from_: str | None = Query(default=None, alias="from"), to: str | None = None, authorization: str | None = Header(default=None)
):
    failure = _auth_failure(_token(authorization))
    if failure:
        return failure
    USAGE_REQUESTS.append({"from": from_, "to": to})
    now = int(time.time())
    return {"buckets": [{"start": now - 3600, "end": now, "units": 12, "unit": "requests"}]}


@app.post("/subscription/completions")
async def sub_completions(request: Request, authorization: str | None = Header(default=None)):
    token = _token(authorization)
    failure = _auth_failure(token)
    if failure:
        return failure
    native = await request.json()
    REQUESTS_SEEN.append({"endpoint": "/subscription/completions", "model": native.get("model_key"), "stream": bool(native.get("stream"))})
    model = str(native.get("model_key") or "sub-standard")
    convo = native.get("conversation") or []
    last_text = ""
    for entry in reversed(convo):
        if entry.get("author") == "user":
            last_text = str(entry.get("text") or "")
            break
    reply = f"[subscription:{model}] 收到：{last_text[:120]}"
    prompt_chars = sum(len(str(e.get("text") or "")) for e in convo)
    usage = {"input": max(1, prompt_chars // 4), "output": max(1, len(reply) // 4)}
    usage["total"] = usage["input"] + usage["output"]
    if native.get("stream"):

        async def gen():
            yield f"event: delta\ndata: {json.dumps({'text': reply[: len(reply) // 2]}, ensure_ascii=False)}\n\n".encode()
            await asyncio.sleep(0.01)
            yield f"event: delta\ndata: {json.dumps({'text': reply[len(reply) // 2 :]}, ensure_ascii=False)}\n\n".encode()
            yield f"event: usage\ndata: {json.dumps(usage)}\n\n".encode()
            yield 'event: done\ndata: {"stop_reason":"end_turn"}\n\n'.encode()

        return StreamingResponse(gen(), media_type="text/event-stream")
    return {"text": reply, "stop_reason": "end_turn", "usage": usage}


# --------------------------------------------------------------------------- web chat
@app.get("/web/models")
async def web_models(authorization: str | None = Header(default=None)):
    failure = _auth_failure(_token(authorization))
    if failure:
        return failure
    return {"models": WEB_MODELS, "account": "sim-web-account"}


@app.post("/web/sessions")
async def web_create_session(request: Request, authorization: str | None = Header(default=None)):
    token = _token(authorization)
    failure = _auth_failure(token)
    if failure:
        return failure
    body = await request.json()
    ref = "ws_" + uuid.uuid4().hex[:20]
    SESSIONS[ref] = {
        "token": token,
        "model": body.get("model"),
        "gateway_session_id": body.get("gateway_session_id"),
        "messages": [],
        "active": True,
        "created_at": time.time(),
    }
    return {"session_ref": ref, "status": "active"}


@app.post("/web/sessions/{ref}/messages")
async def web_send(ref: str, request: Request, authorization: str | None = Header(default=None)):
    token = _token(authorization)
    failure = _auth_failure(token)
    if failure:
        return failure
    session = SESSIONS.get(ref)
    if not session or not session["active"] or session["token"] != token:
        return JSONResponse({"error": {"message": "session unavailable"}}, status_code=404)
    body = await request.json()
    messages = body.get("messages") or []
    last_user = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            last_user = str(m.get("content") or "")
            break
    session["messages"].extend(messages)
    reply = f"[web:{body.get('model')}] 收到：{last_user[:120]}（第 {len(session['messages'])} 条）"
    prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
    usage = {"input": max(1, prompt_chars // 4), "output": max(1, len(reply) // 4)}
    usage["total"] = usage["input"] + usage["output"]
    return {"session_ref": ref, "reply": reply, "usage": usage}


@app.delete("/web/sessions/{ref}")
async def web_delete(ref: str, authorization: str | None = Header(default=None)):
    failure = _auth_failure(_token(authorization))
    if failure:
        return failure
    session = SESSIONS.get(ref)
    if not session:
        return JSONResponse({"error": {"message": "not found"}}, status_code=404)
    session["active"] = False
    return {"deleted": True}


@app.get("/web/quota")
async def web_quota(authorization: str | None = Header(default=None)):
    failure = _auth_failure(_token(authorization))
    if failure:
        return failure
    return {"remaining": 42, "total": 100, "unit": "messages", "reset_at": "2027-01-01T00:00:00Z"}
