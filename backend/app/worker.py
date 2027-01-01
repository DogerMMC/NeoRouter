"""Independent background worker: task leases, schedules, heartbeats, stale request recovery."""

from __future__ import annotations

import asyncio
import signal
import sys
from datetime import timedelta

from sqlalchemy import select, update

from .config import VERSION, get_settings
from .container import AppContainer, build_container, default_worker_id
from .db import utcnow
from .models import RequestRecord, Task, WorkerHeartbeat
from .services.operations import claim_next_task, reclaim_expired_leases, run_due_schedules, run_task, worker_claim_enabled
from .services.routing import finalize_failure


class Worker:
    def __init__(self, container: AppContainer, worker_id: str | None = None) -> None:
        self.container = container
        self.worker_id = worker_id or default_worker_id()
        self.stopping = False
        self.processed = 0
        self._last_schedule_check = float("-inf")

    async def heartbeat(self, status: str = "idle", current_task_id: str | None = None) -> None:
        with self.container.session_factory() as db:
            now = utcnow()
            hb = db.get(WorkerHeartbeat, self.worker_id)
            if hb is None:
                hb = WorkerHeartbeat(worker_id=self.worker_id, version=VERSION, started_at=now)
                db.add(hb)
            hb.status = status
            hb.last_seen_at = now
            hb.processed_tasks = self.processed
            hb.current_task_id = current_task_id
            hb.version = VERSION
            hb.build_sha = self.container.settings.build_sha
            if current_task_id:
                db.execute(update(Task).where(
                    Task.id == current_task_id,
                    Task.status == "running",
                    Task.lease_owner == self.worker_id,
                    Task.lease_expires_at > now,
                ).values(last_heartbeat_at=now, lease_expires_at=now + timedelta(seconds=self.container.settings.worker_lease_seconds)))
            db.commit()

    async def _renew_while_busy(self, task_id: str) -> None:
        interval = min(5.0, self.container.settings.worker_lease_seconds / 3)
        while True:
            await asyncio.sleep(interval)
            try:
                await self.heartbeat("busy", task_id)
            except Exception as exc:  # noqa: BLE001
                print(f"[worker] heartbeat renewal failed: {type(exc).__name__}", flush=True)

    def _recover(self) -> None:
        with self.container.session_factory() as db:
            reclaimed = reclaim_expired_leases(db, self.container.registry)
            stale_cutoff = utcnow() - timedelta(seconds=self.container.settings.stream_timeout_seconds + 120)
            stale = list(
                db.scalars(select(RequestRecord).where(RequestRecord.finished_at.is_(None), RequestRecord.started_at < stale_cutoff)).all()
            )
            for record in stale:
                finalize_failure(db, request_id=record.id, gateway_key_id=record.gateway_key_id,
                                 reserved_tokens=record.reserved_tokens, status="unknown",
                                 error_code="worker_recovered_stale_request", error_message=None, http_status=None)
            db.commit()
            if reclaimed:
                print(f"[worker] reclaimed {reclaimed} expired task lease(s)", flush=True)

    async def run_once(self) -> bool:
        """Claim and run at most one task. Returns True if a task was processed."""
        if not worker_claim_enabled():
            await self.heartbeat("idle", None)
            return False
        loop = asyncio.get_running_loop()
        if loop.time() - self._last_schedule_check >= 5.0:
            self._last_schedule_check = loop.time()
            await asyncio.to_thread(self._recover)
            try:
                await asyncio.to_thread(run_due_schedules, self.container)
            except Exception as exc:  # noqa: BLE001
                print(f"[worker] schedule tick failed: {type(exc).__name__}", flush=True)
        with self.container.session_factory() as db:
            task = claim_next_task(db, self.worker_id, self.container.settings.worker_lease_seconds)
            db.commit()
            task_id = task.id if task else None
        if task_id is None:
            await self.heartbeat("idle", None)
            return False
        await self.heartbeat("busy", task_id)
        renewal = asyncio.create_task(self._renew_while_busy(task_id))
        try:
            outcome = await run_task(self.container, self.worker_id, task_id)
        except Exception as exc:  # noqa: BLE001
            # Preserve the lease on infrastructure failure. Recovery records the
            # unknown attempt and decides whether its contract permits replay.
            print(f"[worker] task {task_id} crashed: {type(exc).__name__}", flush=True)
            outcome = {"status": "lease_pending_recovery"}
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
        self.processed += 1
        await self.heartbeat("idle", None)
        print(f"[worker] task {task_id} -> {outcome.get('status')}", flush=True)
        return True

    async def run_forever(self) -> None:
        self._install_signal_handlers()
        await self.heartbeat("starting")
        print(f"[worker] {self.worker_id} started, version {VERSION}", flush=True)
        while not self.stopping:
            try:
                did_work = await self.run_once()
            except Exception as exc:  # noqa: BLE001
                print(f"[worker] loop error: {type(exc).__name__}", flush=True)
                did_work = False
            if not did_work:
                await asyncio.sleep(self.container.settings.worker_poll_seconds)
        await self.heartbeat("stopped")
        print(f"[worker] {self.worker_id} stopped cleanly", flush=True)

    def _install_signal_handlers(self) -> None:
        try:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, self._request_stop)
                except (NotImplementedError, RuntimeError):
                    pass
        except Exception:  # noqa: BLE001
            pass

    def _request_stop(self) -> None:
        self.stopping = True


async def main() -> None:
    container = build_container(get_settings())
    worker = Worker(container)
    await worker.run_forever()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
