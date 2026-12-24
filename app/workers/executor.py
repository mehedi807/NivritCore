import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import WorkerSettings
from app.features.conversations.models import Conversation
from app.features.operations import jobs, sandbox
from app.features.operations.models import Operation, Sandbox
from app.features.operations.service import lock_queue
from app.features.operations.storage import Storage
from app.features.operations.waits import notify_operations
from app.workers import sandboxes

logger = logging.getLogger("nivritcore.worker")


async def finish(
    sessions: async_sessionmaker, operation: Operation, result: dict, files: dict,
    worker_id: UUID | None = None,
) -> None:
    imported_skill_id = result.pop("imported_skill_id", None)
    owner = worker_id if worker_id is not None else operation.worker_id
    async with sessions.begin() as session:
        await lock_queue(session)
        now = datetime.now(UTC)
        owned = (
            Operation.id == operation.id,
            Operation.status == "running",
            Operation.worker_id == owner,
        )
        retry_purge = operation.kind == "purge" and result["reason"] is not None
        if retry_purge:
            values = {"status": "queued", "started_at": None, "worker_id": None,
                      "available_at": now + timedelta(seconds=30)}
        else:
            values = {"status": "succeeded" if result["reason"] is None else "failed",
                      "result": result, "payload": {}, "finished_at": now, "worker_id": None}
        updated = await session.scalar(update(Operation).where(*owned).values(**values).returning(Operation.id))
        if updated is None:
            logger.warning("lost_ownership id=%s", operation.id)
            return
        conversation = await session.get(Conversation, operation.conversation_id, with_for_update=True)
        workspace = await session.get(Sandbox, operation.conversation_id, with_for_update=True)
        conversation.last_used_at = now
        if operation.kind == "purge" and not retry_purge:
            conversation.files = {}
            conversation.imported_skill_ids = []
            conversation.storage_dirty = False
            if workspace is not None:
                await session.delete(workspace)
            await session.execute(delete(Operation).where(
                Operation.conversation_id == conversation.id, Operation.id != operation.id,
            ))
        elif workspace is not None and workspace.worker_id == owner:
            if operation.kind in jobs.MUTATING and result["reason"] in (None, "code_error"):
                workspace.files = files
                workspace.snapshot_id = operation.id
                if imported_skill_id is not None:
                    workspace.imported_skill_ids = sorted({*workspace.imported_skill_ids, imported_skill_id})
            if operation.kind == "get" and result["reason"] is None:
                digest = result["file"]["sha256"]
                if digest not in workspace.uploaded_digests:
                    workspace.uploaded_digests = sorted({*workspace.uploaded_digests, digest})
                    conversation.storage_dirty = True
            workspace.state = "idle"
            workspace.last_used_at = now
        if not retry_purge:
            await notify_operations(session, (updated,))


def process_job(
    settings: WorkerSettings, storage: Storage, operation: Operation, workspace: Sandbox | None,
) -> tuple[dict, dict]:
    if operation.kind == "purge" and workspace is not None:
        sandbox.stop(sandboxes.handle(settings, workspace))
    return jobs.execute(
        settings, storage, operation.conversation_id, operation.id,
        operation.kind, operation.payload, workspace.files if workspace is not None else {},
        operation.worker_id, workspace.snapshot_id if workspace is not None else None,
        set(workspace.uploaded_digests) if workspace is not None else set(),
        workspace.imported_skill_ids if workspace is not None else (),
    )


async def handle(
    sessions: async_sessionmaker, settings: WorkerSettings, storage: Storage,
    operation: Operation, workspace: Sandbox | None,
) -> None:
    started = time.monotonic()
    try:
        result, files = await asyncio.to_thread(process_job, settings, storage, operation, workspace)
    except Exception as exc:
        logger.error("operation_execution_failed type=%s", type(exc).__name__)
        result, files = {"reason": "internal_error"}, workspace.files if workspace is not None else {}
    result.setdefault("duration_ms", round((time.monotonic() - started) * 1000))
    result.setdefault("peak_memory_bytes", None)
    await finish(sessions, operation, result, files)
    logger.info(
        "operation_complete id=%s kind=%s status=%s duration_ms=%s peak_memory_bytes=%s",
        operation.id, operation.kind, result["reason"] or "succeeded",
        result["duration_ms"], result["peak_memory_bytes"],
    )
