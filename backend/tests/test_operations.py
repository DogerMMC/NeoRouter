"""Regression coverage for background operations and worker lifecycle."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from app.db import Base, utcnow
from app.models import Account, Channel, PluginRecord, Schedule, Task, TaskAttempt, UpstreamUsageSnapshot, WorkerHeartbeat
from app.plugins.base import ChannelPlugin, OperationDescriptor, UpstreamCallError
from app.services.accounts import refresh_plugin_records
from app.services.operations import (
    _apply_operation_result,
    claim_next_task,
    create_task,
    reclaim_expired_leases,
    run_due_schedules,
    run_task,
    task_replay_allowed,
)
from app.worker import Worker

from .conftest import create_account, create_channel


class RetryPlugin(ChannelPlugin):
    plugin_id = "regression-retry"
    version = "1.0.0"

    async def list_models(self, account, ctx=None):
        return []

    async def chat(self, account, ctx, payload):
        raise AssertionError("chat is not part of this regression")

    def operations(self):
        return [
            OperationDescriptor(
                operation_id="check_auth",
                display_name="Check auth",
                description="test operation",
                scope="account",
                kind="query",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                result_schema={"type": "object"},
                schedule_allowed=True,
            )
        ]

    async def execute_operation(self, operation_id, account, channel_config, params, *, credentials=None):
        raise UpstreamCallError("temporary upstream failure", sent=False, retryable=True)


class UnsafePlugin(RetryPlugin):
    plugin_id = "regression-unsafe"

    def operations(self):
        op = super().operations()[0]
        op.kind = "idempotent_mutation"
        op.idempotency = "unsafe"
        return [op]

    async def execute_operation(self, operation_id, account, channel_config, params, *, credentials=None):
        raise UpstreamCallError("response may contain a private token", sent=True, retryable=True)


def test_replay_requires_compatible_low_impact_idempotency(operation_db):
    task_attrs = {"plugin_id": "subscription-native", "plugin_version": "0.1.0", "contract_version": "1.0", "operation_version": "1"}
    registry = operation_db.registry
    plugin = registry.get("subscription-native")
    task_attrs.update(plugin_version=plugin.version, contract_version=plugin.contract_version)
    assert not task_replay_allowed(registry, Task(operation_id="revoke_auth", params={"confirm": True}, **task_attrs))
    assert not task_replay_allowed(registry, Task(operation_id="check_in", params={}, **task_attrs))
    assert task_replay_allowed(registry, Task(operation_id="check_in", params={"idempotency_key": "checkin:test"}, **task_attrs))
    task_attrs["operation_version"] = "incompatible"
    assert not task_replay_allowed(registry, Task(operation_id="check_auth", params={}, **task_attrs))


@pytest.fixture()
def operation_db(container):
    Base.metadata.create_all(bind=container.engine)
    with container.session_factory() as db:
        refresh_plugin_records(db, container.registry)
        db.commit()
    yield container


def _account(db, *, plugin_id="subscription-native", credential_ref="cred-test", timezone="Asia/Shanghai"):
    channel = Channel(name=f"channel-{plugin_id}", plugin_id=plugin_id, config={"base_url": "http://simulator"})
    db.add(channel)
    db.flush()
    account = Account(
        channel_id=channel.id,
        name=f"account-{plugin_id}",
        auth_type="api_key",
        credential_ref=credential_ref,
        auth_status="active",
        timezone=timezone,
    )
    db.add(account)
    db.flush()
    return account


def test_checkin_idempotency_is_business_date(operation_db):
    with operation_db.session_factory() as db:
        account = _account(db)
        db.commit()
        first, created = create_task(
            db,
            task_type="operation",
            operation_id="check_in",
            account=account,
            registry=operation_db.registry,
            trigger="schedule",
            scheduled_at=datetime(2026, 1, 1, 16, 0, 0),
            idempotency_key="scheduler-occurrence-1",
        )
        db.commit()
        second, duplicate = create_task(
            db,
            task_type="operation",
            operation_id="check_in",
            account=account,
            registry=operation_db.registry,
            trigger="schedule",
            scheduled_at=datetime(2026, 1, 1, 16, 5, 0),
            idempotency_key="scheduler-occurrence-2",
        )
        assert created is True
        assert duplicate is False
        assert second.id == first.id
        assert first.idempotency_key == f"checkin:{account.id}:2026-01-02"
        assert first.params["business_date"] == "2026-01-02"
        assert first.params["idempotency_key"] == first.idempotency_key


def test_claim_and_expired_lease_recovery(operation_db):
    with operation_db.session_factory() as db:
        account = _account(db)
        task, _ = create_task(
            db,
            task_type="operation",
            operation_id="check_auth",
            account=account,
            registry=operation_db.registry,
            scheduled_at=utcnow() - timedelta(seconds=1),
        )
        db.commit()
        claimed = claim_next_task(db, "worker-a", 30)
        assert claimed is not None
        assert claimed.id == task.id
        assert claimed.status == "running"
        assert claimed.lease_owner == "worker-a"
        claimed.lease_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert reclaim_expired_leases(db, operation_db.registry) == 1
        assert claimed.status == "retry_wait"
        assert claimed.lease_owner is None
        assert claimed.lease_expires_at is None
        assert "expired" in (claimed.last_error or "")
        assert db.query(TaskAttempt).filter_by(task_id=task.id, attempt_no=1).one().status == "retry_wait"
        db.commit()
        for expected_attempt in (2, 3):
            claimed = claim_next_task(db, "worker-a", 30)
            assert claimed.attempts == expected_attempt
            claimed.lease_expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
            assert reclaim_expired_leases(db, operation_db.registry) == 1
            db.commit()
        assert claimed.status == "failed"
        assert claimed.finished_at is not None
        assert claim_next_task(db, "worker-b", 30) is None


def test_quota_snapshot_is_updated_idempotently(operation_db):
    with operation_db.session_factory() as db:
        account = _account(db)
        task = Task(task_type="operation", operation_id="fetch_quota", account_id=account.id, idempotency_key="quota-task")
        db.add(task)
        db.flush()
        result = {"remaining": 90, "quota_total": 100, "unit": "requests", "raw": {"remaining": 90}}
        _apply_operation_result(db, task, account, "fetch_quota", result)
        db.commit()
        _apply_operation_result(db, task, account, "fetch_quota", {**result, "remaining": 80})
        db.commit()
        rows = list(db.query(UpstreamUsageSnapshot).filter_by(account_id=account.id, metric="quota").all())
        assert len(rows) == 1
        assert rows[0].remaining == 80
        assert account.balance == 80


@pytest.mark.asyncio
async def test_missing_credential_requires_user_action(operation_db):
    with operation_db.session_factory() as db:
        account = _account(db, credential_ref=None)
        task, _ = create_task(
            db,
            task_type="operation",
            operation_id="check_auth",
            account=account,
            registry=operation_db.registry,
        )
        db.commit()
        claim_next_task(db, "worker-a", 30)
        db.commit()
        task_id = task.id
    outcome = await run_task(operation_db, "worker-a", task_id)
    assert outcome["status"] == "needs_user_action"
    with operation_db.session_factory() as db:
        stored = db.get(Task, task_id)
        assert stored.status == "needs_user_action"
        assert db.query(TaskAttempt).filter_by(task_id=task_id).count() == 1


@pytest.mark.asyncio
async def test_retryable_upstream_error_schedules_retry(operation_db):
    operation_db.registry.register(RetryPlugin())
    with operation_db.session_factory() as db:
        record = db.get(PluginRecord, "regression-retry")
        if record is None:
            refresh_plugin_records(db, operation_db.registry)
            db.commit()
        channel = _account(db, plugin_id="regression-retry").channel
        account = db.query(Account).filter_by(channel_id=channel.id).one()
        operation_db.vault.put(account.credential_ref, {"api_key": "test"})
        task, _ = create_task(
            db,
            task_type="operation",
            operation_id="check_auth",
            account=account,
            registry=operation_db.registry,
            max_attempts=3,
        )
        db.commit()
        claim_next_task(db, "worker-retry", 30)
        db.commit()
        task_id = task.id
    outcome = await run_task(operation_db, "worker-retry", task_id)
    assert outcome["status"] == "retry_wait"
    with operation_db.session_factory() as db:
        stored = db.get(Task, task_id)
        assert stored.status == "retry_wait"
        assert stored.next_attempt_at is not None
        assert db.query(TaskAttempt).filter_by(task_id=task_id).count() == 1


@pytest.mark.asyncio
async def test_worker_heartbeat_updates_idle_and_claim_gate(operation_db, monkeypatch):
    monkeypatch.setenv("NEOROUTER_WORKER_CLAIM_ENABLED", "0")
    worker = Worker(operation_db, worker_id="worker-gated")
    await worker.heartbeat("starting")
    assert await worker.run_once() is False
    with operation_db.session_factory() as db:
        heartbeat = db.get(WorkerHeartbeat, "worker-gated")
        assert heartbeat is not None
        assert heartbeat.status == "idle"
        assert heartbeat.current_task_id is None
        assert heartbeat.last_seen_at is not None


@pytest.mark.asyncio
async def test_usage_schedule_runs_and_persists_simulator_snapshot(admin, container, simulator_url):
    channel = await create_channel(admin, simulator_url, name="usage-sub", plugin_id="subscription-native")
    account = await create_account(admin, channel["id"], "usage-account", {"api_key": "scheduled-usage-sim"})
    schedule_response = await admin.post("/admin/api/schedules", {
        "name": "Usage every 15 minutes", "task_type": "usage_sync", "interval_seconds": 900,
    })
    assert schedule_response.status_code == 200, schedule_response.text
    with container.session_factory() as db:
        schedule = db.get(Schedule, schedule_response.json()["id"])
        schedule.next_run_at = utcnow() - timedelta(seconds=1)
        db.commit()

    worker = Worker(container, "scheduled-usage-worker")
    assert await worker.run_once() is True
    assert run_due_schedules(container) == 0
    with container.session_factory() as db:
        task = db.query(Task).filter_by(task_type="usage_sync", account_id=account["id"]).one()
        assert task.operation_id == "fetch_usage"
        assert task.status == "succeeded", task.last_error
        start = datetime.fromisoformat(task.params["window_start"])
        end = datetime.fromisoformat(task.params["window_end"])
        assert end - start == timedelta(minutes=15)
        snapshot = db.query(UpstreamUsageSnapshot).filter_by(account_id=account["id"], metric="requests").one()
        assert snapshot.value == 12
        assert snapshot.unit == "requests"


@pytest.mark.asyncio
async def test_mutation_with_unknown_outcome_is_not_replayed(operation_db):
    operation_db.registry.register(UnsafePlugin())
    with operation_db.session_factory() as db:
        refresh_plugin_records(db, operation_db.registry)
        db.flush()
        account = _account(db, plugin_id="regression-unsafe")
        operation_db.vault.put(account.credential_ref, {"api_key": "test"})
        task, _ = create_task(db, task_type="operation", operation_id="check_auth", account=account, registry=operation_db.registry)
        db.commit()
        claim_next_task(db, "unsafe-worker", 30)
        db.commit()
        task_id = task.id
    outcome = await run_task(operation_db, "unsafe-worker", task_id)
    assert outcome == {"status": "needs_confirmation", "error": "upstream_error"}
    with operation_db.session_factory() as db:
        stored = db.get(Task, task_id)
        assert stored.lease_owner is None
        assert stored.next_attempt_at is None
        assert db.query(TaskAttempt).filter_by(task_id=task_id).one().status == "needs_confirmation"


@pytest.mark.asyncio
async def test_expired_worker_cannot_commit_operation_result(operation_db, monkeypatch):
    plugin = RetryPlugin()
    operation_db.registry.register(plugin)
    with operation_db.session_factory() as db:
        refresh_plugin_records(db, operation_db.registry)
        db.flush()
        account = _account(db, plugin_id=plugin.plugin_id)
        operation_db.vault.put(account.credential_ref, {"api_key": "test"})
        task, _ = create_task(db, task_type="operation", operation_id="check_auth", account=account, registry=operation_db.registry)
        db.commit()
        original = claim_next_task(db, "stale-worker", 30)
        db.commit()
        task_id = original.id

    async def interrupt(*args, **kwargs):
        with operation_db.session_factory() as db:
            db.get(Task, task_id).lease_expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
            assert reclaim_expired_leases(db, operation_db.registry) == 1
            db.commit()
            replacement = claim_next_task(db, "fresh-worker", 30)
            assert replacement.attempts == 2
            db.commit()
        return {"status": "active"}

    monkeypatch.setattr(plugin, "execute_operation", interrupt)
    assert await run_task(operation_db, "stale-worker", task_id) == {"status": "lost"}
    with operation_db.session_factory() as db:
        stored = db.get(Task, task_id)
        assert stored.lease_owner == "fresh-worker"
        assert stored.result is None
        assert db.query(TaskAttempt).filter_by(task_id=task_id).one().status == "retry_wait"


@pytest.mark.asyncio
async def test_busy_worker_renews_short_lease(operation_db, monkeypatch):
    plugin = RetryPlugin()
    operation_db.registry.register(plugin)
    monkeypatch.setattr(operation_db.settings, "worker_lease_seconds", 1)
    with operation_db.session_factory() as db:
        refresh_plugin_records(db, operation_db.registry)
        db.flush()
        account = _account(db, plugin_id=plugin.plugin_id)
        operation_db.vault.put(account.credential_ref, {"api_key": "test"})
        task, _ = create_task(db, task_type="operation", operation_id="check_auth", account=account, registry=operation_db.registry)
        db.commit()
        task_id = task.id

    async def slow_operation(*args, **kwargs):
        await asyncio.sleep(1.2)
        return {"status": "active"}

    monkeypatch.setattr(plugin, "execute_operation", slow_operation)
    worker = Worker(operation_db, "renewing-worker")
    assert await worker.run_once()
    with operation_db.session_factory() as db:
        task = db.get(Task, task_id)
        assert task.status == "succeeded"
        assert task.last_heartbeat_at > task.started_at
