import asyncio
import errno
import logging
import time
from datetime import UTC, datetime, timedelta

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import delete, select, update

from app.features.conversations.models import Conversation, Workspace
from app.features.operations import jobs, sandbox
from app.features.operations.models import Operation
from app.features.operations.service import lock_queue
from app.features.operations.storage import export_key
from app.features.operations.transfers import TransferError
from app.features.operations.waits import notify_operations
from app.workers.workspaces import FileError, LocalWorkspace

logger = logging.getLogger("nivritcore.worker")


async def finish(sessions, operation, result):
    async with sessions.begin() as session:
        await lock_queue(session)
        now = datetime.now(UTC)
        retry = operation.kind in jobs.PURGES and result["reason"] is not None
        if retry:
            values = dict(status="queued", started_at=None, worker_id=None,
                          available_at=now + timedelta(seconds=30))
        else:
            values = dict(status="succeeded" if result["reason"] is None else "failed",
                          result=result, payload={}, finished_at=now, worker_id=None)
        if operation.kind == "get" and result["reason"] in (
            "file_not_found", "invalid_path", "size_limit", "export_unavailable",
        ):
            values["export_until"] = None
        updated = await session.scalar(
            update(Operation).where(
                Operation.id == operation.id, Operation.status == "running",
                Operation.worker_id == operation.worker_id,
            ).values(**values).returning(Operation.id)
        )
        if updated is None:
            logger.warning("lost_ownership id=%s", operation.id)
            return
        if retry:
            return
        if operation.kind == "purge_workspace":
            workspace_id = select(Conversation.workspace_id).where(
                Conversation.id == operation.conversation_id
            ).scalar_subquery()
            await session.execute(delete(Workspace).where(
                Workspace.id == workspace_id, Workspace.state == "deleting",
            ))
        elif operation.kind == "purge":
            await session.execute(delete(Operation).where(
                Operation.conversation_id == operation.conversation_id, Operation.id != operation.id,
                Operation.finished_at.is_not(None),
            ))
        await notify_operations(session, (updated,))


async def purge(sessions, storage, pool, local, operation):
    entire = operation.kind == "purge_workspace"
    if entire:
        await asyncio.to_thread(pool.cleanup, workspace_id=local.workspace.id)
    await asyncio.to_thread(local.purge, None if entire else operation.conversation_id)
    condition = (Conversation.workspace_id == local.workspace.id if entire
                 else Conversation.id == operation.conversation_id)
    async with sessions() as session:
        exports = (await session.execute(
            select(Operation.conversation_id, Operation.id).join(Conversation)
            .where(condition, Operation.export_until.is_not(None))
        )).all()
    for conversation_id, op_id in exports:
        await asyncio.to_thread(storage.remove, export_key(conversation_id, op_id))
    return {"reason": None}


async def process(sessions, settings, storage, pool, operation, workspace):
    local = LocalWorkspace(settings, workspace)
    if operation.kind in jobs.PURGES:
        return await purge(sessions, storage, pool, local, operation)
    conversation = None if operation.kind == "usage" else operation.conversation_id
    if workspace.state == "pending":
        def allocate():
            with local.open(None):
                pass

        await asyncio.to_thread(allocate)
        async with sessions.begin() as session:
            activated = await session.scalar(update(Workspace).where(
                Workspace.id == workspace.id, Workspace.state == "pending",
            ).values(state="active").returning(Workspace.id))
        if not activated:
            return {"reason": "workspace_deleted"}
        workspace.state = "active"

    def execute():
        with local.open(conversation) as (root, usage):
            if operation.kind == "usage":
                return {"reason": None, "usage": usage}
            if operation.kind == "run":
                if "skill_prefix" in operation.payload:
                    try:
                        jobs.install_skill(settings, storage, root, operation.payload)
                    except (OSError, ValueError, BotoCoreError, ClientError):
                        raise FileError("skill_import_error", "Could not install the skill") from None
                return pool.run(local, operation)
            return jobs.file_job(settings, storage, root, operation)

    return await asyncio.to_thread(execute)


async def handle(sessions, settings, storage, pool, operation, workspace):
    started = time.monotonic()
    try:
        result = await process(sessions, settings, storage, pool, operation, workspace)
    except FileError as exc:
        result = {"reason": exc.code, "message": str(exc)}
    except TransferError as exc:
        result = {"reason": "transfer_error", "message": str(exc)}
    except FileNotFoundError:
        result = {"reason": "file_not_found"}
    except (NotADirectoryError, IsADirectoryError, FileExistsError):
        result = {"reason": "invalid_path"}
    except ValueError:
        result = {"reason": "size_limit"}
    except sandbox.SandboxError:
        result = {"reason": "sandbox_error"}
    except OSError as exc:
        if exc.errno in (errno.EDQUOT, errno.ENOSPC):
            logger.warning("quota_or_disk_full workspace=%s errno=%s", workspace.id, exc.errno)
            result = {"reason": "size_limit"}
        elif exc.errno == errno.ELOOP:
            result = {"reason": "invalid_path"}
        else:
            logger.error("workspace_io_error workspace=%s errno=%s", workspace.id, exc.errno)
            result = {"reason": "storage_error"}
    except (BotoCoreError, ClientError):
        result = {"reason": "storage_error"}
    except Exception as exc:
        logger.error("operation_execution_failed type=%s", type(exc).__name__)
        result = {"reason": "internal_error"}
    result.setdefault("duration_ms", round((time.monotonic() - started) * 1000))
    result.setdefault("peak_memory_bytes", None)
    await finish(sessions, operation, result)
    logger.info(
        "operation_complete id=%s kind=%s status=%s duration_ms=%s peak_memory_bytes=%s",
        operation.id, operation.kind, result["reason"] or "succeeded",
        result["duration_ms"], result["peak_memory_bytes"],
    )
