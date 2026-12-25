import base64
import shutil
from collections.abc import Collection
from pathlib import Path
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import WorkerSettings
from app.features.operations import sandbox
from app.features.operations.schemas import validate_path
from app.features.operations.storage import (
    Storage, changed_files, file_info, file_metadata, sha256_file, validate_manifest,
)
from app.features.operations.transfers import TransferError, transfer_file

FILE_READ_LIMIT = 1_048_576
IMAGE_READ_LIMIT = 5 * 1_048_576
MUTATING = frozenset({"run", "write", "edit", "remove", "import"})


class FileError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def collect(path: Path, settings: WorkerSettings) -> dict:
    if not path.is_dir():
        raise OSError("Sandbox snapshot is missing")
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


def snapshot_path(container: sandbox.Sandbox, snapshot_id: UUID | None) -> Path:
    if snapshot_id is None:
        return container.input / "files"
    return container.output / f"files-{snapshot_id}"


def change_workspace(
    settings: WorkerSettings, storage: Storage, container: sandbox.Sandbox, operation_id: UUID,
    kind: str, payload: dict, before: dict, imported_skill_ids: Collection[str],
) -> tuple[dict, dict]:
    spec = {
        "kind": kind,
        **payload,
        "timeout_seconds": settings.max_run_seconds,
        "max_file_bytes": settings.max_file_bytes,
        "max_saved_bytes": settings.max_saved_bytes,
        "max_saved_files": settings.max_saved_files,
        "max_output_bytes": settings.max_output_bytes,
    }
    skill_prefix = spec.pop("skill_prefix", None)
    skill_name = spec.pop("skill_name", None)
    staged = container.input / f"import-{operation_id}"
    staged_skill = container.input / f"skill-{operation_id}"
    try:
        if kind == "import":
            transfer_file(settings, spec.pop("url"), staged)
        if skill_prefix is not None:
            skill_id = f"{skill_name}:{skill_prefix}"
            if skill_id not in imported_skill_ids:
                try:
                    storage.stage_skill(settings, skill_prefix, skill_name, staged_skill, before)
                except (BotoCoreError, ClientError, OSError) as exc:
                    raise FileError("skill_import_error", "Could not download the skill from R2") from exc
                except ValueError as exc:
                    raise FileError("skill_import_error", str(exc)) from exc
                spec["staged_skill_id"] = skill_id
                spec["staged_skill_name"] = skill_name
        result = sandbox.submit(container, operation_id, spec, settings.max_run_seconds + 25)
    finally:
        if kind == "import":
            staged.unlink(missing_ok=True)
        if staged_skill.is_dir():
            shutil.rmtree(staged_skill)
    if result["reason"] not in (None, "code_error"):
        return result, before
    return result, collect(snapshot_path(container, operation_id), settings)


def read_workspace(
    settings: WorkerSettings, storage: Storage, conversation_id: UUID, kind: str,
    payload: dict, files: dict, source: Path, uploaded_digests: set[str],
) -> dict:
    if kind == "list":
        return {"reason": None, "files": [file_metadata(path, info) for path, info in sorted(files.items())]}
    path = validate_path(payload["path"])
    info = files.get(path)
    if info is None:
        raise FileError("file_not_found", "File not found")
    local = source / path
    result = {"reason": None, "file": file_metadata(path, info)}
    if kind == "get":
        if info["sha256"] not in uploaded_digests:
            storage.put(conversation_id, info["sha256"], local)
        result["file"] = file_info(settings, conversation_id, path, info).model_dump()
    elif kind == "read":
        if info["size"] > FILE_READ_LIMIT:
            raise FileError("size_limit", "Read files larger than 1 MiB using run_code")
        try:
            result["text"] = local.read_text(encoding="utf-8", newline="")
        except UnicodeDecodeError:
            raise FileError("invalid_text", "The file is not UTF-8 text") from None
        if "\x00" in result["text"]:
            raise FileError("invalid_text", "The file contains NUL characters")
    elif kind == "view":
        if info["size"] > IMAGE_READ_LIMIT:
            raise FileError("size_limit", "Resize images larger than 5 MiB using run_code")
        result["encoding"] = "base64"
        result["content"] = base64.b64encode(local.read_bytes()).decode("ascii")
    else:
        raise FileError("invalid_operation", "Unknown file operation")
    return result


def execute(
    settings: WorkerSettings, storage: Storage, conversation_id: UUID, operation_id: UUID,
    kind: str, payload: dict, before: dict, worker_id: UUID | None = None,
    snapshot_id: UUID | None = None, uploaded_digests: set[str] | None = None,
    imported_skill_ids: Collection[str] = (),
) -> tuple[dict, dict]:
    result = {"reason": None}
    after = before
    try:
        if kind == "purge":
            storage.prune(conversation_id, {})
            return result, {}

        def prepare(directory: Path) -> None:
            prepare_input(settings, storage, conversation_id, before, directory)

        if snapshot_id is not None and kind not in MUTATING:
            container = sandbox.handle(settings, conversation_id)
        else:
            container = sandbox.ensure(worker_id, conversation_id, settings, prepare, snapshot_id)
        if kind in MUTATING:
            result, after = change_workspace(
                settings, storage, container, operation_id, kind, payload, before, imported_skill_ids
            )
        else:
            result = read_workspace(
                settings, storage, conversation_id, kind, payload, before,
                snapshot_path(container, snapshot_id), uploaded_digests or set(),
            )
    except FileError as exc:
        result = {"reason": exc.code, "message": str(exc)}
    except TransferError as exc:
        result = {"reason": "transfer_error", "message": str(exc)}
    except ValueError:
        result = {"reason": "size_limit", "message": "The file change exceeds the conversation's storage limits"}
    except sandbox.SandboxError:
        result = {"reason": "sandbox_error", "message": "The sandbox did not return a result"}
    except (BotoCoreError, ClientError, OSError):
        result = {"reason": "storage_error", "message": "The file operation could not be completed"}
    if kind in MUTATING:
        result["files"] = changed_files(before, after)
        if kind in ("write", "edit", "import") and result["reason"] is None:
            path = payload["path"]
            result["file"] = file_metadata(path, after[path])
    return result, after
