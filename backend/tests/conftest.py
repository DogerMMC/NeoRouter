from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.config import Settings
from app.container import AppContainer, build_container
from app.main import create_app
from app.simulator import app as simulator_app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def simulator_url() -> str:
    port = _free_port()
    config = uvicorn.Config(simulator_app, host="127.0.0.1", port=port, log_level="error", loop="asyncio")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            response = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0)
            if response.status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        raise RuntimeError("simulator failed to start")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        data_dir=tmp_path / "data",
        admin_username="admin",
        admin_password="test-admin-password",
        secure_cookies=False,
        allow_private_upstreams=True,
        session_ttl_seconds=3600,
        max_route_attempts=4,
        gateway_timeout_seconds=30,
        stream_timeout_seconds=60,
    )


@pytest.fixture()
def container(settings: Settings) -> AppContainer:
    c = build_container(settings)
    yield c
    c.dispose()


@pytest.fixture()
def app(container: AppContainer):
    return create_app(container.settings, container)


class AdminClient:
    """Thin helper around httpx.AsyncClient for the admin API with CSRF handling."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.csrf: str | None = None

    async def login(self, username: str = "admin", password: str = "test-admin-password") -> dict:
        response = await self.client.post("/admin/api/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        data = response.json()
        self.csrf = data["csrf_token"]
        return data

    def headers(self) -> dict[str, str]:
        return {"x-csrf-token": self.csrf or ""}

    async def post(self, path: str, json: dict | None = None) -> httpx.Response:
        return await self.client.post(path, json=json or {}, headers=self.headers())

    async def patch(self, path: str, json: dict | None = None) -> httpx.Response:
        return await self.client.patch(path, json=json or {}, headers=self.headers())

    async def delete(self, path: str) -> httpx.Response:
        return await self.client.delete(path, headers=self.headers())

    async def get(self, path: str) -> httpx.Response:
        return await self.client.get(path)


@pytest.fixture()
async def admin(app, simulator_url: str):
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            helper = AdminClient(client)
            await helper.login()
            yield helper


async def create_channel(admin: AdminClient, simulator_url: str, *, name: str, plugin_id: str, path_prefix: str = "") -> dict:
    response = await admin.post(
        "/admin/api/channels",
        {"name": name, "plugin_id": plugin_id, "config": {"base_url": simulator_url + path_prefix}},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def create_account(admin: AdminClient, channel_id: str, name: str, credential: dict, *, expect_active: bool = True) -> dict:
    response = await admin.post(
        "/admin/api/accounts",
        {"channel_id": channel_id, "name": name, "auth_type": "api_key", "credential": credential, "timezone": "Asia/Shanghai"},
    )
    assert response.status_code == 200, response.text
    account = response.json()
    test = await admin.post(f"/admin/api/accounts/{account['id']}/test")
    if expect_active:
        assert test.status_code == 200, test.text
    else:
        # Fault-injection accounts (expired/ratelimited) fail the connection test by design.
        assert test.status_code == 400, test.text
    return account


async def build_route(admin: AdminClient, *, pool_name: str, accounts: list[str], public_model: str, upstream_model: str, plugin_id: str | None = None, priority: int = 100, channel_id: str | None = None) -> dict:
    pool = await admin.post("/admin/api/pools", {"name": pool_name})
    assert pool.status_code == 200, pool.text
    pool_id = pool.json()["id"]
    for index, account_id in enumerate(accounts):
        member = await admin.post(f"/admin/api/pools/{pool_id}/members", {"account_id": account_id, "priority": 10 * (index + 1), "weight": 100})
        assert member.status_code == 200, member.text
    body: dict = {"public_model": public_model, "pool_id": pool_id, "upstream_model": upstream_model, "priority": priority}
    if plugin_id:
        body["plugin_id"] = plugin_id
    if channel_id:
        body["channel_id"] = channel_id
    route = await admin.post("/admin/api/routes", body)
    assert route.status_code == 200, route.text
    return route.json()


async def create_key(admin: AdminClient, name: str = "app-key", **limits) -> str:
    response = await admin.post("/admin/api/keys", {"name": name, **limits})
    assert response.status_code == 200, response.text
    return response.json()["api_key"]


def gateway_headers(api_key: str, request_id: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {api_key}"}
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


def parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                payload = line[6:]
                if payload == "[DONE]":
                    continue
                try:
                    import json

                    events.append(json.loads(payload))
                except ValueError:
                    pass
    return events
