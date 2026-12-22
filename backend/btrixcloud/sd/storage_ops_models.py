"""Storage jobs ``sd_storage_ops`` (design 2.9, 2.10, 2.12)."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from .storage_verify import FileCheckKind

OPS_COLLECTION = "sd_storage_ops"
MAX_OP_ERRORS = 50


class StorageOpType(StrEnum):
    """migrate: move files to another bucket. verify: integrity check."""

    MIGRATE = "migrate"
    VERIFY = "verify"


class StorageOpState(StrEnum):
    """queued, running and paused are active; the rest are final."""

    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    CANCELED = "canceled"
    COMPLETE = "complete"
    FAILED = "failed"


ACTIVE_OP_STATES = (
    StorageOpState.QUEUED,
    StorageOpState.RUNNING,
    StorageOpState.PAUSED,
)


class StorageOpCounts(BaseModel):
    """Progress. ``total`` is counted when the job starts."""

    total: int = 0
    done: int = 0
    failed: int = 0
    skipped: int = 0
    bytes: int = 0


class StorageOpError(BaseModel):
    """One failed file (the latest MAX_OP_ERRORS are kept)."""

    filename: str
    error: str
    at: datetime


class StorageOpIn(BaseModel):
    """POST /api/sd/storage-ops."""

    type: StorageOpType
    source: str = Field(min_length=1, max_length=64)
    target: str | None = Field(default=None, max_length=64)
    orgId: UUID | None = None
    kind: FileCheckKind | None = None
    deleteSourceAfterDays: int | None = Field(default=None, ge=0, le=365)


class StorageOpOut(BaseModel):
    """A storage job as the API returns it."""

    id: UUID
    type: StorageOpType
    source: str
    target: str | None = None
    orgId: UUID | None = None
    kind: FileCheckKind | None = None
    deleteSourceAfterDays: int | None = None
    state: StorageOpState
    counts: StorageOpCounts = StorageOpCounts()
    errors: list[StorageOpError] = []
    blockedReason: str | None = None
    trigger: Literal["manual", "schedule"] = "manual"
    created: datetime
    createdBy: str | None = None
    started: datetime | None = None
    finished: datetime | None = None
    modified: datetime


class StorageOp(StorageOpOut):
    """Stored form: adds the resume cursor."""

    cursor: dict[str, Any] | None = None

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> "StorageOp":
        """From a MongoDB document."""
        data = {k: v for k, v in doc.items() if k not in ("_id", "activeKey")}
        return cls.model_validate({"id": doc["_id"], **data})

    def to_doc(self) -> dict[str, Any]:
        """To a MongoDB document."""
        data = self.model_dump()
        data["_id"] = data.pop("id")
        return data

    def to_out(self) -> StorageOpOut:
        """API view."""
        return StorageOpOut.model_validate(self.model_dump(exclude={"cursor"}))


class StorageOpPage(BaseModel):
    """GET /api/sd/storage-ops."""

    items: list[StorageOpOut]
    total: int
    page: int
    pageSize: int


def active_key(op_type: StorageOpType, source: str, kind: FileCheckKind | None) -> str:
    """Unique while the job is active (see the sd_storage_ops index)."""
    if op_type == StorageOpType.MIGRATE:
        return f"migrate:{source}"
    return f"verify:{kind}:{source}"
