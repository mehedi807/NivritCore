import hashlib
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

import boto3
from botocore.config import Config

from app.core.config import ServiceSettings, WorkerSettings
from app.features.operations.schemas import FileInfo

CHUNK_BYTES = 262_144


def sha256_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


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


def changed_files(settings: ServiceSettings, conversation_id: UUID, before: dict, after: dict) -> dict:
    return {
        "created": [
            file_info(settings, conversation_id, path, after[path]).model_dump()
            for path in sorted(after.keys() - before.keys())
        ],
        "changed": [
            file_info(settings, conversation_id, path, after[path]).model_dump()
            for path in sorted(before.keys() & after.keys()) if before[path] != after[path]
        ],
        "deleted": sorted(before.keys() - after.keys()),
    }


class Storage:
    def __init__(self, settings: WorkerSettings):
        self.bucket = settings.s3_bucket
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
        target.parent.mkdir(parents=True, exist_ok=True)
        body = self.open(conversation_id, info["sha256"])
        total = 0
        hasher = hashlib.sha256()
        try:
            with target.open("wb") as file:
                while chunk := body.read(CHUNK_BYTES):
                    total += len(chunk)
                    if total > info["size"]:
                        raise OSError("Saved object does not match its manifest")
                    hasher.update(chunk)
                    file.write(chunk)
        finally:
            body.close()
        if total != info["size"] or hasher.hexdigest() != info["sha256"]:
            raise OSError("Saved object does not match its manifest")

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
