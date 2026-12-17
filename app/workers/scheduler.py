import asyncio
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import aliased

from app.core.config import WorkerSettings
from app.features.conversations.models import Conversation
from app.features.operations.models import Operation, Sandbox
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
) -> tuple[Operation, dict] | None:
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
        held = select(Sandbox.conversation_id).where(Sandbox.worker_id == worker_id)
        operation = await session.scalar(
            select(Operation)
            .where(
                Operation.status == "queued", Operation.available_at <= func.now(), ~prior,
                Operation.conversation_id.not_in(cleaning),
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
        operation.status = "running"
        operation.started_at = datetime.now(UTC)
        operation.worker_id = worker_id
        if operation.kind not in ("purge", "export"):
            conversation.storage_dirty = True
        return operation, conversation.files


async def schedule(
    sessions: async_sessionmaker, settings: WorkerSettings, storage: Storage,
    worker_id: UUID, tools: dict,
):
    tasks: set[asyncio.Task] = set()
    cleanup = None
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
            if clock >= next_sandboxes:
                await cleanup_sandboxes(sessions, settings, worker_id)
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
                operation, files = picked
                tasks.add(asyncio.create_task(handle(sessions, settings, storage, operation, files)))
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
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
