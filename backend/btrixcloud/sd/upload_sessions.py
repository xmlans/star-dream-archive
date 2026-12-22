"""Upload sessions and object verification for external crawler nodes (design 4.4)."""

import json
import re
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import structlog
import pymongo
from botocore.exceptions import ClientError
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field

from ..models import S3Storage, StorageRef
from ..utils import date_to_str, dt_now
from . import crawl_lifecycle
from .audit import AuditLog
from .settings import SettingsStore
from .storage_io import s3_client
from .task_queue import TASKS_COLLECTION, TERMINAL_TASK_STATES, CrawlTaskDoc
from .worker_jobs import check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

UPLOAD_SESSIONS_COLLECTION = "sd_upload_sessions"
PRESIGN_TTL_SECONDS = 900  # 15 minutes
SESSION_TTL = timedelta(hours=24)
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
KEY_BASENAME_RE = re.compile(r"^[A-Za-z0-9._@-]+\.(wacz|json|yaml)\Z")
TEMPLATE_PLACEHOLDER_RE = re.compile(r"(@[A-Za-z0-9_]+)")
MISSING_CODES = ("NoSuchKey", "404", "NotFound")
MISSING_UPLOAD_CODES = ("NoSuchUpload", "404", "NotFound")

UploadSessionState = Literal["open", "completed", "verified", "rejected", "aborted"]


class UploadSessionError(Exception):
    """Upload session rule violated; mapped to HTTP errors in ``agent_api``."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


class UploadPart(BaseModel):
    """Completed S3 multipart part descriptor."""

    partNumber: int = Field(ge=1, le=10000)
    etag: str = Field(min_length=1)


class UploadSessionDoc(BaseModel):
    """Stored document in ``sd_upload_sessions``."""

    id: UUID
    taskId: UUID
    leaseId: UUID
    storageId: str
    key: str
    multipart: bool = False
    uploadId: str | None = None
    maxBytes: int
    state: UploadSessionState = "open"
    createdAt: datetime
    expiresAt: datetime
    parts: list[UploadPart] = Field(default_factory=list)

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> "UploadSessionDoc":
        """Build from a MongoDB document."""
        data = dict(doc)
        data["id"] = data.pop("_id")
        return cls.model_validate(data)

    def to_doc(self) -> dict[str, Any]:
        """Serialize to a MongoDB document."""
        data = self.model_dump()
        data["_id"] = data.pop("id")
        return data


class UploadSessionOut(BaseModel):
    """Response returned when creating an upload session."""

    sessionId: UUID
    key: str
    multipart: bool
    uploadId: str | None = None
    uploadUrl: str | None = None
    maxBytes: int
    expiresAt: datetime


def _store_filename_pattern(
    template: str, *, crawl_id: str | None = None
) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    pos = 0
    for match in TEMPLATE_PLACEHOLDER_RE.finditer(template):
        if match.start() > pos:
            parts.append(re.escape(template[pos : match.start()]))
        token = match.group(1)
        if token == "@id" and crawl_id:
            parts.append(re.escape(crawl_id))
        else:
            parts.append(r"[A-Za-z0-9._-]+")
        pos = match.end()
    if pos < len(template):
        parts.append(re.escape(template[pos:]))
    parts.append(r"\Z")
    return re.compile("".join(parts))


def validate_object_key(
    key: str,
    oid: UUID,
    *,
    crawl_id: str | None = None,
    store_filename: str | None = None,
) -> bool:
    """Validate key against allowlist regex and optional ``STORE_FILENAME``."""
    if not key or key.startswith("/") or ".." in key or "\\" in key:
        return False
    prefix = f"{oid}/"
    if not key.startswith(prefix):
        return False
    rest = key[len(prefix) :]
    if not KEY_BASENAME_RE.match(rest):
        return False
    if store_filename:
        pattern = _store_filename_pattern(store_filename, crawl_id=crawl_id)
        if not pattern.match(rest):
            return False
    return True


def _is_missing_error(exc: ClientError, codes: tuple[str, ...]) -> bool:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in codes or status == 404


class UploadSessionStore:  # pylint: disable=too-many-instance-attributes
    """Manages ``sd_upload_sessions``, presigned S3 upload/download URLs, and verification."""

    # pylint: disable=too-many-arguments
    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        settings_store: SettingsStore,
        *,
        storage_ops: Any = None,
        registry: Any = None,
        audit: AuditLog | None = None,
        s3_client_factory: Callable[[S3Storage], Any] = s3_client,
        clock: Callable[[], datetime] = dt_now,
    ):
        self.mdb = mdb
        self.coll = mdb[UPLOAD_SESSIONS_COLLECTION]
        self.settings_store = settings_store
        self.storage_ops = storage_ops
        self.registry = registry or (
            getattr(storage_ops, "registry", None) if storage_ops else None
        )
        self.audit = audit or AuditLog(mdb)
        self.s3_client_factory = s3_client_factory
        self.clock = clock

    def _get_s3_storage(self, storage_id: str) -> S3Storage:
        s3storage: S3Storage | None = None
        if self.registry is not None and self.registry.is_loaded():
            s3storage = self.registry.get_s3_storage(storage_id)
        if s3storage is None and self.storage_ops is not None:
            try:
                s3storage = self.storage_ops.get_default_s3_storage(
                    StorageRef(name=storage_id)
                )
            except KeyError:
                s3storage = None
        if s3storage is None:
            raise UploadSessionError("storage_unavailable", 400)
        return s3storage

    @staticmethod
    def _ensure_active_lease(task: CrawlTaskDoc, now: datetime) -> UUID:
        if (
            task.executor != "agent"
            or task.lease is None
            or task.state in TERMINAL_TASK_STATES
            or task.lease.expiresAt <= now
        ):
            raise UploadSessionError("lease_revoked", 409)
        return task.lease.id

    async def _head_size(self, s3storage: S3Storage, key: str) -> int | None:
        async with self.s3_client_factory(s3storage) as (client, bucket, prefix):
            try:
                head = await client.head_object(Bucket=bucket, Key=prefix + key)
            except ClientError as exc:
                if _is_missing_error(exc, MISSING_CODES):
                    return None
                raise
        return int(head["ContentLength"])

    async def get_session(self, session_id: UUID) -> UploadSessionDoc | None:
        """Fetch an upload session by ``_id``."""
        doc = await self.coll.find_one({"_id": session_id})
        return UploadSessionDoc.from_doc(doc) if doc else None

    async def get_session_for_task(
        self, session_id: UUID, task: CrawlTaskDoc
    ) -> UploadSessionDoc:
        """Fetch session and ensure it belongs to ``task`` and its current lease."""
        session = await self.get_session(session_id)
        if session is None or session.taskId != task.id:
            raise UploadSessionError("upload_session_not_found", 404)
        if task.lease is None or session.leaseId != task.lease.id:
            raise UploadSessionError("lease_revoked", 409)
        return session

    # pylint: disable=too-many-arguments,too-many-locals
    async def create_session(
        self,
        task: CrawlTaskDoc,
        key: str,
        multipart: bool = False,
        *,
        store_filename: str | None = None,
        max_crawl_size: int = 0,
        now: datetime | None = None,
    ) -> UploadSessionOut:
        """Validate lease/key/existence and create a single or multipart upload session."""
        current_now = now or self.clock()
        lease_id = self._ensure_active_lease(task, current_now)
        if not task.storageId:
            raise UploadSessionError("storage_unavailable", 400)

        if not validate_object_key(
            key,
            task.oid,
            crawl_id=task.crawlId,
            store_filename=store_filename,
        ):
            raise UploadSessionError("invalid_object_key", 400)

        existing = await self.coll.find_one(
            {
                "key": key,
                "state": {"$in": ["open", "completed", "verified"]},
            },
            {"_id": 1},
        )
        if existing is not None:
            raise UploadSessionError("upload_session_exists", 409)

        s3storage = self._get_s3_storage(task.storageId)
        if await self._head_size(s3storage, key) is not None:
            raise UploadSessionError("object_already_exists", 409)

        system = await self.settings_store.get_system()
        # A crawl stops only after passing its size limit, and the archive adds
        # indexes, so an archive is always somewhat larger than that limit.
        max_bytes = max(system.storage.maxUploadBytes, max_crawl_size * 2)

        upload_id: str | None = None
        upload_url: str | None = None
        async with self.s3_client_factory(s3storage) as (client, bucket, prefix):
            full_key = prefix + key
            if multipart:
                resp = await client.create_multipart_upload(
                    Bucket=bucket,
                    Key=full_key,
                )
                upload_id = resp["UploadId"]
            else:
                upload_url = await client.generate_presigned_url(
                    "put_object",
                    Params={"Bucket": bucket, "Key": full_key},
                    ExpiresIn=PRESIGN_TTL_SECONDS,
                )

        session = UploadSessionDoc(
            id=uuid4(),
            taskId=task.id,
            leaseId=lease_id,
            storageId=task.storageId,
            key=key,
            multipart=multipart,
            uploadId=upload_id,
            maxBytes=max_bytes,
            state="open",
            createdAt=current_now,
            expiresAt=current_now + SESSION_TTL,
        )
        try:
            await self.coll.insert_one(session.to_doc())
        except pymongo.errors.DuplicateKeyError as exc:
            if multipart and upload_id:
                with suppress(Exception):
                    async with self.s3_client_factory(s3storage) as (
                        client,
                        bucket,
                        prefix,
                    ):
                        await client.abort_multipart_upload(
                            Bucket=bucket,
                            Key=prefix + key,
                            UploadId=upload_id,
                        )
            raise UploadSessionError("upload_session_exists", 409) from exc

        return UploadSessionOut(
            sessionId=session.id,
            key=session.key,
            multipart=session.multipart,
            uploadId=session.uploadId,
            uploadUrl=upload_url,
            maxBytes=session.maxBytes,
            expiresAt=session.expiresAt,
        )

    async def presign_parts(
        self,
        session: UploadSessionDoc,
        part_numbers: Sequence[int],
        *,
        now: datetime | None = None,
    ) -> tuple[dict[str, str], datetime]:
        """Generate 15-minute presigned ``upload_part`` URLs for ``part_numbers``."""
        current_now = now or self.clock()
        if session.state != "open":
            raise UploadSessionError("upload_session_bad_state", 400)
        if not session.multipart or not session.uploadId:
            raise UploadSessionError("upload_session_not_multipart", 400)
        if session.expiresAt <= current_now:
            raise UploadSessionError("upload_session_expired", 400)
        if not part_numbers:
            raise UploadSessionError("part_numbers_required", 400)
        for num in part_numbers:
            if num < 1 or num > 10000:
                raise UploadSessionError("invalid_part_number", 400)

        s3storage = self._get_s3_storage(session.storageId)
        urls: dict[str, str] = {}
        async with self.s3_client_factory(s3storage) as (client, bucket, prefix):
            full_key = prefix + session.key
            for num in part_numbers:
                urls[str(num)] = await client.generate_presigned_url(
                    "upload_part",
                    Params={
                        "Bucket": bucket,
                        "Key": full_key,
                        "UploadId": session.uploadId,
                        "PartNumber": int(num),
                    },
                    ExpiresIn=PRESIGN_TTL_SECONDS,
                )
        return urls, current_now + timedelta(seconds=PRESIGN_TTL_SECONDS)

    async def complete_multipart(
        self,
        session: UploadSessionDoc,
        parts: Sequence[UploadPart | dict[str, Any]],
    ) -> UploadSessionDoc:
        """Complete S3 multipart upload and transition session to ``completed``."""
        if session.expiresAt <= self.clock():
            raise UploadSessionError("upload_session_expired", 400)
        if session.state != "open":
            raise UploadSessionError("upload_session_bad_state", 400)
        if not session.multipart or not session.uploadId:
            raise UploadSessionError("upload_session_not_multipart", 400)
        if not parts:
            raise UploadSessionError("parts_required", 400)

        normalized: list[UploadPart] = []
        for part in parts:
            if isinstance(part, UploadPart):
                normalized.append(part)
            else:
                num = part.get("partNumber") or part.get("n") or part.get("PartNumber")
                etag = part.get("etag") or part.get("ETag")
                normalized.append(UploadPart(partNumber=int(num or 0), etag=str(etag)))
        normalized.sort(key=lambda p: p.partNumber)

        s3storage = self._get_s3_storage(session.storageId)
        s3_parts = [{"PartNumber": p.partNumber, "ETag": p.etag} for p in normalized]
        async with self.s3_client_factory(s3storage) as (client, bucket, prefix):
            try:
                await client.complete_multipart_upload(
                    Bucket=bucket,
                    Key=prefix + session.key,
                    UploadId=session.uploadId,
                    MultipartUpload={"Parts": s3_parts},
                )
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code in (
                    "InvalidPart",
                    "InvalidPartOrder",
                    "EntityTooSmall",
                    "NoSuchUpload",
                ):
                    raise UploadSessionError("invalid_multipart_upload", 400) from exc
                raise

        doc = await self.coll.find_one_and_update(
            {"_id": session.id, "state": "open"},
            {
                "$set": {
                    "state": "completed",
                    "parts": [p.model_dump() for p in normalized],
                }
            },
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            raise UploadSessionError("upload_session_bad_state", 400)
        return UploadSessionDoc.from_doc(doc)

    async def _record_rejection(
        self,
        *,
        task: CrawlTaskDoc,
        session: UploadSessionDoc | None,
        key: str,
        size: int,
        error_code: str,
        crawl_log_ops: Any,
        now: datetime,
    ) -> tuple[bool, str]:
        if (
            session is not None
            and session.state in ("open", "completed")
            and task.lease
            and session.leaseId == task.lease.id
        ):
            await self.coll.update_one(
                {"_id": session.id, "state": {"$in": ["open", "completed"]}},
                {"$set": {"state": "rejected"}},
            )
        await self.audit.record(
            "upload.rejected",
            key,
            details={
                "taskId": str(task.id),
                "crawlId": task.crawlId,
                "nodeId": task.nodeId,
                "error": error_code,
                "reportedSize": size,
            },
        )
        db_crawl_id = task.qaSourceCrawlId or task.crawlId
        qa_run_id = task.crawlId if task.type == "qa" else None
        log_payload = json.dumps(
            {
                "timestamp": date_to_str(now),
                "logLevel": "error",
                "context": "agent",
                "message": f"Upload verification failed ({error_code}): {key}",
                "details": {
                    "key": key,
                    "size": size,
                    "error": error_code,
                    "nodeId": task.nodeId,
                },
            }
        )
        if crawl_log_ops is not None:
            await crawl_log_ops.add_log_line(
                db_crawl_id, task.oid, log_payload, qa_run_id=qa_run_id
            )
        else:
            await self.mdb["crawl_logs"].insert_one(
                {
                    "_id": uuid4(),
                    "crawlId": db_crawl_id,
                    "oid": task.oid,
                    "qaRunId": qa_run_id,
                    "timestamp": now,
                    "logLevel": "error",
                    "context": "agent",
                    "message": f"Upload verification failed ({error_code}): {key}",
                    "details": {"key": key, "size": size, "error": error_code},
                }
            )
        return False, error_code

    @staticmethod
    def _precheck_file(
        task: CrawlTaskDoc,
        lease_id: UUID,
        session: UploadSessionDoc | None,
        *,
        key: str,
        size: int,
        hash_hex: str,
        store_filename: str | None,
    ) -> str | None:
        err: str | None = None
        if not validate_object_key(
            key, task.oid, crawl_id=task.crawlId, store_filename=store_filename
        ):
            err = "invalid_object_key"
        elif not SHA256_HEX_RE.fullmatch(hash_hex):
            err = "invalid_hash"
        elif size < 0:
            err = "invalid_size"
        elif session is None:
            err = "upload_session_not_found"
        elif session.leaseId != lease_id:
            err = "lease_revoked"
        elif session.state not in ("open", "completed"):
            err = "upload_session_bad_state"
        elif session.multipart and session.state != "completed":
            err = "multipart_not_completed"
        elif size > session.maxBytes:
            err = "size_limit_exceeded"
        return err

    # pylint: disable=too-many-arguments,too-many-locals
    async def verify_and_accept_file(
        self,
        task: CrawlTaskDoc,
        key: str,
        size: int,
        hash_hex: str,
        *,
        org: Any = None,
        crawl_ops: Any = None,
        storage_ops: Any = None,
        org_ops: Any = None,
        crawl_log_ops: Any = None,
        store_filename: str | None = None,
        now: datetime | None = None,
    ) -> tuple[bool, str | None]:
        """Check object size and reported hash syntax. Content checks run separately."""
        current_now = now or self.clock()
        lease_id = self._ensure_active_lease(task, current_now)

        session_doc = await self.coll.find_one(
            {
                "taskId": task.id,
                "leaseId": lease_id,
                "key": key,
                "state": {"$in": ["open", "completed"]},
            }
        )
        if session_doc is None:
            session_doc = await self.coll.find_one(
                {"taskId": task.id, "key": key},
                sort=[("createdAt", -1)],
            )
        session = UploadSessionDoc.from_doc(session_doc) if session_doc else None

        precheck_err = self._precheck_file(
            task,
            lease_id,
            session,
            key=key,
            size=size,
            hash_hex=hash_hex,
            store_filename=store_filename,
        )
        if precheck_err is not None:
            return await self._record_rejection(
                task=task,
                session=session,
                key=key,
                size=size,
                error_code=precheck_err,
                crawl_log_ops=crawl_log_ops,
                now=current_now,
            )

        assert session is not None
        s3storage = self._get_s3_storage(session.storageId)
        actual_size = await self._head_size(s3storage, key)
        # HEAD can outlive the task. Never publish a file for a replaced lease.
        checked_at = now or self.clock()
        if not await self.mdb[TASKS_COLLECTION].find_one(
            {
                "_id": task.id,
                "executor": "agent",
                "lease.id": lease_id,
                "lease.expiresAt": {"$gt": checked_at},
                "desired.cancel": False,
            },
            {"_id": 1},
        ):
            raise UploadSessionError("lease_revoked", 409)
        if session.expiresAt <= checked_at:
            raise UploadSessionError("upload_session_expired", 400)
        if actual_size is None or actual_size != size:
            err = "object_missing" if actual_size is None else "size_mismatch"
            return await self._record_rejection(
                task=task,
                session=session,
                key=key,
                size=size,
                error_code=err,
                crawl_log_ops=crawl_log_ops,
                now=current_now,
            )

        updated = await self.coll.find_one_and_update(
            {"_id": session.id, "state": {"$in": ["open", "completed"]}},
            {"$set": {"state": "verified"}},
        )
        if not updated:
            return await self._record_rejection(
                task=task,
                session=session,
                key=key,
                size=size,
                error_code="upload_session_bad_state",
                crawl_log_ops=crawl_log_ops,
                now=current_now,
            )

        eff_storage_ops = storage_ops or self.storage_ops
        if org is None and org_ops is not None:
            org = await org_ops.get_org_by_id(task.oid)

        await crawl_lifecycle.add_file_to_crawl(
            crawl_ops,
            eff_storage_ops,
            org_ops,
            db_crawl_id=task.qaSourceCrawlId or task.crawlId,
            is_qa=(task.type == "qa"),
            org=org,
            oid=task.oid,
            storage=StorageRef(name=session.storageId),
            filename=key,
            size=size,
            file_hash=hash_hex,
        )
        return True, None

    async def presign_profile_download(
        self,
        task: CrawlTaskDoc,
        key: str,
        *,
        expected_profile_key: str | None = None,
        profile_storage_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[str, datetime]:
        """Return a 15-minute presigned GET URL only for the task's ``profileKey``."""
        current_now = now or self.clock()
        self._ensure_active_lease(task, current_now)
        if not expected_profile_key or key != expected_profile_key:
            raise UploadSessionError("profile_key_mismatch", 403)

        storage_id = profile_storage_id or task.storageId
        if not storage_id:
            raise UploadSessionError("storage_unavailable", 400)
        s3storage = self._get_s3_storage(storage_id)
        async with self.s3_client_factory(s3storage) as (client, bucket, prefix):
            url = await client.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": prefix + key},
                ExpiresIn=PRESIGN_TTL_SECONDS,
            )
        return url, current_now + timedelta(seconds=PRESIGN_TTL_SECONDS)

    async def cleanup_expired_sessions(self, *, now: datetime | None = None) -> int:
        """Abort open multipart uploads older than 24 hours."""
        current_now = now or self.clock()
        cutoff = current_now - SESSION_TTL
        cursor = self.coll.find(
            {
                "state": "open",
                "$or": [
                    {"expiresAt": {"$lte": current_now}},
                    {"createdAt": {"$lte": cutoff}},
                ],
            }
        )
        cleaned = 0
        async for doc in cursor:
            check_leadership()
            session = UploadSessionDoc.from_doc(doc)
            if session.multipart and session.uploadId:
                try:
                    s3storage = self._get_s3_storage(session.storageId)
                    async with self.s3_client_factory(s3storage) as (
                        client,
                        bucket,
                        prefix,
                    ):
                        await client.abort_multipart_upload(
                            Bucket=bucket,
                            Key=prefix + session.key,
                            UploadId=session.uploadId,
                        )
                except ClientError as exc:
                    if not _is_missing_error(exc, MISSING_UPLOAD_CODES):
                        logger.warning(
                            "sd_upload_session_abort_failed",
                            session_id=str(session.id),
                            key=session.key,
                            error=str(exc),
                        )
                        continue
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    logger.warning(
                        "sd_upload_session_abort_failed",
                        session_id=str(session.id),
                        key=session.key,
                        error=str(exc),
                    )
                    continue

            res = await self.coll.update_one(
                {"_id": session.id, "state": "open"},
                {"$set": {"state": "aborted"}},
            )
            if res.modified_count:
                cleaned += 1
        return cleaned
