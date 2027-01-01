"""Seed a new local NeoRouter instance using the public admin API."""

from __future__ import annotations

import argparse
import getpass
import os

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway-port", type=int, default=8000)
    parser.add_argument("--simulator-port", type=int, default=18080)
    parser.add_argument("--username", default=os.environ.get("NEOROUTER_ADMIN_USERNAME", "admin"))
    args = parser.parse_args()
    password = os.environ.get("NEOROUTER_ADMIN_PASSWORD") or getpass.getpass("NeoRouter 管理员密码: ")
    gateway = f"http://127.0.0.1:{args.gateway_port}"
    simulator = f"http://127.0.0.1:{args.simulator_port}"

    with httpx.Client(base_url=gateway, timeout=30.0, trust_env=False) as client:
        def get(path):
            return client.get(path).raise_for_status().json()

        def post(path, body):
            return client.post(path, json=body).raise_for_status().json()

        login = post("/admin/api/auth/login", {"username": args.username, "password": password})
        client.headers["X-CSRF-Token"] = login["csrf_token"]
        if any(get(f"/admin/api/{name}")[name] for name in ("channels", "pools", "routes", "keys")):
            parser.exit(2, "演示仅写入全新的控制面；请使用独立的 NEOROUTER_DATA_DIR。\n")
        if not get("/admin/api/system")["allow_private_upstreams"]:
            parser.exit(2, "请在本机开发环境启用 NEOROUTER_ALLOW_PRIVATE_UPSTREAMS。\n")
        client.get(f"{simulator}/health").raise_for_status()

        for plugin, title, model, upstream, priority in (
            ("openai-relay", "模拟 OpenAI 中转", "demo-chat", "gpt-4o-mini", 10),
            ("subscription-native", "模拟原生订阅", "demo-chat", "sub-standard", 20),
            ("webchat-sim", "模拟网页会话", "demo-web", "web-chat", 10),
        ):
            channel = post("/admin/api/channels", {"name": title, "plugin_id": plugin, "config": {"base_url": simulator}})
            account = post("/admin/api/accounts", {"name": f"demo-{plugin}", "channel_id": channel["id"], "credential": {"api_key": f"local-{plugin}"}})
            post(f"/admin/api/accounts/{account['id']}/test", {})
            pool = post("/admin/api/pools", {"name": f"demo-{plugin}"})
            post(f"/admin/api/pools/{pool['id']}/members", {"account_id": account["id"]})
            post("/admin/api/routes", {"public_model": model, "upstream_model": upstream, "pool_id": pool["id"], "priority": priority})

        key = post("/admin/api/keys", {"name": "local-demo", "allowed_models": ["demo-chat", "demo-web"], "rpm": 30})
        print(f"Base URL: {gateway}/v1\nModels: demo-chat, demo-web\nDemo Key (shown once): {key['api_key']}")


if __name__ == "__main__":
    main()
