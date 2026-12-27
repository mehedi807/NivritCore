import asyncio
import logging
import os
import time
from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from app.features.workspaces.models import WorkspaceSession, Workspace
from app.features.operations import jobs
from app.features.operations.models import Operation, Worker
from app.features.operations.service import healthy, lock_queue
from app.workers.executor import handle
from app.workers.maintenance import expire, heartbeat, sweep_stale_workers


async def claim(sessions, settings, worker_id):
    async with sessions.begin() as session:
        await lock_queue(session)
        worker = await session.scalar(select(Worker).where(Worker.id == worker_id, healthy(settings)))
        if worker is None:
            return None
        earlier = aliased(Operation)
        prior = select(earlier.id).where(
            earlier.session_id == Operation.session_id,
            or_(earlier.status == "running",
                (earlier.status == "queued") & (earlier.queue_position < Operation.queue_position)),
        ).exists()
        running = (await session.execute(
            select(Operation.worker_id, WorkspaceSession.workspace_id, Operation.kind,
                   Operation.payload.has_key("skill_prefix").label("skill"))
            .join(WorkspaceSession).where(Operation.status == "running")
        )).all()
        local = [row for row in running if row.worker_id == worker_id]
        executions = Counter(row.workspace_id for row in local if row.kind == "run")
        transfers = sum(row.kind in jobs.TRANSFERS or row.skill for row in local)
        files = sum(row.kind != "run" and row.kind not in jobs.TRANSFERS for row in local)
        occupied = {row.workspace_id for row in local}
        skill = Operation.payload.has_key("skill_prefix")
        allowed = []
        if (sum(executions.values()) < worker.capacity
                and sum(row.kind == "run" for row in running) < settings.total_worker_slots):
            full = [key for key, count in executions.items() if count >= settings.per_workspace_slots]
            installing = [row.workspace_id for row in local if row.skill]
            can_import = and_(
                transfers < settings.max_concurrent_file_transfers, Workspace.id.not_in(installing)
            )
            allowed.append(and_(Operation.kind == "run", Workspace.id.not_in(full), or_(~skill, can_import)))
        if transfers < settings.max_concurrent_file_transfers:
            allowed.append(Operation.kind.in_(jobs.TRANSFERS))
        if files < settings.max_concurrent_file_operations:
            allowed.append(Operation.kind.not_in(("run", *jobs.TRANSFERS)))
        if not allowed:
            return None
        picked = (await session.execute(
            select(Operation, Workspace).select_from(Operation).join(WorkspaceSession).join(Workspace)
            .where(
                Workspace.host_id == worker.host_id, Operation.status == "queued",
                Operation.available_at <= func.now(), ~prior, or_(*allowed),
                or_(Workspace.state == "active", Workspace.id.not_in(occupied)),
                or_(Workspace.state != "deleting", Operation.kind == "purge_workspace"),
            ).order_by(Operation.queue_position).limit(1).with_for_update(of=Operation, skip_locked=True)
        )).first()
        if picked is None:
            return None
        operation, workspace = picked
        operation.status = "running"
        operation.started_at = datetime.now(UTC)
        operation.worker_id = worker_id
        if operation.kind == "get":
            # Record before upload so a crash cannot orphan an object.
            operation.export_until = operation.started_at + timedelta(days=settings.export_retention_days)
        return operation, workspace


async def schedule(sessions, settings, storage, worker_id, pool, stopping):
    tasks = set()
    maintenance = None
    next_heartbeat = next_cleanup = next_expiry = 0
    try:
        while not stopping.is_set():
            clock = time.monotonic()
            if clock >= next_heartbeat:
                stats = os.statvfs(settings.work_root / "workspaces")
                free = stats.f_bavail * stats.f_frsize
                logging.info("storage_available bytes=%s inodes=%s", free, stats.f_favail)
                if stats.f_favail < settings.max_saved_files:
                    free = 0
                await heartbeat(sessions, worker_id, free)
                await sweep_stale_workers(sessions, settings.worker_stale_seconds)
                next_heartbeat = clock + settings.worker_heartbeat_seconds
            for task in tuple(tasks):
                if task.done():
                    tasks.remove(task)
                    task.result()
            if maintenance and maintenance.done():
                maintenance.result()
                maintenance = None
            if clock >= next_cleanup:
                tasks.add(asyncio.create_task(asyncio.to_thread(pool.cleanup)))
                next_cleanup = clock + 5
            if maintenance is None and clock >= next_expiry:
                maintenance = asyncio.create_task(expire(sessions, settings, storage, pool.host_id))
                next_expiry = clock + 30
            while not stopping.is_set():
                picked = await claim(sessions, settings, worker_id)
                if picked is None:
                    break
                tasks.add(asyncio.create_task(handle(sessions, settings, storage, pool, *picked)))
            await asyncio.sleep(0.1)
    finally:
        if maintenance:
            tasks.add(maintenance)
        if stopping.is_set():
            await heartbeat(sessions, worker_id, 0, draining=True)
            while tasks:
                done, tasks = await asyncio.wait(tasks, timeout=settings.worker_heartbeat_seconds)
                for task in done:
                    task.result()
                await heartbeat(sessions, worker_id, 0, draining=True)
        elif tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.to_thread(pool.cleanup, drain=True)
