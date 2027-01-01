from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.config import Settings
from app.models import RequestRecord, SiteSession
from app.plugins.transport import TransportError, UpstreamTransport
from tests.conftest import build_route, create_account, create_channel, create_key, gateway_headers


async def test_bound_web_session_is_key_isolated_and_revocable(admin, simulator_url, container):
    channel = await create_channel(admin, simulator_url, name="Web", plugin_id="webchat-sim")
    account = await create_account(admin, channel["id"], "Web account", {"api_key": "web-test"})
    await build_route(admin, pool_name="web", accounts=[account["id"]], public_model="chat", upstream_model="web-chat")
    key_result = await admin.post("/admin/api/keys", {"name": "owner", "allowed_models": ["chat"]})
    key = key_result.json()
    other_key = await create_key(admin, "other")
    assert (await admin.post("/admin/api/sessions", {"model": "chat"})).status_code == 400
    created = await admin.post("/admin/api/sessions", {"model": "chat", "gateway_key_id": key["id"]})
    assert created.status_code == 200, created.text
    site_id = created.json()["id"]
    assert "remote_session_ref" not in created.json()
    body = {"model": "chat", "neorouter_session": {"session_id": site_id}, "messages": [{"role": "user", "content": "private-marker"}]}
    denied = await admin.client.post("/v1/chat/completions", headers=gateway_headers(other_key), json=body)
    assert denied.status_code == 403
    for turn in (1, 2):
        turn_result = await admin.client.post("/v1/chat/completions", headers=gateway_headers(key["api_key"]), json=body)
        assert turn_result.status_code == 200, turn_result.text
        assert f"第 {turn} 条" in turn_result.json()["choices"][0]["message"]["content"]
        assert "neorouter_session_ref" not in turn_result.json()
    stream = await admin.client.post("/v1/chat/completions", headers=gateway_headers(key["api_key"]), json={**body, "stream": True})
    assert stream.json()["error"]["code"] == "capability_not_supported"
    assert (await admin.delete(f"/admin/api/sessions/{site_id}")).status_code == 200
    revoked = await admin.client.post("/v1/chat/completions", headers=gateway_headers(key["api_key"]), json=body)
    assert revoked.status_code == 409
    with container.session_factory() as db:
        site = db.get(SiteSession, site_id)
        assert site.message_count == 2 and site.status == "revoked"
        assert "private-marker" not in str(site.meta)


async def test_key_rpm_csrf_and_duplicate_settlement(admin, simulator_url):
    rejected = await admin.client.post("/admin/api/keys", json={"name": "no csrf"})
    assert rejected.status_code == 403
    channel = await create_channel(admin, simulator_url, name="Relay", plugin_id="openai-relay")
    account = await create_account(admin, channel["id"], "Relay account", {"api_key": "relay-test"})
    await build_route(admin, pool_name="relay", accounts=[account["id"]], public_model="mini", upstream_model="gpt-4o-mini")
    key = await create_key(admin, "limited", rpm=1)
    body = {"model": "mini", "messages": [{"role": "user", "content": "hello"}]}
    first = await admin.client.post("/v1/chat/completions", headers=gateway_headers(key, "stable-id"), json=body)
    assert first.status_code == 200, first.text
    duplicate = await admin.client.post("/v1/chat/completions", headers=gateway_headers(key, "stable-id"), json=body)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "request_already_completed"
    limited = await admin.client.post("/v1/chat/completions", headers=gateway_headers(key), json=body)
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    entries = (await admin.get("/admin/api/usage/ledger?request_id=stable-id")).json()["entries"]
    assert sum(entry["entry_type"] == "settle" for entry in entries) == 1


async def test_ambiguous_upstream_failure_does_not_replay(admin, simulator_url, container, monkeypatch):
    channel = await create_channel(admin, simulator_url, name="Relay", plugin_id="openai-relay")
    a = await create_account(admin, channel["id"], "a", {"api_key": "relay-a"})
    b = await create_account(admin, channel["id"], "b", {"api_key": "relay-b"})
    await build_route(admin, pool_name="relay", accounts=[a["id"], b["id"]], public_model="mini", upstream_model="gpt-4o-mini")
    key = await create_key(admin)
    calls = []

    async def failing(account, ctx, payload):
        from app.plugins.base import UpstreamCallError

        calls.append(account.id)
        raise UpstreamCallError("simulated read timeout", sent=True, retryable=True)

    monkeypatch.setattr(container.registry.get("openai-relay"), "chat", failing)
    result = await admin.client.post("/v1/chat/completions", headers=gateway_headers(key, "ambiguous"), json={"model": "mini", "messages": [{"role": "user", "content": "hello"}]})
    assert result.status_code == 502
    assert calls == [a["id"]]
    with container.session_factory() as db:
        assert db.get(RequestRecord, "ambiguous").status == "unknown"


async def test_outbound_transport_rejects_private_and_cross_origin():
    transport = UpstreamTransport(Settings(allow_private_upstreams=False))
    with pytest.raises(TransportError, match="network policy"):
        await transport.request("GET", "https://127.0.0.1:1/")
    with pytest.raises(TransportError, match="redirect rejected"):
        transport._redirect("https://example.com/ok", "https://example.com:444/other", "same_host_only", 0)
    req = httpx.Request("GET", "https://example.com/", headers={"Host": "example.com"})
    req.url = req.url.copy_with(host="8.8.8.8")
    assert req.headers["Host"] == "example.com"


async def test_disconnect_before_upstream_result_releases_reservation(admin, simulator_url, container, app, monkeypatch):
    channel = await create_channel(admin, simulator_url, name="Relay", plugin_id="openai-relay")
    account = await create_account(admin, channel["id"], "Relay account", {"api_key": "relay-test"})
    await build_route(admin, pool_name="relay", accounts=[account["id"]], public_model="mini", upstream_model="gpt-4o-mini")
    key = await create_key(admin)
    entered = asyncio.Event()
    unwound = asyncio.Event()

    async def wait_for_client(account, ctx, payload):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            unwound.set()

    monkeypatch.setattr(container.registry.get("openai-relay"), "chat", wait_for_client)
    body = json.dumps({"model": "mini", "messages": [{"role": "user", "content": "test"}]}).encode()
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        await entered.wait()
        return {"type": "http.disconnect"}

    async def send(_message):
        pass

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "http",
        "method": "POST", "path": "/v1/chat/completions", "query_string": b"", "root_path": "",
        "server": ("testserver", 80), "client": ("127.0.0.1", 5555),
        "headers": [(b"authorization", f"Bearer {key}".encode()), (b"x-request-id", b"cancel-smoke")],
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    assert unwound.is_set()
    record = (await admin.get("/admin/api/requests/cancel-smoke")).json()
    assert record["status"] == "cancelled"
    entries = (await admin.get("/admin/api/usage/ledger?request_id=cancel-smoke")).json()["entries"]
    assert next(e for e in entries if e["entry_type"] == "release")["tokens"] == record["reserved_tokens"]
