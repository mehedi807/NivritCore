from pathlib import PurePosixPath
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator


def validate_path(value: str) -> str:
    parts = value.split("/")
    if (
        not value
        or len(value.encode()) > 1024
        or any(not part or part in {".", ".."} or len(part.encode()) > 255 for part in parts)
        or any(ord(char) < 32 or ord(char) == 127 or char == "\\" for char in value)
        or PurePosixPath(value).is_absolute()
    ):
        raise ValueError("Use a relative file path with no empty or parent components")
    return value


FilePath = Annotated[str, AfterValidator(validate_path)]
UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("*")
    @classmethod
    def valid_text(cls, value: str | None) -> str | None:
        if value is not None:
            if "\x00" in value:
                raise ValueError("Requests may not contain NUL characters")
            value.encode("utf-8")
        return value


class RunRequest(Input):
    language: Literal["python", "node", "shell"]
    code: str = Field(min_length=1, max_length=262_144)
    skill_name: str | None = Field(default=None, description="Single directory name for the skill")
    skill_prefix: str | None = Field(default=None, pattern=rf"^skills/{UUID_PATTERN}/{UUID_PATTERN}/$")

    @field_validator("skill_name")
    @classmethod
    def valid_skill_name(cls, value: str | None) -> str | None:
        if value is not None:
            validate_path(value)
            if "/" in value:
                raise ValueError("Skill name must be a single path component")
        return value

    @model_validator(mode="after")
    def skill_fields_together(self):
        if (self.skill_name is None) != (self.skill_prefix is None):
            raise ValueError("skill_name and skill_prefix must be supplied together")
        return self


Scope = Literal["session", "workspace"]


class FileInput(Input):
    scope: Scope = Field(default="session", description="Base directory for relative paths")


class FileWrite(FileInput):
    kind: Literal["write"]
    path: FilePath
    text: str = Field(max_length=262_144)


class FileEdit(FileInput):
    kind: Literal["edit"]
    path: FilePath
    old_text: str = Field(min_length=1, max_length=262_144)
    new_text: str = Field(max_length=262_144)


class FileRemove(FileInput):
    kind: Literal["remove"]
    path: FilePath


class FileImport(FileInput):
    kind: Literal["import"]
    path: FilePath
    url: str = Field(min_length=1, max_length=8192)


class FileRead(FileInput):
    kind: Literal["read"]
    path: FilePath


class FileView(FileInput):
    kind: Literal["view"]
    path: FilePath


class FileGet(FileInput):
    kind: Literal["get"]
    path: FilePath


class FileList(FileInput):
    kind: Literal["list"]


FileRequest = Annotated[
    FileWrite | FileEdit | FileRemove | FileImport | FileRead | FileView | FileGet | FileList,
    Field(discriminator="kind"),
]


class OperationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: str
    session_id: str
    kind: str
    status: Literal["queued", "running", "succeeded", "failed"]
    result: dict | None
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None


class FileMetadata(BaseModel):
    path: str
    size: int
    sha256: str | None = None


class FileInfo(FileMetadata):
    bucket: str
    key: str
