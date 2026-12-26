import base64
import errno
import hashlib
import io
import os
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

from app.features.operations.schemas import validate_path
from app.features.operations.storage import CHUNK_BYTES, export_key
from app.features.operations.transfers import transfer_file
from app.workers.workspaces import (
    FileError, directory, ensure_regular, listing, regular, remove_tree, replace,
)

FILE_READ_LIMIT = 1_048_576
IMAGE_READ_LIMIT = 5 * FILE_READ_LIMIT
PURGES = ("purge", "purge_workspace")
TRANSFERS = ("import", "get", *PURGES)


def run_spec(settings, operation):
    return {
        "conversation_id": str(operation.conversation_id),
        "language": operation.payload["language"],
        "code": operation.payload["code"],
        "timeout_seconds": settings.max_run_seconds,
        "max_file_bytes": settings.max_file_bytes,
        "max_output_bytes": settings.max_output_bytes,
    }


def install_skill(settings, storage, root, payload):
    name = validate_path(payload["skill_name"])
    prefix = payload["skill_prefix"]
    if "/" in name:
        raise ValueError("Invalid skill name")
    # The namespace and installed bundles are worker-owned. Only the worker
    # can change the version marker or replace an installed directory.
    with directory(root, [".skills"]) as skills:
        try:
            with directory(skills, [name]) as existing:
                if os.getxattr(existing, "user.nivritcore.source") == prefix.encode():
                    return
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENODATA):
                raise
        with tempfile.TemporaryDirectory(dir=settings.work_root / "runtime") as temporary:
            staged = Path(temporary)
            storage.stage_skill(settings, prefix, name, staged)
            draft = str(uuid4())
            try:
                with directory(skills, [draft], create=True, managed=True) as target:
                    for path in staged.rglob("*"):
                        if not path.is_file():
                            continue
                        parts = path.relative_to(staged).parts
                        with directory(target, parts[:-1], create=True, managed=True) as parent:
                            fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                                         0o644, dir_fd=parent)
                            with os.fdopen(fd, "wb") as output, path.open("rb") as source:
                                shutil.copyfileobj(source, output, CHUNK_BYTES)
                    os.setxattr(target, "user.nivritcore.source", prefix.encode())
                remove_tree(skills, name)
                os.rename(draft, name, src_dir_fd=skills, dst_dir_fd=skills)
            finally:
                remove_tree(skills, draft)


def bounded_read(file, limit):
    data = file.read(limit + 1)
    if len(data) > limit:
        raise FileError("size_limit", "File exceeds the operation size limit")
    return data


def text(data):
    if b"\x00" in data:
        raise FileError("invalid_text", "The file contains NUL characters")
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise FileError("invalid_text", "The file is not UTF-8 text") from None


def metadata(path, data):
    return {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def digest(path, file, limit, copy=None):
    hasher = hashlib.sha256()
    size = 0
    while chunk := file.read(CHUNK_BYTES):
        size += len(chunk)
        if size > limit:
            raise FileError("size_limit", "File exceeds the transfer size limit")
        hasher.update(chunk)
        if copy is not None:
            copy.write(chunk)
    return {"path": path, "size": size, "sha256": hasher.hexdigest()}


def file_job(settings, storage, root, operation):
    kind, payload = operation.kind, operation.payload
    base = [] if payload.get("scope") == "workspace" else ["conversations", str(operation.conversation_id)]
    if kind == "list":
        with directory(root, base) as folder:
            return {"reason": None, "files": sorted(listing(folder), key=lambda item: item["path"])}
    path = validate_path(payload["path"])
    parts = base + path.split("/")
    if kind in ("write", "import", "edit", "remove") and (
        parts[0] == ".skills" or (parts[0] == "conversations" and len(parts) < 3)
    ):
        raise FileError("invalid_path", "Reserved workspace directory")
    if not base and parts[0] == "conversations" and kind in ("write", "import"):
        # Only the workspace manager creates conversation directories.
        with directory(root, parts[:2]) as conversation:
            with directory(conversation, parts[2:-1], create=True) as parent:
                return operate(settings, storage, parent, operation, path, parts[-1])
    with directory(root, parts[:-1], create=kind in ("write", "import")) as parent:
        return operate(settings, storage, parent, operation, path, parts[-1])


def operate(settings, storage, parent, operation, path, name):
    kind, payload = operation.kind, operation.payload
    if kind == "remove":
        ensure_regular(parent, name)
        os.unlink(name, dir_fd=parent)
        return {"reason": None}
    if kind == "import":
        with tempfile.TemporaryDirectory(dir=settings.work_root / "runtime") as temporary:
            staged = Path(temporary) / "import"
            transfer_file(settings, payload["url"], staged)
            with staged.open("rb") as source:
                info = digest(path, source, settings.max_file_bytes)
                source.seek(0)
                replace(parent, name, source)
            return {"reason": None, "file": info}
    if kind in ("edit", "write"):
        if kind == "edit":
            with regular(parent, name) as source:
                original = text(bounded_read(source, FILE_READ_LIMIT))
            old = payload["old_text"]
            start = original.find(old)
            if start < 0 or original.find(old, start + 1) >= 0:
                raise FileError("edit_conflict", "Choose text that matches exactly once")
            data = original.replace(old, payload["new_text"], 1).encode()
        else:
            data = payload["text"].encode()
        if len(data) > settings.max_file_bytes:
            raise FileError("size_limit", "File exceeds the size limit")
        replace(parent, name, io.BytesIO(data))
        return {"reason": None, "file": metadata(path, data)}
    with regular(parent, name) as source:
        if kind == "stat":
            return {"reason": None, "file": digest(path, source, settings.max_file_bytes)}
        if kind == "get":
            if not storage.exports_enabled:
                raise FileError("export_unavailable", "Export storage is not configured")
            # Freeze only the requested artifact so the digest matches the bytes delivered.
            with tempfile.TemporaryFile(dir=settings.work_root / "runtime") as artifact:
                info = digest(path, source, settings.max_file_bytes, artifact)
                artifact.seek(0)
                key = export_key(operation.conversation_id, operation.id)
                storage.put(key, artifact, info["size"])
                return {"reason": None, "file": dict(info, bucket=storage.bucket, key=key)}
        if kind == "view":
            data = bounded_read(source, IMAGE_READ_LIMIT)
            return {"reason": None, "file": metadata(path, data), "encoding": "base64",
                    "content": base64.b64encode(data).decode("ascii")}
        if kind == "read":
            data = bounded_read(source, FILE_READ_LIMIT)
            return {"reason": None, "file": metadata(path, data), "text": text(data)}
    raise FileError("invalid_operation", "Unknown file operation")
