import asyncio
import logging
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import WorkerSettings
from app.features.conversations.models import Conversation
from app.features.operations import jobs
from app.features.operations.models import Operation
from app.features.operations.storage import Storage
from app.features.operations.waits import notify_operations
from app.workers import sandboxes

logger = logging.getLogger("nivritcore.worker")


async def finish(
    sessions: async_sessionmaker, operation: Operation, result: dict, files: dict,
    worker_id: UUID | None = None,
) -> None:
    owner = worker_id if worker_id is not None else operation.worker_id
    async with sessions.begin() as session:
        now = datetime.now(UTC)
        owned = (
            Operation.id == operation.id,
            Operation.status == "running",
            Operation.worker_id == owner,
        )
        if operation.kind == "purge" and result["reason"] is not None:
            updated = await session.scalar(
                update(Operation)
                .where(*owned)
                .values(
                    status="queued", started_at=None, worker_id=None,
                    available_at=now + timedelta(seconds=30),
                )
                .returning(Operation.id)
            )
            if updated is None:
                logger.warning("lost_ownership id=%s", operation.id)
            return
        updated = await session.scalar(
            update(Operation)
            .where(*owned)
            .values(
                status="succeeded" if result["reason"] is None else "failed",
                result=result, payload={}, finished_at=now, worker_id=None,
            )
            .returning(Operation.id)
        )
        if updated is None:
            logger.warning("lost_ownership id=%s", operation.id)
            return
        conversation = await session.get(Conversation, operation.conversation_id, with_for_update=True)
        conversation.files = files
        conversation.last_used_at = now
        if operation.kind == "purge":
            conversation.storage_dirty = False
            await session.execute(
                delete(Operation).where(
                    Operation.conversation_id == conversation.id, Operation.id != operation.id
                )
            )
        await notify_operations(session, (updated,))


def process_job(
    settings: WorkerSettings, storage: Storage, operation: Operation, files: dict,
) -> tuple[dict, dict]:
    with tempfile.TemporaryDirectory(prefix="job-", dir=settings.work_root) as directory:
        return jobs.execute(
            settings, storage, operation.conversation_id, operation.id,
            operation.kind, operation.payload, files, Path(directory), operation.worker_id,
        )


async def handle(
    sessions: async_sessionmaker, settings: WorkerSettings, storage: Storage,
    operation: Operation, before: dict,
) -> None:
    started = time.monotonic()
    worker_id = operation.worker_id
    try:
        if operation.kind == "run" and worker_id is not None:
            await sandboxes.acquire(
                sessions, settings, worker_id, operation.conversation_id
            )
        result, files = await asyncio.to_thread(process_job, settings, storage, operation, before)
    except Exception as exc:
        logger.error("operation_execution_failed type=%s", type(exc).__name__)
        result, files = {"reason": "internal_error"}, before
    finally:
        if worker_id is not None:
            try:
                if operation.kind == "run":
                    await sandboxes.release(sessions, worker_id, operation.conversation_id)
                elif operation.kind in sandboxes.INVALIDATING:
                    await sandboxes.discard(
                        sessions, settings, worker_id, operation.conversation_id
                    )
            except Exception as exc:
                logger.warning("sandbox_release_failed type=%s", type(exc).__name__)
    result.setdefault("duration_ms", round((time.monotonic() - started) * 1000))
    result.setdefault("peak_memory_bytes", None)
    await finish(sessions, operation, result, files)
    logger.info(
        "operation_complete id=%s kind=%s status=%s duration_ms=%s peak_memory_bytes=%s",
        operation.id, operation.kind, result["reason"] or "succeeded",
        result["duration_ms"], result["peak_memory_bytes"],
    )
