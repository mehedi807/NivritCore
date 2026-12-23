from pathlib import Path
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import WorkerSettings
from app.features.operations import sandbox
from app.features.operations.schemas import validate_path
from app.features.operations.storage import Storage, changed_files, file_info, sha256_file, validate_manifest
from app.features.operations.transfers import TransferError, transfer_file

FILE_EDIT_LIMIT = 1_048_576


class FileError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def collect(path: Path, settings: WorkerSettings) -> dict:
    files = {}
    for item in path.rglob("*"):
        if not item.is_symlink() and item.is_file():
            relative = validate_path(item.relative_to(path).as_posix())
            files[relative] = {"size": item.stat().st_size, "sha256": sha256_file(item)}
    validate_manifest(files, settings)
    return files


def prepare_input(
    settings: WorkerSettings, storage: Storage, conversation_id: UUID, before: dict,
    directory: Path,
) -> None:
    saved = directory / "files"
    saved.mkdir(mode=0o700)
    validate_manifest(before, settings)
    for path, info in before.items():
        storage.restore(conversation_id, info, saved / validate_path(path))


def run_program(
    settings: WorkerSettings, storage: Storage, conversation_id: UUID, operation_id: UUID,
    worker_id: UUID | None, payload: dict, before: dict,
) -> tuple[dict, dict]:
    spec = {
        "language": payload["language"],
        "code": payload["code"],
        "timeout_seconds": settings.max_run_seconds,
        "max_file_bytes": settings.max_file_bytes,
        "max_saved_bytes": settings.max_saved_bytes,
        "max_saved_files": settings.max_saved_files,
        "max_output_bytes": settings.max_output_bytes,
    }

    def prepare(directory: Path) -> None:
        prepare_input(settings, storage, conversation_id, before, directory)

    container = sandbox.ensure(worker_id, conversation_id, settings, prepare)
    result = sandbox.submit(container, operation_id, spec, settings.max_run_seconds + 25)
    if result["reason"] not in (None, "code_error"):
        return result, before
    output = container.output / f"files-{operation_id}"
    try:
        after = collect(output, settings)
    except ValueError:
        result["reason"] = "size_limit"
        return result, before
    if result["reason"] == "code_error" and any(
        info["size"] == settings.max_file_bytes and before.get(path) != info
        for path, info in after.items()
    ):
        result["reason"] = "size_limit"
        return result, before
    existing = {info["sha256"] for info in before.values()}
    for path, info in after.items():
        digest = info["sha256"]
        if digest not in existing:
            storage.put(conversation_id, digest, output / path)
            existing.add(digest)
    return result, after


def edit_file(path: Path, payload: dict) -> None:
    try:
        text = path.read_text(encoding="utf-8", newline="")
    except UnicodeDecodeError:
        raise FileError("invalid_text", "The file is not UTF-8 text") from None
    start = text.find(payload["old_text"])
    if start < 0 or text.find(payload["old_text"], start + 1) >= 0:
        raise FileError("edit_conflict", "Choose original text that matches exactly once in the file")
    end = start + len(payload["old_text"])
    path.write_text(text[:start] + payload["new_text"] + text[end:], encoding="utf-8", newline="")


def process_file(
    settings: WorkerSettings, storage: Storage, conversation_id: UUID,
    kind: str, root: Path, payload: dict, before: dict,
) -> dict:
    path = validate_path(payload["path"])
    original = before.get(path)
    local = root / "file"
    after = before.copy()
    if kind in ("edit", "remove") and original is None:
        raise FileError("file_not_found", "File not found")
    if kind == "remove":
        del after[path]
        return after
    if kind == "write":
        local.write_text(payload["text"], encoding="utf-8", newline="")
    elif kind == "edit":
        if original["size"] > FILE_EDIT_LIMIT:
            raise FileError("size_limit", "Edit files larger than 1 MiB from a code run")
        storage.restore(conversation_id, original, local)
        edit_file(local, payload)
    elif kind == "import":
        transfer_file(settings, payload["url"], local)
    else:
        raise FileError("invalid_operation", "Unknown file operation")
    digest = sha256_file(local)
    after[path] = {"size": local.stat().st_size, "sha256": digest}
    validate_manifest(after, settings)
    if not any(info["sha256"] == digest for info in before.values()):
        storage.put(conversation_id, digest, local)
    return after


def execute(
    settings: WorkerSettings, storage: Storage, conversation_id: UUID, operation_id: UUID,
    kind: str, payload: dict, before: dict, root: Path, worker_id: UUID | None = None,
) -> tuple[dict, dict]:
    result = {"reason": None}
    after = before
    try:
        if kind == "run":
            result, after = run_program(
                settings, storage, conversation_id, operation_id, worker_id, payload, before
            )
        elif kind == "purge":
            storage.prune(conversation_id, {})
            after = {}
        else:
            after = process_file(settings, storage, conversation_id, kind, root, payload, before)
    except FileError as exc:
        result = {"reason": exc.code, "message": str(exc)}
    except TransferError as exc:
        result = {"reason": "transfer_error", "message": str(exc)}
    except ValueError:
        result = {"reason": "size_limit", "message": "The file change exceeds the conversation's storage limits"}
    except sandbox.SandboxError:
        result = {"reason": "sandbox_error", "message": "The sandbox did not return a result"}
    except (BotoCoreError, ClientError, OSError):
        result = {"reason": "storage_error", "message": "Object storage could not complete the file operation"}
    if kind != "purge":
        result["files"] = changed_files(settings, conversation_id, before, after)
    if kind in ("write", "edit", "import") and result["reason"] is None:
        path = payload["path"]
        result["file"] = file_info(settings, conversation_id, path, after[path]).model_dump()
    return result, after
