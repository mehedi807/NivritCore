import hashlib
from pathlib import Path
from time import monotonic
from urllib.parse import quote
from uuid import UUID

import boto3
from botocore.config import Config

from app.core.config import ServiceSettings, WorkerSettings
from app.features.operations.schemas import FileInfo, FileMetadata, validate_path

CHUNK_BYTES = 262_144


def sha256_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def write_object(body, target: Path, size: int, deadline: float | None = None) -> str:
    total = 0
    hasher = hashlib.sha256()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as file:
            while chunk := body.read(CHUNK_BYTES):
                total += len(chunk)
                if total > size:
                    raise OSError("Saved object does not match its manifest")
                if deadline is not None and monotonic() >= deadline:
                    raise TimeoutError("Skill download timed out")
                hasher.update(chunk)
                file.write(chunk)
    finally:
        body.close()
    if total != size:
        raise OSError("Saved object does not match its manifest")
    return hasher.hexdigest()


def validate_manifest(files: dict, settings: ServiceSettings) -> None:
    if len(files) > settings.max_saved_files:
        raise ValueError("The conversation exceeds its file count limit")
    total = 0
    for path, info in files.items():
        size = info["size"]
        if size > settings.max_file_bytes:
            raise ValueError("A file exceeds the per-file size limit")
        total += size
        parts = path.split("/")
        if any("/".join(parts[:index]) in files for index in range(1, len(parts))):
            raise ValueError("A path is used as both a file and a directory")
    if total > settings.max_saved_bytes:
        raise ValueError("The conversation exceeds its total file size limit")


def object_prefix(conversation_id: UUID) -> str:
    return f"conversations/{conversation_id}/"


def file_info(settings: ServiceSettings, conversation_id: UUID, path: str, info: dict) -> FileInfo:
    key = object_prefix(conversation_id) + info["sha256"]
    endpoint = settings.s3_endpoint_url.rstrip("/")
    url = f"{endpoint}/{quote(settings.s3_bucket, safe='')}/{quote(key)}"
    return FileInfo(path=path, **info, url=url)


def file_metadata(path: str, info: dict) -> dict:
    return FileMetadata(path=path, **info).model_dump()


def changed_files(before: dict, after: dict) -> dict:
    return {
        "created": [
            file_metadata(path, after[path])
            for path in sorted(after.keys() - before.keys())
        ],
        "changed": [
            file_metadata(path, after[path])
            for path in sorted(before.keys() & after.keys()) if before[path] != after[path]
        ],
        "deleted": sorted(before.keys() - after.keys()),
    }


class Storage:
    def __init__(self, settings: WorkerSettings):
        self.bucket = settings.s3_bucket
        self.skills_bucket = settings.skills_bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key_id.get_secret_value(),
            aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
            config=Config(
                signature_version="s3v4",
                connect_timeout=5,
                read_timeout=20,
                retries={"total_max_attempts": 3},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                s3={"addressing_style": "path"},
            ),
        )

    def check(self) -> None:
        self.client.list_objects_v2(Bucket=self.bucket, Prefix="conversations/", MaxKeys=1)

    def open(self, conversation_id: UUID, digest: str):
        response = self.client.get_object(
            Bucket=self.bucket, Key=object_prefix(conversation_id) + digest
        )
        return response["Body"]

    def restore(self, conversation_id: UUID, info: dict, target: Path) -> None:
        body = self.open(conversation_id, info["sha256"])
        if write_object(body, target, info["size"]) != info["sha256"]:
            raise OSError("Saved object does not match its manifest")

    def stage_skill(
        self, settings: WorkerSettings, prefix: str, skill_name: str, target: Path, before: dict
    ) -> None:
        if self.skills_bucket is None:
            raise OSError("Skill storage is not configured")
        skill_dir = f".skills/{skill_name}"
        deadline = monotonic() + settings.transfer_timeout_seconds
        files = {}
        manifest = dict(before)
        pages = self.client.get_paginator("list_objects_v2").paginate(Bucket=self.skills_bucket, Prefix=prefix)
        for page in pages:
            if monotonic() >= deadline:
                raise TimeoutError("Skill download timed out")
            for item in page.get("Contents", []):
                relative = validate_path(item["Key"].removeprefix(prefix))
                path = validate_path(f"{skill_dir}/{relative}")
                if path in manifest:
                    raise ValueError("The skill conflicts with existing workspace files")
                if len(manifest) >= settings.max_saved_files:
                    raise ValueError("The skill exceeds the workspace file count limit")
                files[relative] = item["Size"]
                manifest[path] = {"size": item["Size"]}
        if "SKILL.md" not in files:
            raise OSError("The skill bundle is missing SKILL.md")
        validate_manifest(manifest, settings)

        for relative, size in files.items():
            if monotonic() >= deadline:
                raise TimeoutError("Skill download timed out")
            response = self.client.get_object(Bucket=self.skills_bucket, Key=f"{prefix}{relative}")
            write_object(response["Body"], target / relative, size, deadline)

    def put(self, conversation_id: UUID, digest: str, path: Path) -> None:
        with path.open("rb") as file:
            self.client.put_object(
                Bucket=self.bucket,
                Key=object_prefix(conversation_id) + digest,
                Body=file,
                ContentLength=path.stat().st_size,
            )

    def prune(self, conversation_id: UUID, files: dict) -> None:
        prefix = object_prefix(conversation_id)
        keep = {prefix + info["sha256"] for info in files.values()}
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        )
        for page in pages:
            objects = [{"Key": item["Key"]} for item in page.get("Contents", []) if item["Key"] not in keep]
            if objects:
                result = self.client.delete_objects(
                    Bucket=self.bucket, Delete={"Objects": objects, "Quiet": True}
                )
                if result.get("Errors"):
                    raise OSError("Object storage could not delete all files")
