"""Smoke-test kept-alive sandboxes against Docker and a migrated PostgreSQL database."""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from app.core.config import WorkerSettings  # noqa: E402
from app.core.database import make_engine  # noqa: E402
from app.features.conversations.models import Conversation  # noqa: E402
from app.features.operations import sandbox  # noqa: E402
from app.features.operations.models import Sandbox, Worker  # noqa: E402


def make_settings(database_url: str, work_root: Path) -> WorkerSettings:
    return WorkerSettings(
        _env_file=None,
        database_url=database_url,
        s3_bucket="testing",
        s3_access_key_id="testing",
        s3_secret_access_key="testing",
        s3_endpoint_url="http://127.0.0.1:9",
        work_root=work_root,
        transfer_hosts=set(),
        worker_stale_seconds=60,
    )


def spec(code: str) -> dict:
    return {
        "language": "python",
        "code": code,
        "timeout_seconds": 15,
        "max_file_bytes": 1_000_000,
        "max_saved_bytes": 5_000_000,
        "max_saved_files": 100,
        "max_output_bytes": 65_536,
    }


def docker(*args: str) -> str:
    result = subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def container_id(name: str) -> str:
    return docker("inspect", "--format", "{{.Id}}", name)


def mounts(name: str) -> dict[str, dict]:
    return {
        item["Destination"]: item
        for item in json.loads(docker("inspect", "--format", "{{json .Mounts}}", name))
    }


def container_exists(name: str) -> bool:
    result = subprocess.run(
        ["docker", "inspect", name], capture_output=True, text=True
    )
    return result.returncode == 0


def smoke_name_conflict(settings: WorkerSettings) -> None:
    conversation = uuid4()
    first = sandbox.ensure(uuid4(), conversation, settings)
    try:
        assert sandbox.is_running(first.name), "first container did not start"
        first_id = container_id(first.name)
        docker("stop", "--time=1", first.name)
        assert container_exists(first.name) and not sandbox.is_running(first.name)
        second = sandbox.ensure(uuid4(), conversation, settings)
        assert sandbox.is_running(second.name), "replacement container did not start"
        second_id = container_id(second.name)
        assert second_id != first_id, "a new container should replace the stopped one"
        result = sandbox.submit(second, uuid4(), spec("print('recreated')"), 30)
        assert result["reason"] is None and result["stdout"] == "recreated\n", result
    finally:
        sandbox.stop(first.name)
    assert not container_exists(first.name)
    print("PASS item 1: stopped container replaced without a name conflict")


def smoke_read_only_input(settings: WorkerSettings) -> None:
    conversation = uuid4()
    container = sandbox.ensure(uuid4(), conversation, settings)
    try:
        info = mounts(container.name)
        assert info["/nivrit-input"]["RW"] is False, info["/nivrit-input"]
        assert info["/nivrit-output"]["RW"] is True, info["/nivrit-output"]
        operation = uuid4()
        result = sandbox.submit(
            container,
            operation,
            spec("from pathlib import Path\nPath('/workspace/out.txt').write_text('ok')"),
            30,
        )
        assert result["reason"] is None, result
        assert not (container.input / f"job-{operation}.json").exists()
        assert not (container.output / f"outcome-{operation}.json").exists()
    finally:
        sandbox.stop(container.name)
    print("PASS item 4: /nivrit-input is read-only and job files are removed host-side")


class StubS3(BaseHTTPRequestHandler):
    body = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        b"<Name>testing</Name><Prefix>conversations/</Prefix>"
        b"<KeyCount>0</KeyCount><MaxKeys>1</MaxKeys><IsTruncated>false</IsTruncated>"
        b"</ListBucketResult>"
    )

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args) -> None:
        pass


async def wait_for(predicate, timeout: float, message: str) -> None:
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if await predicate():
            return
        await asyncio.sleep(0.25)
    raise AssertionError(message)


async def smoke_worker_restart(
    settings: WorkerSettings, database_url: str, directory: Path
) -> None:
    engine = make_engine(settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    old_worker, stale_worker = uuid4(), uuid4()
    orphan_conversation, stale_conversation, sweep_conversation = uuid4(), uuid4(), uuid4()
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubS3)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    log_path = directory / "worker.log"
    log = log_path.open("w")
    environment = os.environ | {
        "DATABASE_URL": database_url,
        "S3_BUCKET": "testing",
        "S3_ACCESS_KEY_ID": "testing",
        "S3_SECRET_ACCESS_KEY": "testing",
        "S3_ENDPOINT_URL": f"http://127.0.0.1:{server.server_address[1]}",
        "S3_REGION": "auto",
        "WORK_ROOT": str(settings.work_root),
        "TRANSFER_HOSTS": "[]",
        "WORKER_HEARTBEAT_SECONDS": "2",
    }
    process = None
    try:
        async with sessions.begin() as session:
            session.add_all(
                [
                    Conversation(id=orphan_conversation, application_id="smoke"),
                    Conversation(id=stale_conversation, application_id="smoke"),
                    Conversation(id=sweep_conversation, application_id="smoke"),
                ]
            )
        orphan_container = sandbox.ensure(
            uuid4(), orphan_conversation, settings
        )
        stale_container = sandbox.ensure(
            uuid4(), stale_conversation, settings
        )
        async with sessions.begin() as session:
            now = datetime.now(UTC)
            session.add_all(
                [
                    Worker(
                        id=old_worker, hostname="old", started_at=now, heartbeat_at=now,
                        capacity=1, tools={},
                    ),
                    Worker(
                        id=stale_worker, hostname="stale",
                        started_at=now - timedelta(hours=2),
                        heartbeat_at=now - timedelta(hours=1), capacity=1, tools={},
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Sandbox(
                        conversation_id=orphan_conversation, worker_id=old_worker,
                        container_name=orphan_container.name, state="idle",
                    ),
                    Sandbox(
                        conversation_id=stale_conversation, worker_id=stale_worker,
                        container_name=stale_container.name, state="idle",
                    ),
                ]
            )
        async with sessions.begin() as session:
            await session.execute(
                delete(Worker).where(Worker.id == old_worker)
            )
        assert container_exists(orphan_container.name)
        assert container_exists(stale_container.name)

        process = subprocess.Popen(
            [sys.executable, "-m", "app.worker"],
            cwd=REPO, env=environment, stdout=log, stderr=subprocess.STDOUT,
        )

        async def new_worker_registered() -> bool:
            async with sessions() as session:
                return await session.scalar(
                    select(Worker.id).where(
                        Worker.id.not_in([old_worker, stale_worker])
                    )
                ) is not None

        await wait_for(new_worker_registered, 120, "worker did not register")

        async def startup_done() -> bool:
            if container_exists(orphan_container.name):
                return False
            if container_exists(stale_container.name):
                return False
            async with sessions() as session:
                rows = (
                    await session.scalars(
                        select(Sandbox).where(
                            Sandbox.conversation_id.in_(
                                [orphan_conversation, stale_conversation]
                            )
                        )
                    )
                ).all()
            return not rows

        await wait_for(startup_done, 60, "startup did not stop dead-worker containers")
        print("PASS item 2 startup: deleted-worker and stale-worker containers are gone")

        sweep_container = sandbox.ensure(
            uuid4(), sweep_conversation, settings
        )
        sweep_worker = uuid4()
        async with sessions.begin() as session:
            now = datetime.now(UTC)
            session.add(
                Worker(
                    id=sweep_worker, hostname="sweep", started_at=now - timedelta(hours=2),
                    heartbeat_at=now - timedelta(hours=1), capacity=1, tools={},
                )
            )
            await session.flush()
            session.add(
                Sandbox(
                    conversation_id=sweep_conversation, worker_id=sweep_worker,
                    container_name=sweep_container.name, state="idle",
                )
            )

        async def sweep_done() -> bool:
            if container_exists(sweep_container.name):
                return False
            async with sessions() as session:
                row = await session.get(Sandbox, sweep_conversation)
            return row is None

        await wait_for(sweep_done, 30, "sweep did not stop the dead-worker container")
        print("PASS item 2 sweep: dead-worker container and row removed")
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        log.close()
        server.shutdown()
        server.server_close()
        for conversation in (orphan_conversation, stale_conversation, sweep_conversation):
            sandbox.stop(sandbox.container_name(conversation))
        async with sessions.begin() as session:
            await session.execute(
                delete(Conversation).where(
                    Conversation.id.in_(
                        [orphan_conversation, stale_conversation, sweep_conversation]
                    )
                )
            )
        await engine.dispose()
    if process.returncode not in (0, -15):
        print(log_path.read_text())
        raise AssertionError(f"worker exited with {process.returncode}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database-url", default=os.environ.get("NIVRITCORE_TEST_DATABASE_URL")
    )
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or NIVRITCORE_TEST_DATABASE_URL is required")
    migrations = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO, env=os.environ | {"DATABASE_URL": args.database_url},
        capture_output=True, text=True,
    )
    if migrations.returncode:
        raise SystemExit(migrations.stdout + migrations.stderr)
    directory = Path(tempfile.mkdtemp(prefix="sandbox-smoke-"))
    try:
        settings = make_settings(args.database_url, directory / "work")
        settings.work_root.mkdir(parents=True, mode=0o700)
        smoke_name_conflict(settings)
        smoke_read_only_input(settings)
        await smoke_worker_restart(settings, args.database_url, directory)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        if directory.exists():
            subprocess.run(
                [
                    "docker", "run", "--rm", "--entrypoint", "/bin/sh",
                    "--mount", f"type=bind,source={directory},target=/cleanup",
                    "nivritcore-sandbox:local", "-c", "rm -rf /cleanup/*",
                ],
                capture_output=True,
            )
    print("Sandbox smoke checks passed")


if __name__ == "__main__":
    asyncio.run(main())
