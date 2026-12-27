import base64
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from app.core.config import WorkerSettings
from app.features.operations import jobs, sandbox, service, transfers
from app.features.operations.schemas import validate_path
from app.features.operations.storage import Storage, export_key
from app.features.workspaces.models import Workspace
from app.features.operations.models import Operation
from app.workers import quotas
from app.workers.sandboxes import Pool
from app.workers.workspaces import LocalWorkspace, FileError


def settings(**overrides):
    values = {
        "database_url": "postgresql+asyncpg://nivritcore@db/nivritcore",
        "s3_endpoint_url": "https://example.r2.cloudflarestorage.com",
        "s3_bucket": "testing",
        "s3_access_key_id": "testing",
        "s3_secret_access_key": "testing",
        "transfer_hosts": {"files.example.org"},
    }
    return WorkerSettings(_env_file=None, **(values | overrides))


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.settings = settings()

    def test_wrong_hosts_credentials_and_protocols(self):
        urls = (
            "http://files.example.org/file",
            "https://files.example.org.evil.example/path",
            "https://secret@files.example.org/file",
            "https://files.example.org:8000/file",
            "https://files.example.org/file#fragment",
        )
        for url in urls:
            with self.subTest(url=url), self.assertRaises(transfers.TransferError):
                transfers.target(url, self.settings)

    def test_dns_is_pinned_and_private_addresses_are_rejected(self):
        url = "https://files.example.org/file?signature=abc%2Fdef"
        with patch.object(transfers.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("1.1.1.1", 443))]):
            connection, path = transfers.target(url, self.settings)
        self.assertEqual(connection.address, "1.1.1.1")
        self.assertEqual(connection.host, "files.example.org")
        self.assertEqual(path, "/file?signature=abc%2Fdef")
        with patch.object(transfers.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 443))]):
            with self.assertRaises(transfers.TransferError):
                transfers.target(url, self.settings)

    def test_download_without_length_cannot_cross_limit(self):
        class Response(io.BytesIO):
            def getheader(self, header):
                return None

        with tempfile.TemporaryDirectory() as root, self.assertRaises(ValueError):
            transfers.download(Response(b"abcde"), Path(root) / "file", 4, float("inf"))



class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "workspaces").mkdir()
        (root / "runtime").mkdir()
        self.settings = settings(work_root=root)
        self.storage = Mock(bucket="testing")
        self.enterContext(patch.object(quotas, "assign", return_value={"bytes_used": 0}))
        self.enterContext(patch("app.workers.workspaces.UID", os.getuid()))
        self.workspace = Workspace(id=uuid4(), project_id=10000, state="pending")
        self.local = LocalWorkspace(self.settings, self.workspace)
        self.session_uuid = uuid4()
        self.cwd = self.local.path / "sessions" / str(self.session_uuid)
        with self.local.open(self.session_uuid):
            pass
        self.workspace.state = "active"

    def job(self, kind, **payload):
        op = Operation(id=uuid4(), session_id=self.session_uuid, kind=kind, payload=payload)
        with self.local.open(self.session_uuid) as (fd, _):
            return jobs.file_job(self.settings, self.storage, fd, op)

    def test_local_files_scopes_and_deletion(self):
        self.job("write", path="nested/file", text="text")
        self.job("write", path="shared/file", text="shared", scope="workspace")
        self.job("write", path="MEMORY.md", text="mine", scope="workspace")
        with patch.object(jobs.hashlib, "sha256", side_effect=AssertionError):
            self.assertEqual(self.job("list")["files"], [{"path": "nested/file", "size": 4}])
        self.job("edit", path="nested/file", old_text="text", new_text="new")
        self.assertEqual(self.job("read", path="nested/file")["text"], "new")
        with self.assertRaises(FileError):
            self.job("edit", path="nested/file", old_text="missing", new_text="bad")
        self.assertEqual(self.job("stat", path="nested/file")["file"]["sha256"], hashlib.sha256(b"new").hexdigest())
        self.assertEqual(base64.b64decode(self.job("view", path="nested/file")["content"]), b"new")
        first, self.session_uuid = self.session_uuid, uuid4()
        self.assertEqual(self.job("list")["files"], [])
        self.assertEqual(self.job("read", path=f"sessions/{first}/nested/file", scope="workspace")["text"], "new")
        self.job("write", path="y", text="other")
        self.local.purge(first)
        self.assertFalse(self.cwd.exists())
        self.assertEqual(self.job("read", path="y")["text"], "other")
        self.assertEqual(self.job("read", path="shared/file", scope="workspace")["text"], "shared")
        self.job("remove", path="y")
        self.assertEqual(self.job("list")["files"], [])
        self.assertFalse(self.storage.mock_calls)
        with patch.object(quotas, "clear"):
            self.local.purge(None)
        self.assertFalse(self.local.path.exists())
        with self.assertRaises(FileNotFoundError), self.local.open(first):
            pass

    def test_refuses_unsafe_components_links_and_special_files(self):
        outside = self.settings.work_root / "outside"
        outside.write_text("safe")
        (self.cwd / "link").symlink_to(outside)
        (self.cwd / "parent").symlink_to(outside.parent)
        os.mkfifo(self.cwd / "pipe")
        for path in ("/path", "../outside", "a//b", "a/../b", "a/.", "a\\b"):
            with self.assertRaises(ValueError):
                validate_path(path)
        for path in ("link", "parent/outside", "pipe"):
            for kind in ("read", "write", "edit", "remove"):
                with self.assertRaises((OSError, FileError)):
                    self.job(kind, path=path, text="bad", old_text="safe", new_text="bad")
        self.assertEqual(self.job("list")["files"], [])
        self.local.purge(self.session_uuid)
        self.assertEqual(outside.read_text(), "safe")

    def test_skill_version_cache_and_update(self):
        def stage(settings, prefix, name, target):
            (target / "SKILL.md").write_text(prefix)
        self.storage.stage_skill.side_effect = stage
        with self.local.open(self.session_uuid) as (fd, _):
            for version in ("v1", "v1", "v2"):
                jobs.install_skill(self.settings, self.storage, fd,
                                   {"skill_name": "pdf", "skill_prefix": version})
                self.assertEqual((self.local.path / ".skills/pdf/SKILL.md").read_text(), version)
        self.assertEqual(self.storage.stage_skill.call_count, 2)

    def test_import_and_explicit_export(self):
        with patch.object(jobs, "transfer_file", side_effect=lambda s, url, p: p.write_bytes(b"upload")):
            self.job("import", path="artifact", url="https://files.example.org/file")
        self.storage.put.assert_not_called()
        self.storage.put.side_effect = lambda key, file, size: self.assertEqual(file.read(), b"upload")
        info = self.job("get", path="artifact")["file"]
        self.assertTrue(info["key"].startswith(f"sessions/{self.session_uuid}/"))
        self.storage.put.assert_called_once()

    def test_local_operations_with_exports_disabled(self):
        self.storage = Storage(settings(s3_bucket=None, s3_endpoint_url=None))
        self.job("write", path="local", text="ok")
        with self.assertRaises(FileError) as exc:
            self.job("get", path="local")
        self.assertEqual(exc.exception.code, "export_unavailable")
        self.assertEqual(self.job("read", path="local")["text"], "ok")
        self.assertNotIn("client", self.storage.__dict__)

    def test_quota_failure_prevents_workspace_setup(self):
        with patch.object(quotas, "assign", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.job("write", path="test", text="bad")
        self.assertFalse((self.cwd / "test").exists())

    def test_sandbox_limits_and_persistent_mount(self):
        config = settings(sandbox_memory_bytes=268435456)
        flags = sandbox.sandbox_options(config, uuid4())
        for flag in ("--runtime=runsc", "--network=none", "--read-only", "--security-opt=no-new-privileges",
                     "--memory-swap=268435456", "--label=org.nivritcore.sandbox=true"):
            self.assertIn(flag, flags)
        self.assertTrue(any(flag.startswith("--pids-limit=") for flag in flags))
        self.assertFalse(any(flag.startswith("--tmpfs=/workspace") for flag in flags))
        self.assertTrue(any(flag.startswith("--tmpfs=/tmp") for flag in flags))
        with patch.object(sandbox, "docker") as docker, patch.object(sandbox, "wait_ready"):
            container = sandbox.create(uuid4(), uuid4(), self.local.path, self.settings)
            self.assertIn(f"--mount=type=bind,source={self.local.path},target=/workspace", docker.call_args_list[0].args)
            self.assertFalse(container.input.is_relative_to(self.local.path))

    def test_overlapping_container_is_temporary_and_reuse_is_local(self):
        pool = Pool(self.settings, uuid4())
        def op():
            return Operation(id=uuid4(), session_id=uuid4(), payload={"language": "shell", "code": "true"})
        first, second = Mock(), Mock()
        calls = []
        def run(container, *args):
            calls.append(container)
            if len(calls) == 1:
                pool.run(self.local, op())
            return {"reason": None}
        with (patch.object(sandbox, "create", side_effect=[first, second]),
              patch.object(sandbox, "submit", side_effect=run), patch.object(sandbox, "stop") as stop,
              patch.object(sandbox, "is_running", return_value=True)):
            pool.run(self.local, op())
            pool.run(self.local, op())
            self.assertEqual(calls, [first, second, first])
            stop.assert_called_once_with(second)
            pool.cleanup(drain=True)
            stop.assert_called_with(first)


class StorageTests(unittest.TestCase):
    def test_staging_and_export(self):
        storage = Storage(settings(skills_bucket="skills"))
        prefix = f"skills/{uuid4()}/{uuid4()}/"
        data = b"skill"
        with Stubber(storage.client) as adapter, tempfile.TemporaryDirectory() as root:
            listing = {"Contents": [{"Key": prefix + "SKILL.md", "Size": len(data)}]}
            adapter.add_response("list_objects_v2", listing, {"Bucket": "skills", "Prefix": prefix})
            adapter.add_response("get_object", {"Body": StreamingBody(io.BytesIO(data), len(data))},
                                 {"Bucket": "skills", "Key": prefix + "SKILL.md"})
            storage.stage_skill(settings(), prefix, "pdf", Path(root))
            self.assertEqual((Path(root) / "SKILL.md").read_bytes(), data)
            key = export_key(uuid4(), uuid4())
            adapter.add_response("put_object", {}, {
                "Bucket": "testing", "Key": key, "Body": ANY, "ContentLength": len(data),
            })
            adapter.add_response("delete_object", {}, {"Bucket": "testing", "Key": key})
            storage.put(key, io.BytesIO(data), len(data))
            storage.remove(key)
            adapter.assert_no_pending_responses()


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = Mock(scalar=AsyncMock(), execute=AsyncMock(), get=AsyncMock(), commit=AsyncMock())
        self.config = settings()
        self.session_uuid = Mock(id=uuid4(), workspace_id=uuid4(), state="active")
        self.enterContext(patch.object(service, "resolve_session",
                                       return_value=(Mock(state="active"), self.session_uuid)))
        self.host = self.enterContext(patch.object(service, "require_host", new_callable=AsyncMock))

    async def submit(self, code="pass"):
        return await service.submit(self.session, self.config, "app", "team", "first",
                                    "key", "run", {"language": "python", "code": code})

    async def test_idempotent_retry_works_offline_and_payload_conflicts(self):
        self.session.scalar.side_effect = [None, 0, None, 0]
        first = await self.submit()
        self.session.scalar.side_effect = None
        self.session.scalar.return_value = first
        self.host.side_effect = service.unavailable()
        self.assertIs(await self.submit(), first)
        with self.assertRaises(service.ServiceError) as error:
            await self.submit("other")
        self.assertEqual(error.exception.status, 409)
        self.session.commit.assert_awaited_once()

    async def test_new_session_busy_and_same_session_queued(self):
        self.session.scalar.side_effect = [None, 0, None, 1, None, 1, uuid4()]
        with self.assertRaises(service.ServiceError) as error:
            await self.submit()
        self.assertEqual(error.exception.code, "busy")
        self.assertEqual((await self.submit()).session_id, self.session_uuid.id)
