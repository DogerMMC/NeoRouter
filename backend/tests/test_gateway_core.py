"""Acceptance loop 1: application integration (models, non-stream, SSE, key revocation, whitelist, limits)."""

from __future__ import annotations

import pytest

from tests.conftest import build_route, create_account, create_channel, create_key, gateway_headers, parse_sse


@pytest.mark.asyncio
async def test_models_nonstream_and_sse(admin, simulator_url):
    channel = await create_channel(admin, simulator_url, name="Sim Relay", plugin_id="openai-relay")
    account = await create_account(admin, channel["id"], "relay-main", {"api_key": "sk-sim-key"})
    await build_route(admin, pool_name="relay-pool", accounts=[account["id"]], public_model="gpt-4o-mini", upstream_model="gpt-4o-mini", plugin_id="openai-relay")
    api_key = await create_key(admin, "app")

    models = await admin.client.get("/v1/models", headers=gateway_headers(api_key))
    assert models.status_code == 200, models.text
    ids = [m["id"] for m in models.json()["data"]]
    assert "gpt-4o-mini" in ids

    response = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-nonstream-1"),
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "你好"}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model"] == "gpt-4o-mini"
    assert "你好" in body["choices"][0]["message"]["content"]
    assert body["usage"]["total_tokens"] > 0
    assert response.headers["x-neorouter-attempts"] == "1"

    stream = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-stream-1"),
        json={"model": "gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "流式测试"}]},
    )
    assert stream.status_code == 200, stream.text
    assert stream.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(stream.text)
    assert events, stream.text
    assert events[-1]["choices"][0]["finish_reason"] == "stop"
    content = "".join(e["choices"][0]["delta"].get("content", "") for e in events if e.get("choices"))
    assert "流式测试" in content
    assert any(e.get("usage") for e in events)

    usage = await admin.get("/admin/api/usage/gateway")
    assert usage.status_code == 200
    assert usage.json()["totals"]["requests"] >= 2
    detail = await admin.get("/admin/api/requests/req-stream-1")
    assert detail.status_code == 200
    assert detail.json()["status"] == "success"
    assert detail.json()["usage_source"] == "upstream"
    assert detail.json()["attempts"][0]["outcome"] == "succeeded"


@pytest.mark.asyncio
async def test_key_revocation_whitelist_and_validation(admin, simulator_url):
    channel = await create_channel(admin, simulator_url, name="Sim Relay", plugin_id="openai-relay")
    account = await create_account(admin, channel["id"], "relay-main", {"api_key": "sk-sim-key"})
    await build_route(admin, pool_name="relay-pool", accounts=[account["id"]], public_model="gpt-4o-mini", upstream_model="gpt-4o-mini", plugin_id="openai-relay")
    await build_route(admin, pool_name="relay-pool-2", accounts=[account["id"]], public_model="gpt-4o", upstream_model="gpt-4o", plugin_id="openai-relay")
    created = await admin.post("/admin/api/keys", {"name": "restricted", "allowed_models": ["gpt-4o"]})
    key = created.json()
    api_key = key["api_key"]

    allowed = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-whitelist-ok"),
        json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert allowed.status_code == 200, allowed.text
    denied = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-whitelist-deny"),
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "model_not_allowed"
    models = await admin.client.get("/v1/models", headers=gateway_headers(api_key))
    assert [m["id"] for m in models.json()["data"]] == ["gpt-4o"]

    revoked = await admin.delete(f"/admin/api/keys/{key['id']}")
    assert revoked.status_code == 200
    after = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-revoked"),
        json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert after.status_code == 401
    assert after.json()["error"]["code"] == "api_key_revoked"

    valid_key = await create_key(admin, "validator")
    bad_json = await admin.client.post("/v1/chat/completions", headers={**gateway_headers(valid_key), "content-type": "application/json"}, content=b"{not json")
    assert bad_json.status_code == 400
    assert bad_json.json()["error"]["code"] == "invalid_json"
    bad_json_revoked = await admin.client.post("/v1/chat/completions", headers={**gateway_headers(api_key), "content-type": "application/json"}, content=b"{not json")
    assert bad_json_revoked.status_code == 400  # malformed body is rejected before credential evaluation
    invalid = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(valid_key),
        json={"model": "gpt-4o", "messages": []},
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "invalid_messages"


@pytest.mark.asyncio
async def test_validation_and_capability_errors(admin, simulator_url):
    channel = await create_channel(admin, simulator_url, name="Sim Relay", plugin_id="openai-relay")
    account = await create_account(admin, channel["id"], "relay-main", {"api_key": "sk-sim-key"})
    await build_route(admin, pool_name="relay-pool", accounts=[account["id"]], public_model="gpt-4o-mini", upstream_model="gpt-4o-mini", plugin_id="openai-relay")
    api_key = await create_key(admin, "app")

    missing = await admin.client.post("/v1/chat/completions", headers=gateway_headers(api_key), json={"messages": [{"role": "user", "content": "x"}]})
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "missing_model"
    invalid_messages = await admin.client.post("/v1/chat/completions", headers=gateway_headers(api_key), json={"model": "gpt-4o-mini", "messages": []})
    assert invalid_messages.status_code == 400 and invalid_messages.json()["error"]["code"] == "invalid_messages"
    bad_temp = await admin.client.post("/v1/chat/completions", headers=gateway_headers(api_key), json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "x"}], "temperature": 5})
    assert bad_temp.status_code == 400 and bad_temp.json()["error"]["code"] == "invalid_parameter"
    unknown_model = await admin.client.post("/v1/chat/completions", headers=gateway_headers(api_key), json={"model": "does-not-exist", "messages": [{"role": "user", "content": "x"}]})
    assert unknown_model.status_code == 404 and unknown_model.json()["error"]["code"] == "model_not_found"

    # Route exists but account is not authorized -> no eligible account, stable error.
    channel2 = await create_channel(admin, simulator_url, name="Sim Relay 2", plugin_id="openai-relay")
    account2 = await admin.post("/admin/api/accounts", {"channel_id": channel2["id"], "name": "pending", "auth_type": "api_key", "credential": {"api_key": "sk-pending"}})
    await build_route(admin, pool_name="pending-pool", accounts=[account2.json()["id"]], public_model="gpt-4o", upstream_model="gpt-4o", plugin_id="openai-relay")
    unavailable = await admin.client.post("/v1/chat/completions", headers=gateway_headers(api_key), json={"model": "gpt-4o", "messages": [{"role": "user", "content": "x"}]})
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "no_eligible_account"
