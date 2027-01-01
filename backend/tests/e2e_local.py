"""HTTP acceptance for the disposable stack started by smoke-local.ps1."""

import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:18181"
SIMULATOR = "http://127.0.0.1:18180"
CHAT = "/v1/chat/completions"


def eventually(check):
    deadline = time.monotonic() + 15
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timeout: {check.__name__}")
        time.sleep(0.1)


def verify(admin, client):
    def api(method, path, body=None):
        return admin.request(method, path, json=body).raise_for_status().json()

    def post(path, body=None):
        return api("POST", path, body or {})

    login = post("auth/login", {"username": "admin", "password": os.environ["NEOROUTER_ADMIN_PASSWORD"]})
    admin.headers["X-CSRF-Token"] = login["csrf_token"]
    (key,) = api("GET", "keys")["keys"]
    accounts = {a["name"]: a["id"] for a in api("GET", "accounts")["accounts"]}
    relay = "accounts/" + accounts["demo-openai-relay"]
    sub = accounts["demo-subscription-native"]
    body = {"model": "demo-chat", "messages": [{"role": "user", "content": "nr-private-marker-74b62"}]}
    headers = {"X-Request-ID": "smoke-once"}
    result = client.post(CHAT, json=body, headers=headers).raise_for_status().json()
    assert result["model"] == "demo-chat" and "[sim:" in result["choices"][0]["message"]["content"]
    assert client.post(CHAT, json=body, headers=headers).status_code == 409
    entries = api("GET", "usage/ledger?request_id=smoke-once")["entries"]
    assert sum(e["entry_type"] == "settle" for e in entries) == 1
    paused = {**body, "stream": True, "user": "sim-pause-after-first"}
    with client.stream("POST", CHAT, json=paused, headers={"X-Request-ID": "smoke-cut"}) as response:
        assert next(response.raise_for_status().iter_lines()).startswith("data: ")

    def cancelled():
        status = api("GET", "requests/smoke-cut")["status"]
        assert status in ("started", "in_progress", "cancelled"), status
        return status == "cancelled"

    eventually(cancelled)
    assert "release" in {e["entry_type"] for e in api("GET", "usage/ledger?request_id=smoke-cut")["entries"]}
    print("PASS: ordinary chat, duplicate settlement prevention, SSE disconnect and release")

    def authorize(fixture):
        post(relay + "/reauth", {"credential": {"api_key": fixture}})
        post(relay + "/test")

    authorize("local-reject-chat")
    fallback = client.post(CHAT, json=body).raise_for_status()
    detail = api("GET", "requests/" + fallback.headers["x-request-id"])
    assert detail["final_account_id"] == sub and detail["switched"]
    assert [a["outcome"] for a in detail["attempts"]] == ["auth_failed", "succeeded"]
    assert any(c["code"] == "account_not_authorized" for c in post("routes/simulate", {"public_model": "demo-chat"})["excluded"])
    authorize("local-restored")
    assert "[sim:" in client.post(CHAT, json=body).raise_for_status().json()["choices"][0]["message"]["content"]
    print("PASS: upstream 401, subscription fallback, exclusion and reauthorization")

    site = post("sessions", {"model": "demo-web", "gateway_key_id": key["id"]})
    web = {**body, "model": "demo-web", "neorouter_session": {"session_id": site["id"]}}
    for turn in (1, 2):
        reply = client.post(CHAT, json=web).raise_for_status().json()
        assert f"第 {turn} 条" in reply["choices"][0]["message"]["content"]
    other = post("keys", {"name": "isolated", "allowed_models": ["demo-web"]})
    denied = client.post(CHAT, json=web, headers={"Authorization": "Bearer " + other["api_key"]})
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "session_forbidden"
    api("DELETE", "sessions/" + site["id"])
    assert client.post(CHAT, json=web).json()["error"]["code"] == "session_unavailable"
    print("PASS: two web turns, Key isolation and session revocation")

    path = f"accounts/{sub}/operations/"
    jobs = [post(path + op)["task_id"] for op in ("check_in", "fetch_quota", "fetch_usage")]
    duplicate = post(path + "check_in")
    assert not duplicate["created"] and duplicate["task_id"] == jobs[0]

    def worker_completed():
        tasks = {t["id"]: t for t in api("GET", "tasks")["tasks"]}
        return all(tasks[j]["status"] in ("success", "succeeded") and tasks[j]["attempts"] == 1 for j in jobs)

    eventually(worker_completed)
    snapshot = next(a for a in api("GET", "usage/upstream")["accounts"] if a["account_id"] == sub)
    assert snapshot["latest_quota"]["remaining"] == 850 and any(s["value"] == 12 for s in snapshot["snapshots"])
    schedule_body = {"name": "active-usage", "task_type": "usage_sync", "interval_seconds": 60}
    schedule = post("schedules", {**schedule_body, "enabled": False})
    assert not schedule["enabled"]
    assert post("schedules", {**schedule_body, "enabled": True})["enabled"]
    # Advance only the disposable database's schedule, not the host clock.
    db = Path(os.environ["NEOROUTER_DATA_DIR"]) / "neorouter.db"
    occurrence = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE schedules SET next_run_at = ? WHERE id = ?", (occurrence.isoformat(sep=" "), schedule["id"]))
    expected = {"from": (occurrence - timedelta(seconds=60)).isoformat() + "Z", "to": occurrence.isoformat() + "Z"}
    with httpx.Client(base_url=SIMULATOR, trust_env=False, timeout=3) as simulator:
        def scheduled_usage_seen():
            seen = simulator.get("/sim/usage-requests").raise_for_status().json()["requests"]
            tasks = api("GET", "tasks")["tasks"]
            return expected in seen and any(
                task["actor"] == f"schedule:{schedule['id']}" and task["account_id"] == sub
                and task["operation_id"] == "fetch_usage" and task["status"] in ("success", "succeeded")
                for task in tasks
            )

        eventually(scheduled_usage_seen)
    api("DELETE", "schedules/" + schedule["id"])
    api("DELETE", "keys/" + key["id"])
    rejected = client.get("/v1/models")
    assert rejected.status_code == 401 and rejected.json()["error"]["code"] == "api_key_revoked"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        assert not any("nr-private-marker-74b62" in line for line in conn.iterdump())
    print("PASS: deduplicated check-in, Worker usage/quota, active scheduled usage window, Key revocation, no message marker in SQLite")


if __name__ == "__main__":
    with (
        httpx.Client(base_url=BASE + "/admin/api/", trust_env=False) as admin,
        httpx.Client(base_url=BASE, trust_env=False, headers={"Authorization": "Bearer " + os.environ["SMOKE_KEY"]}) as client,
    ):
        verify(admin, client)
