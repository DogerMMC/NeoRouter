"""Acceptance loop 2: multi-plugin routing, failover on 401/429, stream commitment, capability matrix."""

from __future__ import annotations

import pytest

from tests.conftest import build_route, create_account, create_channel, create_key, gateway_headers


@pytest.mark.asyncio
async def test_same_public_model_two_plugins_failover_on_429(admin, simulator_url):
    # Primary: subscription plugin whose token triggers 429. Backup: OpenAI relay plugin with a healthy token.
    sub_channel = await create_channel(admin, simulator_url, name="Sub Primary", plugin_id="subscription-native")
    primary = await create_account(admin, sub_channel["id"], "sub-primary", {"api_key": "sub-ratelimit"}, expect_active=False)
    # The connection test marks a 429 account as pending/needs attention; make it an active account that
    # will only hit the rate limit during routing, which is the scenario under test.
    reactivated = await admin.patch(f"/admin/api/accounts/{primary['id']}", {"credential": {"api_key": "sub-ratelimit"}})
    assert reactivated.status_code == 200
    with admin.client._transport.app.state.container.session_factory() as db:
        from app.models import Account

        acc = db.get(Account, primary["id"])
        acc.auth_status = "active"
        acc.reauth_required = False
        db.commit()
    relay_channel = await create_channel(admin, simulator_url, name="Relay Backup", plugin_id="openai-relay")
    backup = await create_account(admin, relay_channel["id"], "relay-backup", {"api_key": "sk-healthy"})

    pool = await admin.post("/admin/api/pools", {"name": "shared-pool"})
    pool_id = pool.json()["id"]
    for account_id, priority in ((primary["id"], 10), (backup["id"], 20)):
        member = await admin.post(f"/admin/api/pools/{pool_id}/members", {"account_id": account_id, "priority": priority})
        assert member.status_code == 200, member.text
    # Primary route: subscription plugin, priority 10 (preferred). Backup route: relay plugin, priority 20.
    r1 = await admin.post("/admin/api/routes", {"public_model": "shared-model", "pool_id": pool_id, "upstream_model": "sub-standard", "plugin_id": "subscription-native", "priority": 10})
    assert r1.status_code == 200, r1.text
    r2 = await admin.post("/admin/api/routes", {"public_model": "shared-model", "pool_id": pool_id, "upstream_model": "gpt-4o-mini", "plugin_id": "openai-relay", "priority": 20})
    assert r2.status_code == 200, r2.text
    api_key = await create_key(admin, "app")

    # Simulate route: primary is eligible first.
    sim = await admin.post("/admin/api/routes/simulate", {"public_model": "shared-model"})
    assert sim.status_code == 200
    assert [c["plugin_id"] for c in sim.json()["candidates"][:2]] == ["subscription-native", "openai-relay"]

    response = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-failover-429"),
        json={"model": "shared-model", "messages": [{"role": "user", "content": "故障切换"}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model"] == "shared-model"
    assert "故障切换" in body["choices"][0]["message"]["content"]
    assert response.headers["x-neorouter-attempts"] == "2"
    assert response.headers["x-neorouter-switched"] == "true"

    detail = await admin.get("/admin/api/requests/req-failover-429")
    data = detail.json()
    assert data["final_account_id"] == backup["id"]
    assert data["switched"] is True
    assert [a["outcome"] for a in data["attempts"]] == ["rate_limited", "succeeded"]
    assert data["attempts"][0]["http_status"] == 429

    # Primary is now cooling down and reported in simulate as excluded with a reason.
    sim2 = await admin.post("/admin/api/routes/simulate", {"public_model": "shared-model"})
    excluded = {c["account_id"]: c for c in sim2.json()["excluded"]}
    assert primary["id"] in excluded
    assert excluded[primary["id"]]["code"] == "account_cooling_down"
    accounts = await admin.get("/admin/api/accounts")
    primary_view = next(a for a in accounts.json()["accounts"] if a["id"] == primary["id"])
    assert primary_view["cooldown_until"] is not None
    assert "429" in (primary_view["cooldown_reason"] or "")


@pytest.mark.asyncio
async def test_auth_expired_account_removed_then_restored_after_reauth(admin, simulator_url):
    channel = await create_channel(admin, simulator_url, name="Relay", plugin_id="openai-relay")
    bad = await create_account(admin, channel["id"], "expired-acc", {"api_key": "sk-expired"}, expect_active=False)
    # Active at admission time; upstream will reject it with 401 during the routed call.
    with admin.client._transport.app.state.container.session_factory() as db:
        from app.models import Account

        acc = db.get(Account, bad["id"])
        acc.auth_status = "active"
        acc.reauth_required = False
        db.commit()
    good = await create_account(admin, channel["id"], "good-acc", {"api_key": "sk-good"})
    await build_route(admin, pool_name="pool", accounts=[bad["id"], good["id"]], public_model="gpt-4o-mini", upstream_model="gpt-4o-mini", plugin_id="openai-relay")
    api_key = await create_key(admin, "app")

    response = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-auth-failover"),
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200, response.text
    detail = (await admin.get("/admin/api/requests/req-auth-failover")).json()
    assert detail["final_account_id"] == good["id"]
    assert [a["outcome"] for a in detail["attempts"]] == ["auth_failed", "succeeded"]

    accounts = {a["id"]: a for a in (await admin.get("/admin/api/accounts")).json()["accounts"]}
    assert accounts[bad["id"]]["auth_status"] == "needs_reauth"
    assert accounts[bad["id"]]["reauth_required"] is True

    # Reauth with fresh credential, then test connection restores active.
    reauth = await admin.post(f"/admin/api/accounts/{bad['id']}/reauth", {"credential": {"api_key": "sk-fresh"}})
    assert reauth.status_code == 200
    assert reauth.json()["mode"] == "credential_submitted"
    test = await admin.post(f"/admin/api/accounts/{bad['id']}/test")
    assert test.status_code == 200, test.text
    accounts = {a["id"]: a for a in (await admin.get("/admin/api/accounts")).json()["accounts"]}
    assert accounts[bad["id"]]["auth_status"] == "active"
    assert accounts[bad["id"]]["reauth_required"] is False

    # Disabling account removes it from routing and marks its sessions revoked.
    disabled = await admin.patch(f"/admin/api/accounts/{good['id']}", {"enabled": False})
    assert disabled.status_code == 200
    sim = await admin.post("/admin/api/routes/simulate", {"public_model": "gpt-4o-mini"})
    assert all(c["account_id"] != good["id"] for c in sim.json()["candidates"])


@pytest.mark.asyncio
async def test_stream_commits_to_account_after_first_event(admin, simulator_url):
    """Primary stream upstream fails on first event; failover is allowed before output.
    Once a valid stream starts, an interruption must NOT switch accounts or fake continuation."""
    from app.plugins.base import CallResult, ChannelPlugin, UpstreamCallError

    class FlakyStreamPlugin(ChannelPlugin):
        plugin_id = "flaky-stream"
        version = "1.0.0"
        static_capabilities = ["chat.stream"]
        auth_types = ["api_key"]
        calls: list[str] = []

        async def list_models(self, account, ctx=None):
            return []

        async def chat(self, account, ctx, payload):
            FlakyStreamPlugin.calls.append(account.name)
            async def gen():
                if account.name == "first-fails-before":
                    raise UpstreamCallError("connect failed before first event", sent=False, retryable=True, outcome="failed_before_send")
                yield b'data: {"choices":[{"index":0,"delta":{"content":"hello"}}]}\n\n'
                if account.name == "second-breaks-midstream":
                    raise UpstreamCallError("upstream dropped mid-stream", sent=True, outcome="stream_interrupted")
                yield b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                yield b"data: [DONE]\n\n"
            return CallResult(stream=gen())

        async def execute_operation(self, operation_id, account, channel_config, params, *, credentials=None):
            return {"status": "active"}

    admin.client._transport.app.state.container.registry.register(FlakyStreamPlugin())
    # Re-register plugins so manifest row exists.
    with admin.client._transport.app.state.container.session_factory() as db:
        from app.services.accounts import refresh_plugin_records

        refresh_plugin_records(db, admin.client._transport.app.state.container.registry)
        db.commit()

    channel = await create_channel(admin, simulator_url, name="Flaky", plugin_id="flaky-stream")
    a1 = await create_account(admin, channel["id"], "first-fails-before", {"api_key": "k1"})
    a2 = await create_account(admin, channel["id"], "second-breaks-midstream", {"api_key": "k2"})
    a3 = await create_account(admin, channel["id"], "third-healthy", {"api_key": "k3"})
    await build_route(admin, pool_name="flaky-pool", accounts=[a1["id"], a2["id"], a3["id"]], public_model="flaky-model", upstream_model="flaky-up", plugin_id="flaky-stream")
    api_key = await create_key(admin, "app")

    # Case 1: failure before first event -> failover allowed.
    FlakyStreamPlugin.calls.clear()
    # Use a route with only first-fails-before and third-healthy for deterministic first case.
    sim = await admin.post("/admin/api/routes/simulate", {"public_model": "flaky-model"})
    order = [c["account_name"] for c in sim.json()["candidates"]]
    assert order[0] == "first-fails-before"

    stream = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-stream-midfail"),
        json={"model": "flaky-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert stream.status_code == 200, stream.text
    # a1 fails before first event -> a2 yields first chunk then breaks; no switch to a3.
    assert FlakyStreamPlugin.calls[:2] == ["first-fails-before", "second-breaks-midstream"]
    assert "third-healthy" not in FlakyStreamPlugin.calls
    assert "upstream_stream_interrupted" in stream.text
    detail = (await admin.get("/admin/api/requests/req-stream-midfail")).json()
    assert detail["final_account_id"] == a2["id"]
    assert detail["status"] == "unknown"
    assert [a["outcome"] for a in detail["attempts"]] == ["failed_before_send", "stream_interrupted"]
    ledger = (await admin.get("/admin/api/usage/ledger?request_id=req-stream-midfail")).json()["entries"]
    types = [e["entry_type"] for e in ledger]
    assert "settle" in types and "release" in types
    settle = next(e for e in ledger if e["entry_type"] == "settle")
    assert settle["meta"]["actual"] is None
    assert settle["usage_source"] == "unknown"


@pytest.mark.asyncio
async def test_capability_matrix_blocks_unsupported_tools_and_stream(admin, simulator_url):
    # Whole-message webchat only declares remote sessions, not native streaming.
    channel = await create_channel(admin, simulator_url, name="Web", plugin_id="webchat-sim")
    account = await create_account(admin, channel["id"], "web-acc", {"api_key": "web-key"})
    await build_route(admin, pool_name="web-pool", accounts=[account["id"]], public_model="web-chat", upstream_model="web-chat", plugin_id="webchat-sim")
    api_key = await create_key(admin, "app")

    models = await admin.client.get("/v1/models", headers=gateway_headers(api_key))
    model = next(m for m in models.json()["data"] if m["id"] == "web-chat")
    assert "chat.tools" not in model["capabilities"]
    assert "session.remote" in model["capabilities"]

    tools = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-tools-denied"),
        json={"model": "web-chat", "messages": [{"role": "user", "content": "hi"}], "tools": [{"type": "function", "function": {"name": "x", "parameters": {}}}]},
    )
    assert tools.status_code == 400
    assert tools.json()["error"]["code"] == "capability_not_supported"
    vision = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-vision-denied"),
        json={"model": "web-chat", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]},
    )
    assert vision.status_code == 400
    assert vision.json()["error"]["code"] == "capability_not_supported"
    json_mode = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-json-denied"),
        json={"model": "web-chat", "messages": [{"role": "user", "content": "hi"}], "response_format": {"type": "json_object"}},
    )
    assert json_mode.status_code == 400
    assert json_mode.json()["error"]["code"] == "capability_not_supported"

    ops = await admin.get(f"/admin/api/accounts/{account['id']}/operations")
    op_ids = [o["operation_id"] for o in ops.json()["operations"]]
    assert set(op_ids) == {"check_auth", "list_models", "fetch_quota"}
    assert ops.json()["plugin_capabilities"] == ["session.remote"]

    # The same public model name offered by a relay plugin supports tools: capability union across eligible candidates.
    relay_channel = await create_channel(admin, simulator_url, name="Relay", plugin_id="openai-relay")
    relay_account = await create_account(admin, relay_channel["id"], "relay-acc", {"api_key": "sk-good"})
    await build_route(admin, pool_name="relay-pool", accounts=[relay_account["id"]], public_model="web-chat", upstream_model="gpt-4o-mini", plugin_id="openai-relay", priority=200)
    models2 = await admin.client.get("/v1/models", headers=gateway_headers(api_key))
    model2 = next(m for m in models2.json()["data"] if m["id"] == "web-chat")
    assert "chat.tools" in model2["capabilities"]
    ok_tools = await admin.client.post(
        "/v1/chat/completions",
        headers=gateway_headers(api_key, "req-tools-ok"),
        json={"model": "web-chat", "messages": [{"role": "user", "content": "hi"}], "tools": [{"type": "function", "function": {"name": "x", "parameters": {}}}]},
    )
    assert ok_tools.status_code == 200, ok_tools.text
