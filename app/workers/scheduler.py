import asyncio
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import aliased

from app.core.config import WorkerSettings
from app.features.conversations.models import Conversation
from app.features.operations import sandbox
from app.features.operations.models import Operation, Sandbox, Worker
from app.features.operations.service import lock_queue
from app.features.operations.storage import Storage
from app.workers.executor import handle
from app.workers.maintenance import (
    begin_cleanup,
    clean_objects,
    expire,
    heartbeat,
    sweep_stale_workers,
)
from app.workers.sandboxes import cleanup as cleanup_sandboxes


async def claim(
    sessions: async_sessionmaker, stale_seconds: int, worker_id: UUID
) -> tuple[Operation, Sandbox | None] | None:
    async with sessions.begin() as session:
        await lock_queue(session)
        earlier = aliased(Operation)
        prior = select(earlier.id).where(
            earlier.conversation_id == Operation.conversation_id,
            earlier.id != Operation.id,
            or_(
                earlier.status == "running",
                (earlier.status == "queued") & (earlier.queue_position < Operation.queue_position),
            ),
        ).exists()
        cutoff = datetime.now(UTC) - timedelta(seconds=stale_seconds)
        cleaning = select(Conversation.id).where(
            Conversation.cleaning_at.is_not(None), Conversation.cleaning_at > cutoff
        )
        held = select(Sandbox.conversation_id).where(
            Sandbox.worker_id == worker_id, Sandbox.state == "idle",
        )
        reserved = select(Sandbox.conversation_id)
        operation = await session.scalar(
            select(Operation)
            .where(
                Operation.status == "queued", Operation.available_at <= func.now(), ~prior,
                Operation.conversation_id.not_in(cleaning),
                or_(Operation.conversation_id.in_(held), Operation.conversation_id.not_in(reserved)),
            )
            .order_by(
                case((Operation.conversation_id.in_(held), 1), else_=0).desc(),
                Operation.created_at,
                Operation.queue_position,
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if operation is None:
            return None
        conversation = await session.get(Conversation, operation.conversation_id)
        workspace = await session.get(Sandbox, operation.conversation_id, with_for_update=True)
        if workspace is None and operation.kind != "purge":
            capacity = await session.scalar(select(Worker.capacity).where(Worker.id == worker_id))
            if capacity is None:
                return None
            held_rows = list(await session.scalars(
                select(Sandbox).where(Sandbox.worker_id == worker_id)
                .order_by(Sandbox.last_used_at, Sandbox.created_at)
                .with_for_update()
            ))
            if len(held_rows) >= capacity:
                used = select(func.count()).select_from(Sandbox).where(
                    Sandbox.worker_id == Worker.id,
                ).correlate(Worker).scalar_subquery()
                free_worker = await session.scalar(select(Worker.id).where(
                    Worker.id != worker_id, Worker.heartbeat_at > cutoff, used < Worker.capacity,
                ).limit(1))
                if free_worker is not None:
                    return None
                if not any(row.state == "dying" for row in held_rows):
                    oldest = next((row for row in held_rows if row.state == "idle"), None)
                    if oldest is not None:
                        oldest.state = "dying"
                return None
            workspace = Sandbox(
                conversation_id=operation.conversation_id,
                worker_id=worker_id,
                container_name=sandbox.container_name(operation.conversation_id),
                files=conversation.files,
                imported_skill_ids=conversation.imported_skill_ids,
                uploaded_digests=sorted({info["sha256"] for info in conversation.files.values()}),
            )
            session.add(workspace)
        if workspace is not None:
            workspace.state = "running"
            if operation.kind == "get":
                info = workspace.files.get(operation.payload["path"])
                if info is not None and info["sha256"] not in workspace.uploaded_digests:
                    conversation.storage_dirty = True
        operation.status = "running"
        operation.started_at = datetime.now(UTC)
        operation.worker_id = worker_id
        return operation, workspace


async def schedule(
    sessions: async_sessionmaker, settings: WorkerSettings, storage: Storage,
    worker_id: UUID, tools: dict,
):
    tasks: set[asyncio.Task] = set()
    cleanup = None
    sandbox_cleanup = None
    next_heartbeat = 0.0
    next_expiry = 0.0
    next_cleanup = 0.0
    next_sandboxes = 0.0
    try:
        while True:
            clock = time.monotonic()
            if clock >= next_heartbeat:
                await heartbeat(sessions, worker_id, settings.per_worker_slots, tools)
                await sweep_stale_workers(sessions, settings.worker_stale_seconds)
                next_heartbeat = clock + settings.worker_heartbeat_seconds
            if clock >= next_expiry:
                await expire(sessions, settings.retention_days)
                next_expiry = clock + 30
            if sandbox_cleanup is not None and sandbox_cleanup.done():
                sandbox_cleanup.result()
                sandbox_cleanup = None
            if sandbox_cleanup is None and clock >= next_sandboxes:
                sandbox_cleanup = asyncio.create_task(cleanup_sandboxes(sessions, settings, storage, worker_id))
                next_sandboxes = clock + 5
            for task in tuple(tasks):
                if task.done():
                    tasks.remove(task)
                    task.result()
            if cleanup is not None and cleanup.done():
                cleanup.result()
                cleanup = None
            while len(tasks) < settings.per_worker_slots:
                picked = await claim(sessions, settings.worker_stale_seconds, worker_id)
                if picked is None:
                    break
                operation, workspace = picked
                tasks.add(asyncio.create_task(handle(sessions, settings, storage, operation, workspace)))
            if cleanup is None and clock >= next_cleanup:
                candidate = await begin_cleanup(sessions, settings.worker_stale_seconds)
                if candidate is not None:
                    cleaning_conversation, files = candidate
                    cleanup = asyncio.create_task(
                        clean_objects(sessions, storage, cleaning_conversation, files)
                    )
                next_cleanup = clock + 5
            await asyncio.sleep(0.10)
    finally:
        pending = list(tasks)
        if cleanup is not None:
            pending.append(cleanup)
        if sandbox_cleanup is not None:
            pending.append(sandbox_cleanup)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
