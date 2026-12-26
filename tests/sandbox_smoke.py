"""Integration check for a disposable PostgreSQL database, ext4 project quotas and runsc."""

import asyncio
import os
import subprocess
import sys
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import WorkerSettings
from app.core.database import make_engine
from app.features.conversations.models import Workspace
from app.features.conversations.service import create_conversation, delete_workspace
from app.features.operations import sandbox, service
from app.features.operations.models import Operation, Worker


async def until(check, seconds=90):
    async with asyncio.timeout(seconds):
        while not (result := await check()):
            await asyncio.sleep(0.15)
        return result


async def smoke():
    settings = WorkerSettings()
    assert settings.database_url.get_secret_value() == os.environ["NIVRITCORE_TEST_DATABASE_URL"]
    assert settings.per_worker_slots == settings.total_worker_slots == 2
    assert not settings.s3_bucket
    root = settings.work_root
    host = UUID((root / "host-id").read_text().strip())
    engine = make_engine(settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    app = "smoke"

    async def create(user):
        async with sessions() as session:
            return await create_conversation(session, settings, app, user)

    async def submit(conversation, kind="run", **payload):
        if kind == "run":
            payload["language"] = "python"
        async with sessions() as session:
            return await service.submit(session, settings, app, conversation.id, str(uuid4()), kind, payload)

    async def wait(operation, reason=None):
        async def outcome():
            async with sessions() as session:
                op = await session.get(Operation, operation.id)
                return op.result if op.status not in service.ACTIVE else None
        result = await until(outcome)
        assert result["reason"] == reason, result
        if operation.kind == "run":
            assert "files" not in result
        return result

    async def registered():
        async with sessions() as session:
            return await session.scalar(select(Worker.id).where(Worker.host_id == host))

    def containers():
        return sandbox.docker("ps", "-a", "--filter", f"label={sandbox.HOST_LABEL}={host}",
                              "--format", "{{.Names}}").stdout.decode().splitlines()

    async def erase(workspace_id):
        async with sessions() as session:
            await delete_workspace(session, app, workspace_id)

        async def removed():
            async with sessions() as session:
                return await session.get(Workspace, workspace_id) is None
        await until(removed)
        assert not (root / "workspaces" / str(workspace_id)).exists()

    def start():
        return subprocess.Popen([sys.executable, "-m", "app.worker"])

    assert not await registered()
    worker = start()
    try:
        original = await until(registered)
        one = await create("one")
        two = await create("one")
        other = await create("two")
        assert one.workspace_id == two.workspace_id != other.workspace_id
        folder = root / "workspaces" / str(one.workspace_id)
        await wait(await submit(one, "write", path="shared/note", scope="workspace", text="hello"))
        assert (await wait(await submit(two, "read", path="shared/note", scope="workspace")))["text"] == "hello"
        await wait(await submit(other, "read", path="shared/note", scope="workspace"), "file_not_found")
        assert not containers()
        await wait(await submit(one, code=f"""
import os
assert os.getcwd() == '/workspace/conversations/{one.id}'
assert os.getuid() == 65532 and not os.access('/nivrit-input', os.R_OK)
assert not os.access('/nivrit-output', os.W_OK)
assert Path('../../shared/note').read_text() == 'hello'
Path('saved').write_text('yes')
raise ValueError()
"""), "code_error")
        warm, = containers()
        await wait(await submit(two, code="open('other', 'w').write('preserved')"))
        assert containers() == [warm]
        sandbox.remove(warm)
        assert (await wait(await submit(one, "read", path="saved")))["text"] == "yes"
        assert not containers()
        slow = await submit(one, code="import time; open('marker','w').write('started'); time.sleep(60)")

        async def started():
            return (folder / "conversations" / str(one.id) / "marker").exists()
        await until(started)
        fast = await submit(two, code="print('independent')")
        assert (await wait(fast))["stdout"].strip() == "independent"
        async with sessions() as session:
            assert (await session.get(Operation, slow.id)).status == "running"
        await wait(slow, "time_limit")
        assert (await wait(await submit(one, "read", path="marker")))["text"] == "started"
        worker.terminate()
        assert await asyncio.to_thread(worker.wait, 90) == 0
        assert not containers()
        try:
            await create("one")
        except service.ServiceError as exc:
            assert exc.code == "workspace_unavailable"
        else:
            raise AssertionError("An offline workspace was reassigned")
        worker = start()
        assert await until(registered) != original
        assert (await create("one")).workspace_id == one.workspace_id
        await wait(await submit(one, code="assert open('saved').read() == 'yes'"))
        # Crash with a command in flight. The replacement must remove its
        # container and report interruption without replaying the command.
        old_registration = await registered()
        interrupted = await submit(one, code="import time; open('attempts','a').write('x'); time.sleep(60)")
        attempts = folder / "conversations" / str(one.id) / "attempts"

        async def in_flight():
            return attempts.exists() and attempts.read_text() == "x"

        await until(in_flight)
        worker.kill()
        await asyncio.to_thread(worker.wait)
        worker = start()

        async def restarted():
            registration = await registered()
            return registration and registration != old_registration

        await until(restarted)
        await wait(interrupted, "interrupted")
        assert attempts.read_text() == "x" and not containers()
        async with sessions() as session:
            await wait(await service.delete_conversation(session, app, one.id))
        assert not (folder / "conversations" / str(one.id)).exists()
        assert (folder / "shared/note").read_text() == "hello"
        await wait(await submit(two, code="assert open('other').read() == 'preserved'"))
        await wait(await submit(other, code="""
import os
assert not Path('/workspace/shared/note').exists()
try:
    for i in range(4):
        with open(str(i), 'wb') as f:
            for j in range(150):
                f.write(b'a' * 1000000)
except OSError as exc:
    import errno
    assert exc.errno in (errno.EDQUOT, errno.ENOSPC), exc
else:
    raise AssertionError('quota not enforced')
"""))
        usage = (await wait(await submit(other, "usage")))["usage"]
        assert 400_000_000 < usage["bytes_used"] <= usage["bytes_limit"]
        assert 0 < usage["inodes_used"] < usage["inodes_limit"]
        await wait(await submit(two, "write", path="independent", text="ok"))
        await erase(other.workspace_id)
        await erase(one.workspace_id)
        assert not containers()
        print("Workspace integration passed")
    finally:
        if worker.poll() is None:
            worker.terminate()
            await asyncio.to_thread(worker.wait, 90)
        sandbox.reconcile(settings, host)
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(smoke())
