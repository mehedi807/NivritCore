import hashlib
import base64
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from app.core.config import WorkerSettings
from app.features.operations import jobs, sandbox, service, transfers
from app.features.operations.schemas import validate_path
from app.features.operations.storage import Storage, file_info, validate_manifest
from test_supervisor import supervisor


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


class MemoryStorage:
    def __init__(self):
        self.objects = {}

    def restore(self, conversation_id, info, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.objects[conversation_id, info["sha256"]])

    def put(self, conversation_id, digest, path):
        self.objects[conversation_id, digest] = path.read_bytes()

    def prune(self, conversation_id, files):
        keep = {info["sha256"] for info in files.values()}
        for address in list(self.objects):
            if address[0] == conversation_id and address[1] not in keep:
                del self.objects[address]


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.settings = settings()
        self.storage = MemoryStorage()
        self.conversation_id = uuid4()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        root.chmod(0o755)
        self.container = sandbox.Sandbox(self.conversation_id, "test", root / "in", root / "out")
        self.workspace = root / "workspace"
        self.scratch = root / "tmp"
        for path in (self.container.input, self.container.output, self.workspace, self.scratch):
            path.mkdir()
        self.baseline = None
        self.snapshot_id = None
        self.uploaded = set()
        self.initialized = False
        self.manifest = {}
        patches = [
            patch.object(supervisor, "INPUT", self.container.input),
            patch.object(supervisor, "OUTPUT", self.container.output),
            patch.object(supervisor, "WORKSPACE", self.workspace),
            patch.object(supervisor, "TMP", self.scratch),
            patch.object(supervisor, "UID", os.getuid()),
            patch.dict(supervisor.COMMANDS, {"python": [sys.executable, "-"]}),
            patch.object(sandbox, "ensure", side_effect=self.ensure),
            patch.object(sandbox, "handle", return_value=self.container),
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(sandbox, "submit", side_effect=self.submit),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def ensure(self, worker_id, conversation_id, settings, prepare, snapshot_id=None):
        if not self.initialized:
            prepare(self.container.input)
            supervisor.restore(self.container.input / "files")
            self.initialized = True
        return self.container

    def submit(self, container, operation_id, spec, timeout):
        spec = dict(spec, operation_id=str(operation_id))
        request = container.input / f"job-{operation_id}.json"
        request.write_text(json.dumps(spec))
        self.baseline = supervisor.process_job(request, spec, self.baseline)
        return json.loads((container.output / f"outcome-{operation_id}.json").read_text())

    def job(self, kind, payload):
        operation_id = uuid4()
        result, files = jobs.execute(
            self.settings, self.storage, self.conversation_id, operation_id,
            kind, payload, self.manifest, snapshot_id=self.snapshot_id,
            uploaded_digests=self.uploaded,
        )
        if kind in jobs.MUTATING and result["reason"] in (None, "code_error"):
            self.snapshot_id = operation_id
        if kind == "get" and result["reason"] is None:
            self.uploaded.add(result["file"]["sha256"])
        self.manifest = files
        return result, files

    def test_write_edit_read_list_get_remove_and_purge(self):
        result, saved = self.job("write", {"path": "docs/file.txt", "text": "hello\r\n"})
        created = result["file"]
        self.assertEqual(created, {
            "path": "docs/file.txt", "size": 7,
            "sha256": hashlib.sha256(b"hello\r\n").hexdigest(),
        })
        self.assertEqual(result["files"]["created"], [created])
        repeated, _ = self.job("write", {"path": "docs/file.txt", "text": "hello\r\n"})
        self.assertEqual(repeated["files"]["created"], [])
        self.assertEqual(repeated["files"]["changed"], [])
        result, _ = self.job("edit", {"path": "docs/file.txt", "old_text": "hello\r\n", "new_text": "hi\n"})
        self.assertEqual(result["files"]["changed"], [result["file"]])
        self.assertEqual(self.job("read", {"path": "docs/file.txt"})[0]["text"], "hi\n")
        self.assertEqual(self.job("list", {})[0]["files"], [result["file"]])
        self.assertEqual(self.storage.objects, {})
        exported, _ = self.job("get", {"path": "docs/file.txt"})
        digest = result["file"]["sha256"]
        self.assertEqual(exported["file"]["url"], f"https://example.r2.cloudflarestorage.com/testing/conversations/{self.conversation_id}/{digest}")
        self.assertEqual(self.storage.objects[self.conversation_id, digest], b"hi\n")
        with patch.object(self.storage, "put", wraps=self.storage.put) as put:
            self.job("get", {"path": "docs/file.txt"})
            put.assert_not_called()
        result, empty = self.job("remove", {"path": "docs/file.txt"})
        self.assertEqual(empty, {})
        self.assertEqual(result["files"]["deleted"], ["docs/file.txt"])
        other = uuid4()
        self.storage.objects[other, "digest"] = b"private"
        result, _ = self.job("purge", {})
        self.assertIsNone(result["reason"])
        self.assertEqual(self.storage.objects, {(other, "digest"): b"private"})

    def test_failed_edit_preserves_manifest(self):
        _, saved = self.job("write", {"path": "file.txt", "text": "aaa"})
        result, unchanged = self.job("edit", {"path": "file.txt", "old_text": "aa", "new_text": "b"})
        self.assertEqual(result["reason"], "edit_conflict")
        self.assertEqual(saved, unchanged)
        self.assertNotIn("file", result)
        self.assertEqual(self.job("read", {"path": "file.txt"})[0]["text"], "aaa")

    def test_skill_is_staged_under_name_and_cached_by_name_and_prefix(self):
        prefix = f"skills/{uuid4()}/{uuid4()}/"
        def stage(settings, requested_prefix, name, target, before):
            self.assertEqual((requested_prefix, name), (prefix, "pdf"))
            (target / "scripts").mkdir(parents=True)
            (target / "SKILL.md").write_text("skill")
            (target / "scripts" / "extract.py").write_text("data")

        payload = {"language": "python", "code": "pass", "skill_name": "pdf", "skill_prefix": prefix}
        with patch.object(self.storage, "stage_skill", side_effect=stage, create=True) as download:
            result, files = self.job("run", payload)
            self.assertIsNone(result["reason"], result)
            self.assertIn(".skills/pdf/scripts/extract.py", files)
            identity = result["imported_skill_id"]
            self.assertEqual(identity, f"pdf:{prefix}")
            result, _ = jobs.execute(
                self.settings, self.storage, self.conversation_id, uuid4(), "run", payload, files,
                snapshot_id=self.snapshot_id, imported_skill_ids=[identity],
            )
            self.assertIsNone(result["reason"], result)
            download.assert_called_once()

    def test_import_is_local(self):
        def download(settings, url, path):
            path.write_bytes(b"imported")
        with patch.object(jobs, "transfer_file", side_effect=download):
            result, _ = self.job("import", {"path": "upload.txt", "url": "https://files.example.org/file"})
        self.assertIsNone(result["reason"])
        self.assertEqual(result["files"]["created"], [result["file"]])
        self.assertEqual(self.job("read", {"path": "upload.txt"})[0]["text"], "imported")
        self.assertEqual(self.storage.objects, {})

    def test_image_view_returns_local_bytes(self):
        image = b"\x89PNG\r\n\x1a\nexample"
        with patch.object(jobs, "transfer_file", side_effect=lambda settings, url, path: path.write_bytes(image)):
            self.job("import", {"path": "image.png", "url": "https://files.example.org/image"})
        result, _ = self.job("view", {"path": "image.png"})
        self.assertEqual(result["encoding"], "base64")
        self.assertEqual(base64.b64decode(result["content"]), image)
        self.assertNotIn("url", result["file"])
        self.assertEqual(self.storage.objects, {})

    def test_run_restores_checkpoint_and_keeps_changes_local(self):
        content = b"before"
        digest = hashlib.sha256(content).hexdigest()
        self.storage.objects[self.conversation_id, digest] = content
        self.manifest = {"file.txt": {"size": len(content), "sha256": digest}}
        self.uploaded = {digest}
        result, after = self.job("run", {"language": "python", "code": "from pathlib import Path; assert Path('file.txt').read_text() == 'before'; Path('file.txt').write_text('after'); raise ValueError()"})
        self.assertEqual(result["reason"], "code_error")
        self.assertEqual(result["files"]["changed"], [{"path": "file.txt", **after["file.txt"]}])
        self.assertEqual(self.storage.objects, {(self.conversation_id, digest): content})
        self.assertEqual(self.job("read", {"path": "file.txt"})[0]["text"], "after")

    def test_failed_run_keeps_previous_files(self):
        _, saved = self.job("write", {"path": "file.txt", "text": "before"})
        with patch.object(sandbox, "submit", return_value={"reason": "memory_limit"}):
            result, after = self.job("run", {"language": "python", "code": "example"})
        self.assertEqual(result["reason"], "memory_limit")
        self.assertEqual(saved, after)

    def test_file_paths_and_manifest_limits(self):
        for path in ("", "../file", "a//b", "/file", "a/./b", "a\\b", "a\n", "a/" + "x" * 256):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_path(path)
        self.assertEqual(validate_path("বাংলা/report.txt"), "বাংলা/report.txt")
        limits = settings(max_file_bytes=4, max_saved_bytes=6)
        for manifest in (
            {"a": {"size": 5}},
            {"a": {"size": 4}, "b": {"size": 3}},
            {"a": {"size": 1}, "a/b": {"size": 1}},
        ):
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                validate_manifest(manifest, limits)

    def test_sandbox_flags(self):
        conversation = uuid4()
        flags = sandbox.sandbox_options(self.settings, conversation)
        self.assertIn("--runtime=runsc", flags)
        self.assertIn("--network=none", flags)
        self.assertIn("--read-only", flags)
        self.assertIn("--security-opt=no-new-privileges", flags)
        self.assertIn("--memory-swap=1073741824", flags)
        self.assertIn("--label=org.nivritcore.sandbox=true", flags)
        self.assertIn(f"--label=org.nivritcore.conversation={conversation}", flags)
        self.assertTrue(any(flag.startswith("--pids-limit=") for flag in flags))
        self.assertTrue(any(flag.startswith("--tmpfs=/workspace") for flag in flags))
        self.assertTrue(any(flag.startswith("--tmpfs=/tmp") for flag in flags))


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


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.conversation_id = uuid4()
        self.conversation = SimpleNamespace(state="active", last_used_at=datetime.now(UTC))
        self.session = SimpleNamespace(
            scalar=AsyncMock(return_value=None),
            execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
            add=Mock(),
            commit=AsyncMock(),
        )
        self.settings = settings()
        queue = patch.object(service, "lock_queue", new_callable=AsyncMock)
        conversation = patch.object(service, "find_conversation", return_value=self.conversation)
        worker = patch.object(service, "worker_available", new_callable=AsyncMock, return_value=True)
        queue.start()
        conversation.start()
        worker.start()
        self.addCleanup(queue.stop)
        self.addCleanup(conversation.stop)
        self.addCleanup(worker.stop)

    async def submit(self, code="print(1)"):
        return await service.submit(
            self.session, self.settings, "backend", self.conversation_id, "same-key",
            "run", {"language": "python", "code": code},
        )

    async def test_idempotent_retry_survives_worker_unavailability(self):
        first = await self.submit()
        self.session.scalar.return_value = first
        with patch.object(service, "worker_available", new=AsyncMock(return_value=False)):
            self.assertIs(await self.submit(), first)
        self.session.commit.assert_awaited_once()
        with self.assertRaises(service.ServiceError) as error:
            await self.submit("print(2)")
        self.assertEqual(error.exception.status, 409)

    async def test_same_conversation_waits_and_another_conversation_is_busy(self):
        self.session.execute.return_value = SimpleNamespace(all=lambda: [(uuid4(), 1)])
        with self.assertRaises(service.ServiceError) as error:
            await self.submit()
        self.assertEqual(error.exception.code, "busy")
        self.assertIsNotNone(error.exception.retry_after)
        self.session.execute.return_value = SimpleNamespace(all=lambda: [(self.conversation_id, 1)])
        self.assertEqual((await self.submit()).conversation_id, self.conversation_id)

    async def test_expiry_does_not_reopen_conversation(self):
        self.conversation.last_used_at -= timedelta(days=self.settings.retention_days + 1)
        with self.assertRaises(service.ServiceError) as error:
            await self.submit()
        self.assertEqual(error.exception.status, 410)
        self.assertEqual(error.exception.code, "conversation_expired")
        self.session.add.assert_not_called()


class StorageTests(unittest.TestCase):
    def test_skill_download_uses_prefix_and_checks_named_workspace_paths(self):
        storage = Storage(settings(skills_bucket="skills"))
        prefix = f"skills/{uuid4()}/{uuid4()}/"
        data = b"skill"
        with Stubber(storage.client) as adapter, tempfile.TemporaryDirectory() as root:
            listing = {"Contents": [{"Key": prefix + "SKILL.md", "Size": len(data)}]}
            params = {"Bucket": "skills", "Prefix": prefix}
            adapter.add_response("list_objects_v2", listing, params)
            adapter.add_response("get_object", {"Body": StreamingBody(io.BytesIO(data), len(data))},
                                 {"Bucket": "skills", "Key": prefix + "SKILL.md"})
            storage.stage_skill(settings(), prefix, "pdf", Path(root) / "staged", {})
            self.assertEqual((Path(root) / "staged" / "SKILL.md").read_bytes(), data)
            adapter.add_response("list_objects_v2", listing, params)
            with self.assertRaisesRegex(ValueError, "conflicts"):
                storage.stage_skill(settings(), prefix, "pdf", Path(root) / "other", {
                    ".skills/pdf/SKILL.md": {"size": len(data)},
                })
            adapter.assert_no_pending_responses()

    def test_s3_upload_restore_and_purge_share_tenant_prefix(self):
        storage = Storage(settings(s3_endpoint_url="https://example.r2.cloudflarestorage.com"))
        conversation = uuid4()
        data = b"test file"
        digest = hashlib.sha256(data).hexdigest()
        prefix = f"conversations/{conversation}/"
        key = prefix + digest
        reference = file_info(settings(), conversation, "test.txt", {"size": len(data), "sha256": digest})
        self.assertEqual(reference.url, f"https://example.r2.cloudflarestorage.com/testing/{key}")
        with Stubber(storage.client) as adapter, tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source"
            destination = Path(root) / "restored"
            source.write_bytes(data)
            adapter.add_response("put_object", {}, {
                "Bucket": "testing", "Key": key, "Body": ANY, "ContentLength": len(data),
            })
            adapter.add_response(
                "get_object", {"Body": StreamingBody(io.BytesIO(data), len(data))},
                {"Bucket": "testing", "Key": key},
            )
            adapter.add_response(
                "list_objects_v2", {"Contents": [{"Key": key}]},
                {"Bucket": "testing", "Prefix": prefix},
            )
            adapter.add_response("delete_objects", {}, {
                "Bucket": "testing", "Delete": {"Objects": [{"Key": key}], "Quiet": True},
            })
            storage.put(conversation, digest, source)
            storage.restore(conversation, {"size": len(data), "sha256": digest}, destination)
            storage.prune(conversation, {})
            self.assertEqual(destination.read_bytes(), data)
            adapter.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
