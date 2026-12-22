"""Public media library and administrator-only publication.

File bytes live in the multi-S3 pool. A publication belongs to a single file
and organization. Ingest and publication are separate, fail-private operations.
"""

import hashlib
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from tempfile import TemporaryFile
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from ..models import User
from ..utils import dt_now
from .audit import AuditLog
from .media_storage import (
    MediaIngestCancelled,
    MediaStorage,
    MediaStorageError,
    is_managed,
)
from .media_uploads import MediaUploads
from .portal_api import PAGE_SIZE, PortalLimit

Kind = Literal["ebook", "audiobook"]
Format = Literal["pdf", "epub", "mp3", "m4b"]
MIME = {
    "pdf": "application/pdf",
    "epub": "application/epub+zip",
    "mp3": "audio/mpeg",
    "m4b": "audio/mp4",
}
FORMATS = {"ebook": ["pdf", "epub"], "audiobook": ["mp3", "m4b"]}
SERVICES = "media_services"


class LibraryLinks(BaseModel):
    """Public library entry points. No application passwords or API keys."""

    model_config = ConfigDict(extra="forbid")
    ebook: str | None = Field(default=None, max_length=1024)
    audiobook: str | None = Field(default=None, max_length=1024)

    @field_validator("ebook", "audiobook")
    @classmethod
    def clean_link(cls, value: str | None) -> str | None:
        if not value:
            return None
        if re.search(r"[\\\s\x00-\x1f\x7f?#]", value) or value.startswith("//"):
            raise ValueError("invalid_library_url")
        parts = urlsplit(value)
        if value.startswith("/"):
            return value
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.port == 0
        ):
            raise ValueError("invalid_library_url")
        return value


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=300)
    authors: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=32
    )
    description: str = Field(default="", max_length=3000)
    public: bool = Field(default=False, strict=True)
    allowDownload: bool = Field(default=False, strict=True)


class NewUpload(BaseModel):
    """A file that arrives in parts. ``replaces`` keeps that file's record."""

    model_config = ConfigDict(extra="forbid")
    format: Format
    size: int = Field(gt=0, strict=True)
    replaces: UUID | None = None


def byte_range(header: str | None, size: int) -> tuple[int, int]:
    """Inclusive single byte range. Handle open ends and suffix requests."""
    if header is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header.strip(), re.I)
    if match:
        left, right = match.groups()
        if left:
            start = int(left)
            end = min(int(right), size - 1) if right else size - 1
            if start <= end:
                return start, end
        elif right and int(right):
            return max(0, size - int(right)), size - 1
    raise HTTPException(
        416, "invalid_range", headers={"Content-Range": f"bytes */{size}"}
    )


def valid_prefix(fmt: Format, head: bytes) -> bool:
    # Format sanity check, not a parser. Never serve arbitrary MIME types.
    if fmt == "pdf":
        return head.startswith(b"%PDF-")
    if fmt == "epub":
        return head.startswith(b"PK\x03\x04") and b"application/epub+zip" in head
    if fmt == "mp3":
        return head.startswith(b"ID3") or (
            len(head) >= 2 and head[0] == 255 and head[1] & 224 == 224
        )
    return head[4:8] == b"ftyp"


def _http_error(exc: MediaStorageError) -> HTTPException:
    status = {
        "media_not_found": 404,
        "storage_full": 507,
        "invalid_media": 400,
        "integrity_error": 502,
        "invalid_range": 416,
        "invalid_media_length": 400,
        "media_kind_mismatch": 400,
        "media_managed": 409,
        "duplicate_media": 409,
        "upload_not_found": 404,
        "upload_closed": 409,
        "storage_quota_reached": 409,
    }.get(exc.code, 503)
    return HTTPException(status, exc.code)


async def _response_scope() -> AsyncIterator[AsyncExitStack]:
    async with AsyncExitStack() as stack:
        yield stack


def _visible(kind: Kind) -> dict[str, Any]:
    return {
        "kind": kind,
        "format": {"$in": FORMATS[kind]},
        "publication.public": True,
        "retiring": {"$ne": True},
        "size": {"$gt": 0},
    }


def init_media_public_api(
    app: Any, mdb: AsyncIOMotorDatabase, store: MediaStorage
) -> None:
    router = APIRouter(prefix="/sd/public/media", tags=["stardream"])
    files = mdb["sd_media_files"]

    @router.get("", dependencies=[Depends(PortalLimit())])
    async def library(
        kind: Kind,
        q: str = Query("", max_length=200),
        page: int = Query(1, ge=1, le=1000000),
    ):
        match = _visible(kind)
        if q.strip():
            term = {"$regex": re.escape(q.strip()), "$options": "i"}
            match["$or"] = [{"publication.title": term}, {"publication.authors": term}]
        result = (
            await files.aggregate(
                [
                    {"$match": match},
                    {"$sort": {"publication.title": 1, "_id": 1}},
                    {
                        "$lookup": {
                            "from": "organizations",
                            "localField": "oid",
                            "foreignField": "_id",
                            "pipeline": [{"$project": {"name": 1}}],
                            "as": "org",
                        }
                    },
                    {"$unwind": "$org"},
                    {
                        "$facet": {
                            "items": [
                                {"$skip": (page - 1) * PAGE_SIZE},
                                {"$limit": PAGE_SIZE},
                                {
                                    "$project": {
                                        "_id": 0,
                                        "id": "$_id",
                                        "title": "$publication.title",
                                        "authors": "$publication.authors",
                                        "description": "$publication.description",
                                        "format": 1,
                                        "size": 1,
                                        "orgName": "$org.name",
                                        "allowDownload": "$publication.allowDownload",
                                    }
                                },
                            ],
                            "count": [{"$count": "n"}],
                        }
                    },
                ],
                maxTimeMS=10000,
            ).to_list(length=1)
        )[0]
        services = await mdb["sd_settings"].find_one(
            {"_id": SERVICES}, {"_id": 0, kind: 1}
        )
        return {
            "kind": kind,
            "items": result["items"],
            "total": result["count"][0]["n"] if result["count"] else 0,
            "page": page,
            "pageSize": PAGE_SIZE,
            "serviceUrl": (services or {}).get(kind),
        }

    @router.get("/{file_id}", dependencies=[Depends(PortalLimit())])
    async def details(file_id: UUID):
        item = await files.find_one(
            {"_id": file_id, "$or": [_visible("ebook"), _visible("audiobook")]},
            {"kind": 1, "format": 1, "size": 1, "publication": 1},
        )
        if not item:
            raise HTTPException(404, "media_not_found")
        publication = item.pop("publication")
        publication.pop("public", None)
        return {"id": item.pop("_id"), **item, **publication}

    @router.get("/{file_id}/content")
    @router.head("/{file_id}/content")
    async def content(
        file_id: UUID,
        request: Request,
        download: bool = False,
        scope: AsyncExitStack = Depends(_response_scope),
    ):
        match = {"_id": file_id, "$or": [_visible("ebook"), _visible("audiobook")]}
        item = await files.find_one(
            match, {"oid": 1, "size": 1, "format": 1, "publication": 1}
        )
        if not item:
            raise HTTPException(404, "media_not_found")
        oid, size, fmt = item["oid"], item["size"], item["format"]
        publication = item["publication"]

        async def check_access() -> None:
            if not await mdb["organizations"].find_one({"_id": oid}, {"_id": 1}):
                raise HTTPException(404, "media_not_found")
            if not await files.find_one(
                {
                    **match,
                    "oid": oid,
                    "publication": publication,
                    "size": size,
                    "format": fmt,
                },
                {"_id": 1},
            ):
                raise HTTPException(404, "media_not_found")

        await check_access()
        # An e-book reader needs the whole EPUB, so reading is always possible
        # for public books. Without a download link, as with PDF.
        if download and not publication.get("allowDownload"):
            raise HTTPException(403, "download_disabled")
        header = request.headers.get("range") if request.method == "GET" else None
        if "if-range" in request.headers:
            header = None  # No validators are advertised for these private responses.
        start, end = byte_range(header, size)
        name = (
            re.sub(r'[\\/":\x00-\x1f\x7f]', "_", publication["title"]).strip(". ")
            or "media"
        )
        disposition = "attachment" if download else "inline"
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"{disposition}; filename=\"media.{fmt}\"; filename*=UTF-8''{quote(name, safe='')}.{fmt}",
        }
        if header is not None:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        if request.method == "HEAD":
            return Response(headers=headers, media_type=MIME[fmt])
        try:
            stream = await scope.enter_async_context(
                store.open_range(oid, file_id, start, end)
            )
        except MediaStorageError as exc:
            raise _http_error(exc) from exc
        await check_access()
        return StreamingResponse(
            stream,
            status_code=206 if header is not None else 200,
            headers=headers,
            media_type=MIME[fmt],
        )

    app.include_router(router)


def init_media_api(
    app: Any,
    mdb: AsyncIOMotorDatabase,
    storage_ops: Any,
    org_ops: Any,
    current_active_user: Any,
) -> None:
    store = MediaStorage(mdb, storage_ops)
    init_media_public_api(app, mdb, store)
    audit = AuditLog(mdb)
    files = mdb["sd_media_files"]
    uploads = MediaUploads(mdb, store)
    router = APIRouter(prefix="/sd/media", tags=["stardream"])

    async def superuser(user: User = Depends(current_active_user)) -> User:
        if not user.is_superuser:
            raise HTTPException(403, "not_allowed")
        return user

    @router.get("/services", response_model=LibraryLinks)
    async def links(_: User = Depends(superuser)):
        return await mdb["sd_settings"].find_one({"_id": SERVICES}, {"_id": 0}) or {}

    @router.put("/services")
    async def set_links(data: LibraryLinks, user: User = Depends(superuser)):
        await mdb["sd_settings"].update_one(
            {"_id": SERVICES}, {"$set": data.model_dump()}, upsert=True
        )
        await audit.record("media.services", SERVICES, actor=user)
        return data

    @router.get("/{oid}/files")
    async def list_files(
        oid: UUID, page: int = Query(1, ge=1, le=1000000), _: User = Depends(superuser)
    ):
        await org_ops.get_org_by_id(oid)
        query = {"oid": oid, "retiring": {"$ne": True}}
        items = (
            await files.find(
                query,
                {
                    "_id": 1,
                    "kind": 1,
                    "size": 1,
                    "format": 1,
                    "publication": 1,
                    "created": 1,
                    "hash": 1,
                    "sync.status": 1,
                },
            )
            .sort("_id", 1)
            .skip((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE)
            .to_list(PAGE_SIZE)
        )
        for item in items:
            item["id"] = item.pop("_id")
            item["managed"] = is_managed(item)
            item.pop("sync", None)
        return {
            "items": items,
            "page": page,
            "pageSize": PAGE_SIZE,
            "total": await files.count_documents(query),
        }

    async def receipt(oid: UUID, file_id: UUID, existing: bool):
        before = await files.count_documents(
            {"oid": oid, "retiring": {"$ne": True}, "_id": {"$lt": file_id}}
        )
        return {"id": file_id, "existing": existing, "page": before // PAGE_SIZE + 1}

    @router.post("/{oid}/files", status_code=201)
    async def ingest(
        oid: UUID,
        request: Request,
        fmt: Format = Query(alias="format"),
        user: User = Depends(superuser),
    ):
        org = await org_ops.get_org_by_id(oid)
        if org.readOnly:
            raise HTTPException(403, "org_read_only")
        limit = (await storage_ops.sd_settings.get_system()).storage.maxUploadBytes
        raw = request.headers.get("content-length", "")
        if not re.fullmatch("[0-9]{1,20}", raw) or int(raw) == 0:
            raise HTTPException(411, "length_required")
        size = int(raw)
        if size > limit:
            raise HTTPException(413, "media_too_large")
        kind = "ebook" if fmt in FORMATS["ebook"] else "audiobook"
        digest = hashlib.sha256()
        total = 0
        # Read only after authentication and size checks. No user-supplied
        # filename or remote URL is used as a filesystem or object path.
        with TemporaryFile() as source:
            async for chunk in request.stream():
                total += len(chunk)
                if total > size:
                    raise HTTPException(400, "invalid_media_length")
                digest.update(chunk)
                await run_in_threadpool(source.write, chunk)
            await run_in_threadpool(source.seek, 0)
            if total != size or not valid_prefix(
                fmt, await run_in_threadpool(source.read, 128)
            ):
                raise HTTPException(400, "invalid_media")
            checksum = digest.hexdigest()
            # Keep repeat imports private unless a curator explicitly publishes.
            same_content = {
                "oid": oid,
                "format": fmt,
                "hash": checksum,
                "retiring": {"$ne": True},
            }
            existing = await files.find_one(same_content, {"_id": 1})
            if existing:
                return await receipt(oid, existing["_id"], True)
            # Reserve organization capacity against the current limits. Leave
            # ambiguous writes charged until the operator reconciles the record.
            if not await store.reserve(oid, size):
                raise HTTPException(409, "storage_quota_reached")
            try:
                file_id = await store.ingest(
                    org, kind, source, size=size, sha256=checksum, media_format=fmt
                )
            except MediaIngestCancelled:
                await org_ops.inc_org_bytes_stored(oid, -size, type_="upload")
                raise
            except MediaStorageError as exc:
                if exc.code != "ingest_uncertain":
                    await org_ops.inc_org_bytes_stored(oid, -size, type_="upload")
                if exc.code == "duplicate_media":
                    winner = await files.find_one(same_content, {"_id": 1})
                    if winner:
                        return await receipt(oid, winner["_id"], True)
                raise _http_error(exc) from exc
        await audit.record(
            "media.ingest",
            str(file_id),
            actor=user,
            details={"oid": str(oid), "format": fmt, "size": size},
        )
        return await receipt(oid, file_id, False)

    async def upload_status(oid: UUID, doc: dict[str, Any]) -> dict[str, Any]:
        done = doc["state"] == "done"
        return {
            "id": doc["_id"],
            "state": doc["state"],
            "partSize": doc["partSize"],
            "parts": doc["partCount"],
            "received": sorted(int(number) for number in doc["parts"]),
            "error": doc.get("error"),
            "file": await receipt(oid, doc["fileId"], doc["existing"])
            if done
            else None,
        }

    @router.post("/{oid}/uploads", status_code=201)
    async def open_upload(oid: UUID, data: NewUpload, user: User = Depends(superuser)):
        org = await org_ops.get_org_by_id(oid)
        if org.readOnly:
            raise HTTPException(403, "org_read_only")
        limit = (await storage_ops.sd_settings.get_system()).storage.maxUploadBytes
        if data.size > limit:
            raise HTTPException(413, "media_too_large")
        kind = "ebook" if data.format in FORMATS["ebook"] else "audiobook"
        try:
            doc = await uploads.create(org, kind, data.format, data.size, data.replaces)
        except MediaStorageError as exc:
            raise _http_error(exc) from exc
        await audit.record(
            "media.replace" if data.replaces else "media.upload",
            str(data.replaces or doc["_id"]),
            actor=user,
            details={"oid": str(oid), "format": data.format, "size": data.size},
        )
        return await upload_status(oid, doc)

    @router.get("/{oid}/uploads/{upload_id}")
    async def get_upload(oid: UUID, upload_id: UUID, _: User = Depends(superuser)):
        try:
            doc = await uploads.settle(await uploads.get(oid, upload_id))
        except MediaStorageError as exc:
            raise _http_error(exc) from exc
        return await upload_status(oid, doc)

    @router.put("/{oid}/uploads/{upload_id}/parts/{number}", status_code=204)
    async def put_part(
        oid: UUID,
        upload_id: UUID,
        number: int,
        request: Request,
        _: User = Depends(superuser),
    ):
        try:
            doc = await uploads.get(oid, upload_id)
            length = uploads.part_length(doc, number)
            body = bytearray()
            async for chunk in request.stream():
                body += chunk
                if len(body) > length:
                    raise MediaStorageError("invalid_media_length")
            if number == 1 and not valid_prefix(doc["format"], bytes(body[:128])):
                raise MediaStorageError("invalid_media")
            await uploads.put_part(doc, number, bytes(body))
        except MediaStorageError as exc:
            raise _http_error(exc) from exc

    @router.post("/{oid}/uploads/{upload_id}/complete", status_code=202)
    async def complete_upload(oid: UUID, upload_id: UUID, _: User = Depends(superuser)):
        try:
            doc = await uploads.complete(await uploads.get(oid, upload_id))
        except MediaStorageError as exc:
            raise _http_error(exc) from exc
        return await upload_status(oid, doc)

    @router.delete("/{oid}/uploads/{upload_id}")
    async def abort_upload(oid: UUID, upload_id: UUID, _: User = Depends(superuser)):
        try:
            await uploads.abort(await uploads.get(oid, upload_id))
        except MediaStorageError as exc:
            raise _http_error(exc) from exc
        return {"deleted": True}

    @router.delete("/{oid}/files/{file_id}")
    async def delete_file(oid: UUID, file_id: UUID, user: User = Depends(superuser)):
        await org_ops.get_org_by_id(oid)
        try:
            gone = await store.remove(oid, file_id)
        except MediaStorageError as exc:
            raise _http_error(exc) from exc
        await audit.record(
            "media.delete",
            str(file_id),
            actor=user,
            details={
                "oid": str(oid),
                "format": gone["format"],
                "size": gone["size"],
                "title": (gone.get("publication") or {}).get("title"),
            },
        )
        return {"deleted": True}

    @router.put("/{oid}/files/{file_id}")
    async def publish(
        oid: UUID, file_id: UUID, data: Publication, user: User = Depends(superuser)
    ):
        org = await org_ops.get_org_by_id(oid)
        if org.readOnly and data.public:
            raise HTTPException(403, "org_read_only")
        result = await files.update_one(
            {
                "_id": file_id,
                "oid": oid,
                "retiring": {"$ne": True},
                "format": {"$in": list(MIME)},
            },
            {"$set": {"publication": data.model_dump(), "modified": dt_now()}},
        )
        if not result.matched_count:
            raise HTTPException(404, "media_not_found")
        await audit.record(
            "media.publication",
            str(file_id),
            actor=user,
            details={
                "oid": str(oid),
                "public": data.public,
                "allowDownload": data.allowDownload,
            },
        )
        return data

    app.include_router(router)
