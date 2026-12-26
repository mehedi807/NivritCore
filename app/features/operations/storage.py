from functools import cached_property
from pathlib import Path
from time import monotonic
from uuid import UUID

import boto3
from botocore.config import Config

from app.core.config import WorkerSettings
from app.features.operations.schemas import validate_path

CHUNK_BYTES = 262_144


def write_object(body, target: Path, size: int, deadline: float | None = None) -> None:
    total = 0
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as file:
            while chunk := body.read(CHUNK_BYTES):
                total += len(chunk)
                if total > size:
                    raise OSError("Skill file size mismatch")
                if deadline is not None and monotonic() >= deadline:
                    raise TimeoutError("Skill download timed out")
                file.write(chunk)
    finally:
        body.close()
    if total != size:
        raise OSError("Skill file size mismatch")


def export_key(conversation_id: UUID, operation_id: UUID) -> str:
    return f"conversations/{conversation_id}/{operation_id}"


class Storage:
    def __init__(self, settings: WorkerSettings):
        self.bucket = settings.s3_bucket
        self.skills_bucket = settings.skills_bucket
        self.settings = settings

    @property
    def exports_enabled(self):
        return bool(self.bucket and self.settings.s3_endpoint_url
                    and self.settings.s3_access_key_id and self.settings.s3_secret_access_key)

    @cached_property
    def client(self):
        settings = self.settings
        if not (settings.s3_endpoint_url and settings.s3_access_key_id and settings.s3_secret_access_key):
            raise OSError("Object storage is not configured")
        return boto3.client(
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

    def stage_skill(
        self, settings: WorkerSettings, prefix: str, skill_name: str, target: Path
    ) -> None:
        if self.skills_bucket is None:
            raise OSError("Skill storage is not configured")
        skill_dir = f".skills/{skill_name}"
        deadline = monotonic() + settings.transfer_timeout_seconds
        files = {}
        total = 0
        pages = self.client.get_paginator("list_objects_v2").paginate(Bucket=self.skills_bucket, Prefix=prefix)
        for page in pages:
            if monotonic() >= deadline:
                raise TimeoutError("Skill download timed out")
            for item in page.get("Contents", []):
                relative = validate_path(item["Key"].removeprefix(prefix))
                validate_path(f"{skill_dir}/{relative}")
                total += item["Size"]
                if (len(files) >= settings.max_saved_files or total > settings.max_saved_bytes
                        or item["Size"] > settings.max_file_bytes):
                    raise ValueError("The skill exceeds the workspace limits")
                files[relative] = item["Size"]
        if "SKILL.md" not in files:
            raise OSError("The skill bundle is missing SKILL.md")

        for relative, size in files.items():
            if monotonic() >= deadline:
                raise TimeoutError("Skill download timed out")
            response = self.client.get_object(Bucket=self.skills_bucket, Key=f"{prefix}{relative}")
            write_object(response["Body"], target / relative, size, deadline)

    def put(self, key: str, file, size: int) -> None:
        if not self.bucket:
            raise OSError("Export storage is not configured")
        self.client.put_object(Bucket=self.bucket, Key=key, Body=file, ContentLength=size)

    def remove(self, key: str) -> None:
        if not self.bucket:
            raise OSError("Export storage is not configured")
        self.client.delete_object(Bucket=self.bucket, Key=key)
