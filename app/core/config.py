import re
from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: SecretStr

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
        except (ArgumentError, ValueError):
            raise ValueError("DATABASE_URL must be a valid PostgreSQL URL") from None
        if url.drivername != "postgresql+asyncpg" or not url.database:
            raise ValueError("DATABASE_URL must use postgresql+asyncpg and name a database")
        return value


class ServiceSettings(DatabaseSettings):
    total_worker_slots: int = Field(default=1, ge=1, le=128)
    per_worker_slots: int = Field(default=1, ge=1, le=128)
    worker_heartbeat_seconds: int = Field(default=5, ge=1, le=300)
    worker_stale_seconds: int = Field(default=60, ge=1, le=3600)
    max_queued_per_conversation: int = Field(default=8, ge=1, le=128)
    retry_after_seconds: int = Field(default=2, ge=1, le=60)
    retention_days: int = Field(default=30, ge=1, le=3650)
    max_file_bytes: int = Field(default=200_000_000, ge=1, le=5_000_000_000)
    max_saved_bytes: int = Field(default=500_000_000, ge=1)
    max_saved_files: int = Field(default=2048, ge=1, le=8192)
    max_run_seconds: int = Field(default=300, ge=1, le=3600)
    max_output_bytes: int = Field(default=65_536, ge=1, le=1_048_576)
    s3_endpoint_url: str | None = None
    s3_bucket: str | None = None
    s3_region: str = "auto"
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None

    @model_validator(mode="after")
    def validate_limits(self) -> "ServiceSettings":
        if self.max_file_bytes > self.max_saved_bytes:
            raise ValueError("MAX_FILE_BYTES must fit within MAX_SAVED_BYTES")
        return self


class WorkerSettings(ServiceSettings):
    s3_bucket: str = Field(min_length=1)
    s3_access_key_id: SecretStr
    s3_secret_access_key: SecretStr
    work_root: Path = Path("/var/lib/nivritcore")
    sandbox_image: str = "nivritcore-sandbox:local"
    sandbox_memory_bytes: int = Field(default=1_073_741_824, ge=134_217_728)
    sandbox_scratch_bytes: int = Field(default=128_000_000, ge=1)
    sandbox_cpus: float = Field(default=1, gt=0, le=128)
    sandbox_processes: int = Field(default=64, ge=8, le=4096)
    sandbox_idle_seconds: int = Field(default=600, ge=1, le=86_400)
    transfer_hosts: set[str] = Field(default_factory=set)
    transfer_timeout_seconds: int = Field(default=60, ge=1, le=1200)

    @field_validator("work_root")
    @classmethod
    def validate_work_root(cls, path: Path) -> Path:
        if not path.is_absolute() or path == Path("/") or "," in str(path):
            raise ValueError("WORK_ROOT must be an absolute directory without commas")
        return path

    @field_validator("sandbox_image")
    @classmethod
    def validate_image(cls, image: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:_@-]*", image):
            raise ValueError("SANDBOX_IMAGE must be a Docker image reference")
        return image

    @field_validator("transfer_hosts")
    @classmethod
    def validate_hosts(cls, hosts: set[str]) -> set[str]:
        canonical = set()
        for host in hosts:
            name = host.lower().rstrip(".")
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", name):
                raise ValueError("TRANSFER_HOSTS must contain exact DNS hostnames")
            canonical.add(name)
        return canonical

    @model_validator(mode="after")
    def validate_sandbox_memory(self) -> "WorkerSettings":
        if self.max_saved_bytes + self.sandbox_scratch_bytes >= self.sandbox_memory_bytes:
            raise ValueError("SANDBOX_MEMORY_BYTES must exceed MAX_SAVED_BYTES plus SANDBOX_SCRATCH_BYTES")
        return self


class Settings(ServiceSettings):
    max_wait_seconds: int = Field(default=60, ge=1, le=110)
    gateway_tokens: dict[str, SecretStr] = Field(min_length=1)

    @field_validator("gateway_tokens")
    @classmethod
    def validate_gateway_tokens(
        cls, configured_tokens: dict[str, SecretStr]
    ) -> dict[str, SecretStr]:
        tokens = set()
        for application_id, secret in configured_tokens.items():
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", application_id):
                raise ValueError("Application IDs must be 1–64 lowercase slug characters")
            token = secret.get_secret_value()
            if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
                raise ValueError("Gateway tokens must be 32–128 URL-safe characters")
            if token in tokens:
                raise ValueError("Each application must have a distinct gateway token")
            tokens.add(token)
        return configured_tokens
