"""Bounded, on-demand download of a single hostname from a shared collection."""

import asyncio
import hashlib
import re
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from ipaddress import IPv6Address
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from ..models import CrawlFile, Organization
from . import storage_io
from .portal import LIVE

if TYPE_CHECKING:
    from ..colls import CollectionOps

MAX_FILES = 256
MAX_INPUT = 2 * 1024**3
STAGING_SECONDS = 180
_slot = asyncio.Lock()


def wacz_disposition(name: str) -> str:
    """Use ASCII fallback and RFC 5987 for Unicode, stripping path separators."""
    stem = re.sub(r'[\x00-\x1f\x7f/\\":]', "_", name).strip(". ") or "archive"
    fallback = stem if stem.isascii() else "archive"
    return (
        f'attachment; filename="{fallback}.wacz"; '
        f"filename*=UTF-8''{quote(stem, safe='')}.wacz"
    )


def _hostname(value: str) -> str:
    # Browser URL.hostname supplies ASCII (including punycode and bracketed IPv6).
    # This value only filters local archive contents, never a storage address.
    host = value.lower()
    if ":" in host and "%" not in host:
        try:
            return str(
                IPv6Address(
                    host[1:-1] if host.startswith("[") and host.endswith("]") else host
                )
            )
        except ValueError:
            pass
    if len(host) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split(".")
    ):
        raise HTTPException(400, "invalid_host")
    return host


async def export_slot() -> AsyncIterator[ExitStack]:
    """Hold one slot per process through the last byte or client disconnect."""
    if _slot.locked():
        raise HTTPException(429, "export_busy", headers={"Retry-After": "10"})
    async with _slot:
        with ExitStack() as cleanup:
            yield cleanup


async def _members(
    colls: "CollectionOps", oid: UUID, coll_id: UUID
) -> tuple[list[tuple[str, CrawlFile]], int]:
    """Archives of the collection, then the ones outside it that they need.

    The number says how many files belong to the collection itself.
    """
    # The page index may be stale or incomplete, and resources in other WACZ
    # segments can be needed for replay. Never silently export a subset.
    cursor = (
        colls.crawls.find(
            {
                **LIVE,
                "oid": oid,
                "collectionIds": coll_id,
                "files.0": {"$exists": True},
            },
            {"_id": 1, "files": 1, "requiresCrawls": 1},
        )
        .sort("_id", 1)
        .limit(MAX_FILES + 1)
    )
    sources: list[tuple[str, CrawlFile]] = []
    total = 0
    required: set[str] = set()

    def add(item: dict[str, Any]) -> None:
        nonlocal total
        for raw in item["files"]:
            file = CrawlFile.model_validate(raw)
            if file.size <= 0:
                raise HTTPException(422, "invalid_archive")
            total += file.size
            if total > MAX_INPUT or len(sources) >= MAX_FILES:
                raise HTTPException(413, "export_too_large")
            sources.append((item["_id"], file))

    members = set()
    async for item in cursor:
        members.add(item["_id"])
        required.update(item.get("requiresCrawls") or [])
        add(item)
    count = len(sources)
    if required - members:
        async for item in (
            colls.crawls.find(
                {**LIVE, "oid": oid, "_id": {"$in": sorted(required - members)}},
                {"_id": 1, "files": 1},
            )
            .sort("_id", 1)
            .limit(MAX_FILES + 1)
        ):
            add(item)
    return sources, count


async def _staged_file(
    colls: "CollectionOps", org: Organization, file: CrawlFile, target: BinaryIO
) -> None:
    """Resolve the same replica as replay, then read the object by key."""
    ops = colls.storage_ops
    refs = await ops.sign_storage_refs(file.storage, [file.filename])
    storage = ops.get_org_storage_by_ref(org, refs[file.filename])
    digest = hashlib.sha256()
    remaining = file.size
    async with storage_io.s3_client(storage) as (client, bucket, prefix):
        response = await client.get_object(Bucket=bucket, Key=prefix + file.filename)
        body = response["Body"]
        async with body:
            if response["ContentLength"] != remaining:
                raise HTTPException(409, "archive_changed")
            async for chunk in body.iter_chunks(storage_io.CHUNK_BYTES):
                remaining -= len(chunk)
                if remaining < 0:
                    raise HTTPException(409, "archive_changed")
                digest.update(chunk)
                await run_in_threadpool(target.write, chunk)
    expected = storage_io.normalize_sha256(file.hash)
    if remaining or (expected and digest.hexdigest() != expected):
        raise HTTPException(409, "archive_changed")
    await run_in_threadpool(target.seek, 0)


def _stream(output: BinaryIO) -> Iterator[bytes]:
    while chunk := output.read(storage_io.CHUNK_BYTES):
        yield chunk


async def download_site(
    colls: "CollectionOps",
    org: Organization,
    coll_id: UUID,
    host: str,
    cleanup: ExitStack,
) -> StreamingResponse:
    """Caller verifies public/unlisted access and download permission first."""
    from .site_wacz import ExportTooLarge, InvalidArchive, NoSitePages, export_site

    host = _hostname(host)
    try:
        members = await _members(colls, org.id, coll_id)
        archives, count = members
        if not count:
            raise HTTPException(404, "site_not_found")
        output = cleanup.enter_context(tempfile.TemporaryFile())
        with ExitStack() as sources:
            files = []
            async with asyncio.timeout(STAGING_SECONDS):
                for _, file in archives:
                    source = sources.enter_context(tempfile.TemporaryFile())
                    await _staged_file(colls, org, file, source)
                    files.append(source)
            # Cancelling an asyncio waiter does not stop a running thread.
            # Keep the slot and streams alive until the writer has finished.
            writer = asyncio.create_task(
                run_in_threadpool(
                    export_site, files[:count], output, host, files[count:]
                )
            )
            try:
                await asyncio.shield(writer)
            except asyncio.CancelledError:
                await asyncio.gather(writer, return_exceptions=True)
                raise
        size = await run_in_threadpool(output.seek, 0, 2)
        await run_in_threadpool(output.seek, 0)
    except HTTPException:
        raise
    except TimeoutError as exc:
        raise HTTPException(504, "export_timeout") from exc
    except ExportTooLarge as exc:
        raise HTTPException(413, "export_too_large") from exc
    except NoSitePages as exc:
        raise HTTPException(404, "site_not_found") from exc
    except InvalidArchive as exc:
        raise HTTPException(422, "invalid_archive") from exc
    except Exception as exc:
        # Keep S3 endpoints, object keys and temporary filenames private.
        raise HTTPException(502, "export_failed") from exc

    # Do not send response headers before rechecking the files and permission
    # after the potentially lengthy export. Bytes already sent can't be revoked.
    if await _members(colls, org.id, coll_id) != members:
        raise HTTPException(409, "collection_changed")
    current = await colls.get_collection(coll_id, org.id, public_or_unlisted_only=True)
    if current.allowPublicDownload is False:
        raise HTTPException(403, "not_allowed")
    return StreamingResponse(
        _stream(output),
        media_type="application/wacz+zip",
        headers={
            "Content-Disposition": wacz_disposition(host),
            "Content-Length": str(size),
            "Cache-Control": "private, no-store",
        },
    )
