"""Models for the storage registry (``sd_storage_backends``, design 2.1)."""

import re
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator


class StorageProvider(StrEnum):
    """Provider, used only for defaults and UI hints."""

    R2 = "r2"
    S3 = "s3"
    B2 = "b2"
    MINIO = "minio"
    OTHER = "other"


class StorageRole(StrEnum):
    """Pool buckets take new files; replica buckets hold copies."""

    POOL = "pool"
    REPLICA = "replica"


class StorageStatus(StrEnum):
    """Set by the admin. readonly: no new files. disabled: no new files, no
    health checks; still signs replay URLs when no verified replica exists."""

    ACTIVE = "active"
    READONLY = "readonly"
    DISABLED = "disabled"


class StorageHealth(StrEnum):
    """Maintained by health checks (phase 1B)."""

    OK = "ok"
    DEGRADED = "degraded"
    FAILED = "failed"
    UNKNOWN = "unknown"


# rclone provider names, written to STORE_S3_PROVIDER for crawler/rclone pods
RCLONE_PROVIDERS = {
    StorageProvider.R2: "Cloudflare",
    StorageProvider.S3: "AWS",
    StorageProvider.B2: "Other",
    StorageProvider.MINIO: "Minio",
    StorageProvider.OTHER: "Other",
}

# fields that may not change once any file or replica references the bucket
LOCKED_FIELDS = ("endpointUrl", "bucket", "prefix")

BUCKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,61}[A-Za-z0-9]$")
PREFIX_RE = re.compile(r"^([A-Za-z0-9._-]+/)*$")
STORAGE_ID_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def normalize_endpoint_url(value: str) -> str:
    """``scheme://host[:port]/`` without bucket, path, query or credentials."""
    value = value.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("endpoint must not contain whitespace or control characters")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("endpoint must be an http(s) URL")
    if (
        parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("endpoint must not contain credentials, query or fragment")
    if parts.path not in ("", "/"):
        raise ValueError("endpoint must not contain a path; use bucket and prefix")
    return f"{parts.scheme}://{parts.netloc}/"


def normalize_bucket(value: str) -> str:
    """S3-compatible bucket name."""
    value = value.strip()
    if not BUCKET_RE.match(value):
        raise ValueError("invalid bucket name")
    return value


def normalize_prefix(value: str) -> str:
    """Key prefix inside the bucket: empty, or segments ending with ``/``."""
    value = value.strip().strip("/")
    if not value:
        return ""
    value += "/"
    if not PREFIX_RE.match(value):
        raise ValueError(
            "prefix may only contain letters, digits, '.', '_', '-' and '/'"
        )
    if any(segment in (".", "..") for segment in value[:-1].split("/")):
        raise ValueError("prefix must not contain '.' or '..' segments")
    return value


def normalize_access_endpoint(value: str | None) -> str | None:
    """Public base URL (or a path such as ``/data/``) for signed URLs."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(
            "accessEndpointUrl must not contain whitespace or control characters"
        )
    if value.startswith("/"):
        if (
            "//" in value
            or "?" in value
            or "#" in value
            or "\\" in value
            or ".." in value.split("/")
        ):
            raise ValueError("invalid accessEndpointUrl path")
    else:
        parts = urlsplit(value)
        if (  # pylint: disable=too-many-boolean-expressions
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("accessEndpointUrl must be an http(s) URL or a /path")
    return value if value.endswith("/") else value + "/"


def split_legacy_endpoint(full_url: str) -> tuple[str, str, str]:
    """Split an upstream ``endpoint_url`` (with bucket) into endpoint, bucket, prefix."""
    parts = urlsplit(full_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"bad storage endpoint: {full_url}")
    path = parts.path.lstrip("/")
    if not path.endswith("/"):
        path += "/"
    bucket, _, prefix = path.partition("/")
    if not bucket:
        raise ValueError(f"storage endpoint has no bucket: {full_url}")
    return f"{parts.scheme}://{parts.netloc}/", bucket, prefix


def guess_provider(endpoint_url: str) -> StorageProvider:
    """Best guess from the endpoint host (imports have no provider field)."""
    host = (urlsplit(endpoint_url).hostname or "").lower()
    if host.endswith("r2.cloudflarestorage.com"):
        return StorageProvider.R2
    if "backblazeb2.com" in host:
        return StorageProvider.B2
    if host.endswith("amazonaws.com"):
        return StorageProvider.S3
    if "minio" in host:
        return StorageProvider.MINIO
    return StorageProvider.OTHER


def validate_storage_id(storage_id: str) -> str:
    """IDs become ``storage.name`` in file records and k8s Secret names."""
    if not STORAGE_ID_RE.match(storage_id) or storage_id.startswith("cs-"):
        raise ValueError(f"invalid storage id: {storage_id!r}")
    return storage_id


class HealthLogEntry(BaseModel):
    """One health check result."""

    at: datetime
    ok: bool
    ms: int
    error: str | None = None


class StorageBackend(BaseModel):
    """A bucket as stored. ``id`` is immutable and is what file records use."""

    id: str
    name: str
    provider: StorageProvider = StorageProvider.OTHER
    endpointUrl: str
    bucket: str
    prefix: str = ""
    region: str = ""
    accessEndpointUrl: str | None = None
    accessAddressingStyle: Literal["virtual", "path"] = "virtual"
    accessKeyEnc: str
    secretKeyEnc: str
    role: StorageRole = StorageRole.POOL
    status: StorageStatus = StorageStatus.ACTIVE
    health: StorageHealth = StorageHealth.UNKNOWN
    quotaBytes: int = 0
    priority: int = 0
    weight: int = 10
    usedBytes: int = 0
    objectCount: int = 0
    replicaBytes: int = 0
    healthLog: list[HealthLogEntry] = []
    created: datetime | None = None
    modified: datetime | None = None
    createdBy: str | None = None

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> "StorageBackend":
        """From a MongoDB document."""
        data = dict(doc)
        data["id"] = data.pop("_id")
        return cls.model_validate(data)

    def to_doc(self) -> dict[str, Any]:
        """To a MongoDB document."""
        data = self.model_dump()
        data["_id"] = data.pop("id")
        return data

    @property
    def full_endpoint_url(self) -> str:
        """Endpoint with bucket and prefix, as upstream ``S3Storage.endpoint_url``."""
        return f"{self.endpointUrl}{self.bucket}/{self.prefix}"


class _FieldChecks(BaseModel):
    """Validators shared by create/update/test inputs (None means "not given")."""

    @field_validator("endpointUrl", check_fields=False)
    @classmethod
    def _check_endpoint(cls, value: str | None) -> str | None:
        return None if value is None else normalize_endpoint_url(value)

    @field_validator("bucket", check_fields=False)
    @classmethod
    def _check_bucket(cls, value: str | None) -> str | None:
        return None if value is None else normalize_bucket(value)

    @field_validator("prefix", check_fields=False)
    @classmethod
    def _check_prefix(cls, value: str | None) -> str | None:
        return None if value is None else normalize_prefix(value)

    @field_validator("accessEndpointUrl", check_fields=False)
    @classmethod
    def _check_access_endpoint(cls, value: str | None) -> str | None:
        return normalize_access_endpoint(value)

    @field_validator("name", check_fields=False)
    @classmethod
    def _check_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("name must not be empty")
        return value


class StorageBackendIn(_FieldChecks):
    """Create a bucket."""

    name: str = Field(min_length=1, max_length=100)
    provider: StorageProvider = StorageProvider.OTHER
    endpointUrl: str
    bucket: str
    prefix: str = ""
    region: str = Field(default="", max_length=64)
    accessEndpointUrl: str | None = None
    accessAddressingStyle: Literal["virtual", "path"] = "virtual"
    accessKey: str = Field(min_length=1, max_length=256, repr=False)
    secretKey: str = Field(min_length=1, max_length=256, repr=False)
    role: StorageRole = StorageRole.POOL
    status: StorageStatus = StorageStatus.ACTIVE
    quotaBytes: int = Field(default=0, ge=0)
    priority: int = Field(default=0, ge=-100, le=100)
    weight: int = Field(default=10, ge=1, le=100)

    @field_validator("accessKey", "secretKey")
    @classmethod
    def _check_credentials(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("credential must not be whitespace")
        return value


class StorageBackendUpdate(_FieldChecks):
    """Edit a bucket. Omitted fields stay; blank keys mean "keep the old key"."""

    name: str | None = Field(default=None, max_length=100)
    provider: StorageProvider | None = None
    endpointUrl: str | None = None
    bucket: str | None = None
    prefix: str | None = None
    region: str | None = Field(default=None, max_length=64)
    accessEndpointUrl: str | None = None
    accessAddressingStyle: Literal["virtual", "path"] | None = None
    accessKey: str | None = Field(default=None, max_length=256, repr=False)
    secretKey: str | None = Field(default=None, max_length=256, repr=False)
    role: StorageRole | None = None
    status: StorageStatus | None = None
    quotaBytes: int | None = Field(default=None, ge=0)
    priority: int | None = Field(default=None, ge=-100, le=100)
    weight: int | None = Field(default=None, ge=1, le=100)

    @field_validator("accessKey", "secretKey")
    @classmethod
    def _blank_is_unchanged(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        if not value.strip():
            raise ValueError("credential must not be whitespace")
        return value


class StorageTestIn(_FieldChecks):
    """Test a connection before saving. With ``storageId``, blank keys reuse
    the stored ones (editing without retyping secrets)."""

    storageId: str | None = None
    endpointUrl: str
    bucket: str
    prefix: str = ""
    region: str = Field(default="", max_length=64)
    accessEndpointUrl: str | None = None
    accessKey: str = Field(default="", max_length=256, repr=False)
    secretKey: str = Field(default="", max_length=256, repr=False)


class StorageBackendOut(BaseModel):
    """API view of a bucket: keys only masked, plus the computed lock flag."""

    id: str
    name: str
    provider: StorageProvider
    endpointUrl: str
    bucket: str
    prefix: str
    region: str
    accessEndpointUrl: str | None
    accessAddressingStyle: Literal["virtual", "path"]
    accessKeyMasked: str
    secretKeyMasked: str
    role: StorageRole
    status: StorageStatus
    health: StorageHealth
    quotaBytes: int
    priority: int
    weight: int
    usedBytes: int
    objectCount: int
    replicaBytes: int
    healthLog: list[HealthLogEntry]
    created: datetime | None
    modified: datetime | None
    locked: bool


class ProbeStep(BaseModel):
    """One step of a connection test."""

    step: Literal["address", "write", "read", "delete", "list"]
    ok: bool
    ms: int
    error: str | None = None


class ProbeResult(BaseModel):
    """Connection test result; ``error`` is the first failing step's code."""

    ok: bool
    steps: list[ProbeStep]
    error: str | None = None


class OrgStoragePolicy(BaseModel):
    """``organizations.sdStoragePolicy``; missing means pool."""

    mode: Literal["pool", "pinned"] = "pool"
    storageId: str | None = None

    @model_validator(mode="after")
    def _check(self) -> "OrgStoragePolicy":
        if self.mode == "pinned" and not self.storageId:
            raise ValueError("storageId is required when mode is pinned")
        if self.mode == "pool":
            self.storageId = None
        return self
