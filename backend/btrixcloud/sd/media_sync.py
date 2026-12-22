"""Safe, read-only offline snapshot importer and sync CLI for ebooks and audiobooks."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import stat
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast
from uuid import UUID

from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..db import init_db
from ..emailsender import EmailSender
from ..invites import InviteOps
from ..models import Organization
from ..orgs import OrgOps
from ..storages import StorageOps
from ..users import UserManager
from ..utils import dt_now
from .audit import AuditLog
from .docker_crawl_manager import DockerCrawlManager
from .file_catalog import MEDIA_FILES
from .media_api import FORMATS, Format, valid_prefix
from .media_sources import (
    MediaSourceError,
    discover_audiobookshelf,
    discover_calibre,
)
from .media_storage import MediaIngestCancelled, MediaStorage, MediaStorageError

SourceKind = Literal["calibre", "audiobookshelf"]
MediaKind = Literal["ebook", "audiobook"]
SyncAction = Literal[
    "create",
    "update_metadata",
    "relink",
    "replace_content",
    "unchanged",
    "withdraw",
    "conflict",
]

SOURCE_TO_MEDIA_KIND: dict[SourceKind, MediaKind] = {
    "calibre": "ebook",
    "audiobookshelf": "audiobook",
}
_CHUNK_BYTES = 262144
_DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024**3


class MediaSyncError(Exception):
    """Stable error code for offline media sync failures."""

    def __init__(self, code: str, message: str | None = None):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


@dataclass(frozen=True)
class PreflightItem:
    """Validated media entry discovered from a stationary local snapshot."""

    source_key: str
    path: Path
    kind: MediaKind
    format: Format
    size: int
    sha256: str
    title: str
    authors: list[str]
    description: str


@dataclass
class SyncItemPlan:
    """Planned or executed action for one snapshot item or withdrawn record."""

    action: SyncAction
    source_key: str
    format: str
    size: int
    sha256: str
    title: str
    file_id: UUID | None = None
    replaced_id: UUID | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        if self.file_id is not None:
            raw["file_id"] = str(self.file_id)
        if self.replaced_id is not None:
            raw["replaced_id"] = str(self.replaced_id)
        return raw


@dataclass
class SyncReport:
    """Structured summary of a dry-run or live snapshot sync."""

    oid: UUID
    org_slug: str
    source_kind: SourceKind
    source_id: str
    dry_run: bool
    withdraw_missing: bool
    items: list[SyncItemPlan] = field(default_factory=list)
    conflicts: list[SyncItemPlan] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    bytes_added: int = 0
    quota_exceeded: bool = False

    def recompute_counts(self) -> None:
        counter: Counter[str] = Counter(item.action for item in self.items)
        for action in (
            "create",
            "update_metadata",
            "relink",
            "replace_content",
            "unchanged",
            "withdraw",
            "conflict",
        ):
            counter.setdefault(action, 0)
        self.counts = dict(counter)

    def to_dict(self) -> dict[str, Any]:
        self.recompute_counts()
        return {
            "oid": str(self.oid),
            "org_slug": self.org_slug,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "dry_run": self.dry_run,
            "withdraw_missing": self.withdraw_missing,
            "bytes_added": self.bytes_added,
            "quota_exceeded": self.quota_exceeded,
            "counts": self.counts,
            "items": [item.to_dict() for item in self.items],
            "conflicts": [item.to_dict() for item in self.conflicts],
        }


def default_source_id(kind: SourceKind, root: Path) -> str:
    """Deterministic sourceId derived from snapshot kind and normalized path."""
    norm = Path(os.path.normpath(root.absolute())).as_posix()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    return f"{kind}:{digest}"


def _open_readonly(path: Path) -> BinaryIO:
    """Open a regular file read-only without following symlinks or reparse points."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise MediaSyncError("unsafe_media_file", str(exc)) from exc
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    ):
        raise MediaSyncError("unsafe_media_file", f"Links are not supported: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise MediaSyncError("unsafe_media_file", f"Not a regular file: {path}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise MediaSyncError("unsafe_media_file", str(exc)) from exc
    try:
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    try:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise MediaSyncError("unsafe_media_file", f"Not a regular file: {path}")
        if (
            info.st_ino
            and st.st_ino
            and (info.st_dev, info.st_ino) != (st.st_dev, st.st_ino)
        ):
            raise MediaSyncError("unsafe_media_file", f"File changed on open: {path}")
    except BaseException:
        fh.close()
        raise
    return fh


def _inspect_file(path: Path, fmt: Format, max_bytes: int) -> tuple[int, str]:
    with _open_readonly(path) as fh:
        st = os.fstat(fh.fileno())
        if st.st_size <= 0:
            raise MediaSyncError("empty_media_file", f"Empty media file: {path}")
        if st.st_size > max_bytes:
            raise MediaSyncError(
                "media_too_large", f"File exceeds maxUploadBytes: {path}"
            )
        hasher = hashlib.sha256()
        head = b""
        total = 0
        while True:
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            if len(head) < 128:
                head += chunk[: 128 - len(head)]
            total += len(chunk)
            if total > max_bytes:
                raise MediaSyncError(
                    "media_too_large", f"File exceeds maxUploadBytes: {path}"
                )
            hasher.update(chunk)
        if total != st.st_size or total <= 0:
            raise MediaSyncError("integrity_error", f"Size changed reading: {path}")
        if not valid_prefix(fmt, head):
            raise MediaSyncError(
                "invalid_media", f"Invalid {fmt} header in {path.name}"
            )
        return total, hasher.hexdigest()


def _preflight_snapshot(
    kind: SourceKind,
    source: Path,
    max_upload_bytes: int,
    books: Path | None = None,
) -> list[PreflightItem]:
    """Exhaust discovery and verify every media binary before any DB/S3 write."""
    if kind not in SOURCE_TO_MEDIA_KIND:
        raise MediaSyncError("invalid_source_kind", f"Unknown kind: {kind}")
    if books is not None and kind != "calibre":
        raise MediaSyncError("invalid_media_source", "--books needs --kind calibre")
    abs_root = (books or source).absolute()
    discovered = list(
        discover_calibre(source.absolute(), books and abs_root)
        if kind == "calibre"
        else discover_audiobookshelf(abs_root)
    )
    media_kind = SOURCE_TO_MEDIA_KIND[kind]
    allowed_formats = set(FORMATS[media_kind])
    seen_keys: set[str] = set()
    seen_contents: set[tuple[str, str]] = set()
    items: list[PreflightItem] = []

    for entry in discovered:
        fmt_raw = entry.format.lower()
        if fmt_raw not in allowed_formats:
            raise MediaSyncError(
                "invalid_media", f"Unsupported {media_kind} format: {entry.format}"
            )
        fmt = cast(Format, fmt_raw)
        try:
            source_key = entry.path.relative_to(abs_root).as_posix()
        except ValueError as exc:
            raise MediaSyncError("unsafe_media_file", str(exc)) from exc
        if not source_key or source_key in seen_keys:
            raise MediaSyncError(
                "duplicate_source_key", f"Duplicate sourceKey in snapshot: {source_key}"
            )
        seen_keys.add(source_key)

        size, digest = _inspect_file(entry.path, fmt, max_upload_bytes)
        content_key = (fmt, digest)
        if content_key in seen_contents:
            raise MediaSyncError(
                "duplicate_snapshot_content",
                f"Duplicate ({fmt}, {digest}) content in snapshot",
            )
        seen_contents.add(content_key)

        items.append(
            PreflightItem(
                source_key=source_key,
                path=entry.path,
                kind=media_kind,
                format=fmt,
                size=size,
                sha256=digest,
                title=entry.title,
                authors=entry.authors,
                description=entry.description,
            )
        )
    return items


def _same_owner(doc: dict[str, Any], source_kind: SourceKind, source_id: str) -> bool:
    sync = doc.get("sync")
    return (
        isinstance(sync, dict)
        and sync.get("sourceKind") == source_kind
        and sync.get("sourceId") == source_id
    )


def _metadata_differs(doc: dict[str, Any], item: PreflightItem) -> bool:
    pub = doc.get("publication")
    if not isinstance(pub, dict):
        return True
    return (
        pub.get("title") != item.title
        or pub.get("authors") != item.authors
        or pub.get("description", "") != item.description
    )


async def _plan_sync(
    mdb: AsyncIOMotorDatabase,
    *,
    oid: UUID,
    org_slug: str,
    source_kind: SourceKind,
    source_id: str,
    items: list[PreflightItem],
    dry_run: bool,
    withdraw_missing: bool,
) -> tuple[SyncReport, dict[str, PreflightItem]]:
    files = mdb[MEDIA_FILES]
    by_content: dict[tuple[str, str], dict[str, Any]] = {}
    if items:
        content_filter = [{"format": p.format, "hash": p.sha256} for p in items]
        async for doc in files.find({"oid": oid, "$or": content_filter}):
            by_content[(doc["format"], doc["hash"])] = doc

    source_docs = await files.find(
        {
            "oid": oid,
            "sync.sourceKind": source_kind,
            "sync.sourceId": source_id,
            "retiring": {"$ne": True},
        }
    ).to_list(length=None)
    active_by_key: dict[str, dict[str, Any]] = {}
    for doc in source_docs:
        sync = doc.get("sync") or {}
        if sync.get("status") == "active" and isinstance(sync.get("sourceKey"), str):
            active_by_key[sync["sourceKey"]] = doc

    report = SyncReport(
        oid=oid,
        org_slug=org_slug,
        source_kind=source_kind,
        source_id=source_id,
        dry_run=dry_run,
        withdraw_missing=withdraw_missing,
    )
    by_key: dict[str, PreflightItem] = {}

    for item in items:
        by_key[item.source_key] = item
        existing = by_content.get((item.format, item.sha256))
        active_for_key = active_by_key.get(item.source_key)

        if existing is not None:
            if existing.get("retiring") is True:
                conflict = SyncItemPlan(
                    action="conflict",
                    source_key=item.source_key,
                    format=item.format,
                    size=item.size,
                    sha256=item.sha256,
                    title=item.title,
                    file_id=existing["_id"],
                    reason="retiring_media",
                )
                report.items.append(conflict)
                report.conflicts.append(conflict)
                continue

            if not _same_owner(existing, source_kind, source_id):
                sync_val = existing.get("sync")
                reason = (
                    "manual_upload_conflict"
                    if not isinstance(sync_val, dict)
                    else "other_source_conflict"
                )
                conflict = SyncItemPlan(
                    action="conflict",
                    source_key=item.source_key,
                    format=item.format,
                    size=item.size,
                    sha256=item.sha256,
                    title=item.title,
                    file_id=existing["_id"],
                    reason=reason,
                )
                report.items.append(conflict)
                report.conflicts.append(conflict)
                continue

            status = (existing.get("sync") or {}).get("status")
            existing_key = (existing.get("sync") or {}).get("sourceKey")
            if status == "active":
                if existing_key == item.source_key:
                    action: SyncAction = (
                        "update_metadata"
                        if _metadata_differs(existing, item)
                        else "unchanged"
                    )
                    report.items.append(
                        SyncItemPlan(
                            action=action,
                            source_key=item.source_key,
                            format=item.format,
                            size=item.size,
                            sha256=item.sha256,
                            title=item.title,
                            file_id=existing["_id"],
                        )
                    )
                else:
                    conflict = SyncItemPlan(
                        action="conflict",
                        source_key=item.source_key,
                        format=item.format,
                        size=item.size,
                        sha256=item.sha256,
                        title=item.title,
                        file_id=existing["_id"],
                        reason="active_source_key_conflict",
                    )
                    report.items.append(conflict)
                    report.conflicts.append(conflict)
            elif status in ("withdrawn", "superseded"):
                if active_for_key is not None:
                    report.items.append(
                        SyncItemPlan(
                            action="replace_content",
                            source_key=item.source_key,
                            format=item.format,
                            size=item.size,
                            sha256=item.sha256,
                            title=item.title,
                            file_id=existing["_id"],
                            replaced_id=active_for_key["_id"],
                        )
                    )
                else:
                    report.items.append(
                        SyncItemPlan(
                            action="relink",
                            source_key=item.source_key,
                            format=item.format,
                            size=item.size,
                            sha256=item.sha256,
                            title=item.title,
                            file_id=existing["_id"],
                        )
                    )
            else:
                conflict = SyncItemPlan(
                    action="conflict",
                    source_key=item.source_key,
                    format=item.format,
                    size=item.size,
                    sha256=item.sha256,
                    title=item.title,
                    file_id=existing["_id"],
                    reason="invalid_sync_state",
                )
                report.items.append(conflict)
                report.conflicts.append(conflict)
            continue

        # New (oid, format, hash)
        report.bytes_added += item.size
        if active_for_key is not None:
            report.items.append(
                SyncItemPlan(
                    action="replace_content",
                    source_key=item.source_key,
                    format=item.format,
                    size=item.size,
                    sha256=item.sha256,
                    title=item.title,
                    file_id=None,
                    replaced_id=active_for_key["_id"],
                )
            )
        else:
            report.items.append(
                SyncItemPlan(
                    action="create",
                    source_key=item.source_key,
                    format=item.format,
                    size=item.size,
                    sha256=item.sha256,
                    title=item.title,
                    file_id=None,
                )
            )

    if withdraw_missing:
        for doc in source_docs:
            sync = doc.get("sync") or {}
            doc_key = sync.get("sourceKey")
            if (
                sync.get("status") == "active"
                and isinstance(doc_key, str)
                and doc_key not in by_key
            ):
                pub = doc.get("publication") or {}
                report.items.append(
                    SyncItemPlan(
                        action="withdraw",
                        source_key=doc_key,
                        format=str(doc.get("format") or ""),
                        size=int(doc.get("size") or 0),
                        sha256=str(doc.get("hash") or ""),
                        title=str(pub.get("title") or ""),
                        file_id=doc["_id"],
                    )
                )

    org_doc = await mdb["organizations"].find_one(
        {"_id": oid}, {"bytesStored": 1, "quotas.storageQuota": 1}
    )
    used = int((org_doc or {}).get("bytesStored") or 0)
    quota = int(((org_doc or {}).get("quotas") or {}).get("storageQuota") or 0)
    if quota and report.bytes_added > 0 and used + report.bytes_added >= quota:
        report.quota_exceeded = True

    report.recompute_counts()
    return report, by_key


async def _reserve_org_quota(mdb: AsyncIOMotorDatabase, oid: UUID, size: int) -> None:
    used_expr = {"$ifNull": ["$bytesStored", 0]}
    quota_expr = {"$ifNull": ["$quotas.storageQuota", 0]}
    reserved = await mdb["organizations"].update_one(
        {
            "_id": oid,
            "readOnly": {"$ne": True},
            "$expr": {
                "$or": [
                    {"$eq": [quota_expr, 0]},
                    {"$lt": [{"$add": [used_expr, size]}, quota_expr]},
                ]
            },
        },
        {"$inc": {"bytesStored": size, "bytesStoredUploads": size}},
    )
    if not reserved.matched_count:
        raise MediaSyncError("storage_quota_reached")


def _private_publication(item: PreflightItem) -> dict[str, Any]:
    return {
        "title": item.title,
        "authors": item.authors,
        "description": item.description,
        "public": False,
        "allowDownload": False,
    }


async def sync_snapshot(
    mdb: AsyncIOMotorDatabase,
    org_ops: OrgOps,
    store: MediaStorage,
    audit: AuditLog,
    *,
    org: Organization,
    kind: SourceKind,
    source: Path,
    source_id: str | None = None,
    books: Path | None = None,
    dry_run: bool = False,
    withdraw_missing: bool = True,
    max_upload_bytes: int | None = None,
) -> SyncReport:
    """Discover, validate, plan, and optionally apply an offline media snapshot."""
    if org.id is None:
        raise MediaSyncError("invalid_org")
    if org.readOnly:
        raise MediaSyncError("org_read_only")

    if source_id is None:
        resolved_source_id = default_source_id(kind, source)
    else:
        resolved_source_id = source_id.strip()
        if not resolved_source_id or len(resolved_source_id) > 200:
            raise MediaSyncError("invalid_source_id")

    if max_upload_bytes is None:
        sd_settings = getattr(store.ops, "sd_settings", None)
        if sd_settings is not None:
            max_upload_bytes = (await sd_settings.get_system()).storage.maxUploadBytes
        else:
            max_upload_bytes = _DEFAULT_MAX_UPLOAD_BYTES

    try:
        items = _preflight_snapshot(kind, source, max_upload_bytes, books)
    except MediaSourceError as exc:
        raise MediaSyncError("invalid_media_source", str(exc)) from exc

    report, by_key = await _plan_sync(
        mdb,
        oid=org.id,
        org_slug=org.slug or str(org.id),
        source_kind=kind,
        source_id=resolved_source_id,
        items=items,
        dry_run=dry_run,
        withdraw_missing=withdraw_missing,
    )
    # An unmounted or half-copied folder looks like an empty library. Withdrawn
    # items come back private, so do not unpublish a whole source by accident.
    if not items and report.items:
        raise MediaSyncError(
            "empty_snapshot",
            "Snapshot has no media but this source has active items."
            " Check the folder, or use --no-withdraw-missing",
        )
    if dry_run:
        return report
    if report.quota_exceeded:
        raise MediaSyncError("storage_quota_reached")

    files = mdb[MEDIA_FILES]
    now = dt_now()

    for plan in report.items:
        if plan.action == "conflict":
            continue

        if plan.action == "withdraw":
            res = await files.update_one(
                {
                    "_id": plan.file_id,
                    "oid": org.id,
                    "retiring": {"$ne": True},
                    "sync.sourceKind": kind,
                    "sync.sourceId": resolved_source_id,
                    "sync.status": "active",
                },
                {
                    "$set": {
                        "publication.public": False,
                        "publication.allowDownload": False,
                        "sync.status": "withdrawn",
                        "sync.withdrawnAt": now,
                        "modified": now,
                    }
                },
            )
            if res.matched_count == 1:
                await audit.record(
                    "media.sync.withdraw",
                    str(plan.file_id),
                    details={
                        "oid": str(org.id),
                        "sourceKind": kind,
                        "sourceId": resolved_source_id,
                        "sourceKey": plan.source_key,
                    },
                )
            continue

        item = by_key[plan.source_key]

        if plan.action == "unchanged":
            await files.update_one(
                {
                    "_id": plan.file_id,
                    "oid": org.id,
                    "retiring": {"$ne": True},
                    "sync.sourceKind": kind,
                    "sync.sourceId": resolved_source_id,
                    "sync.status": "active",
                },
                {"$set": {"sync.lastSeenAt": now}},
            )
            continue

        if plan.action == "update_metadata":
            await files.update_one(
                {
                    "_id": plan.file_id,
                    "oid": org.id,
                    "retiring": {"$ne": True},
                    "sync.sourceKind": kind,
                    "sync.sourceId": resolved_source_id,
                    "sync.status": "active",
                },
                {
                    "$set": {
                        "publication.title": item.title,
                        "publication.authors": item.authors,
                        "publication.description": item.description,
                        "sync.lastSeenAt": now,
                        "modified": now,
                    }
                },
            )
            await audit.record(
                "media.sync.metadata",
                str(plan.file_id),
                details={
                    "oid": str(org.id),
                    "sourceKind": kind,
                    "sourceId": resolved_source_id,
                    "sourceKey": item.source_key,
                },
            )
            continue

        if plan.action == "relink":
            res = await files.update_one(
                {
                    "_id": plan.file_id,
                    "oid": org.id,
                    "retiring": {"$ne": True},
                    "sync.sourceKind": kind,
                    "sync.sourceId": resolved_source_id,
                    "sync.status": {"$in": ["withdrawn", "superseded"]},
                },
                {
                    "$set": {
                        "publication": _private_publication(item),
                        "sync.sourceKey": item.source_key,
                        "sync.status": "active",
                        "sync.lastSeenAt": now,
                        "modified": now,
                    },
                    "$unset": {"sync.withdrawnAt": ""},
                },
            )
            if res.matched_count == 1:
                await audit.record(
                    "media.sync.relink",
                    str(plan.file_id),
                    details={
                        "oid": str(org.id),
                        "sourceKind": kind,
                        "sourceId": resolved_source_id,
                        "sourceKey": item.source_key,
                    },
                )
            continue

        if plan.action in ("create", "replace_content"):
            if plan.file_id is None:
                await _reserve_org_quota(mdb, org.id, item.size)
                with _open_readonly(item.path) as stream:
                    try:
                        file_id = await store.ingest(
                            org,
                            item.kind,
                            stream,
                            size=item.size,
                            sha256=item.sha256,
                            media_format=item.format,
                        )
                    except MediaIngestCancelled:
                        await org_ops.inc_org_bytes_stored(
                            org.id, -item.size, type_="upload"
                        )
                        raise
                    except MediaStorageError as exc:
                        if exc.code != "ingest_uncertain":
                            await org_ops.inc_org_bytes_stored(
                                org.id, -item.size, type_="upload"
                            )
                        if exc.code == "duplicate_media":
                            plan.action = "conflict"
                            plan.reason = "concurrent_duplicate_media"
                            report.conflicts.append(plan)
                            continue
                        raise MediaSyncError(exc.code) from exc

                await files.update_one(
                    {"_id": file_id, "oid": org.id, "retiring": {"$ne": True}},
                    {
                        "$set": {
                            "publication": _private_publication(item),
                            "sync": {
                                "sourceKind": kind,
                                "sourceId": resolved_source_id,
                                "sourceKey": item.source_key,
                                "status": "active",
                                "lastSeenAt": now,
                            },
                            "modified": now,
                        }
                    },
                )
                plan.file_id = file_id
            else:
                # Replace active key by relinking an existing same-owner withdrawn/superseded item.
                await files.update_one(
                    {
                        "_id": plan.file_id,
                        "oid": org.id,
                        "retiring": {"$ne": True},
                        "sync.sourceKind": kind,
                        "sync.sourceId": resolved_source_id,
                        "sync.status": {"$in": ["withdrawn", "superseded"]},
                    },
                    {
                        "$set": {
                            "publication": _private_publication(item),
                            "sync.sourceKey": item.source_key,
                            "sync.status": "active",
                            "sync.lastSeenAt": now,
                            "modified": now,
                        },
                        "$unset": {"sync.withdrawnAt": ""},
                    },
                )

            if plan.action == "replace_content" and plan.replaced_id is not None:
                await files.update_one(
                    {
                        "_id": plan.replaced_id,
                        "oid": org.id,
                        "retiring": {"$ne": True},
                        "sync.sourceKind": kind,
                        "sync.sourceId": resolved_source_id,
                        "sync.status": "active",
                    },
                    {
                        "$set": {
                            "publication.public": False,
                            "publication.allowDownload": False,
                            "sync.status": "superseded",
                            "modified": now,
                        }
                    },
                )
                await audit.record(
                    "media.sync.replace",
                    str(plan.file_id),
                    details={
                        "oid": str(org.id),
                        "sourceKind": kind,
                        "sourceId": resolved_source_id,
                        "sourceKey": item.source_key,
                        "replacedId": str(plan.replaced_id),
                        "format": item.format,
                        "size": item.size,
                    },
                )
            else:
                await audit.record(
                    "media.sync.ingest",
                    str(plan.file_id),
                    details={
                        "oid": str(org.id),
                        "sourceKind": kind,
                        "sourceId": resolved_source_id,
                        "sourceKey": item.source_key,
                        "format": item.format,
                        "size": item.size,
                    },
                )

    report.recompute_counts()
    return report


async def _resolve_org(org_ops: OrgOps, selector: str) -> Organization:
    cleaned = selector.strip()
    if not cleaned:
        raise MediaSyncError("invalid_org")
    try:
        oid = UUID(cleaned)
    except ValueError:
        try:
            return await org_ops.get_org_by_slug(cleaned)
        except HTTPException as exc:
            raise MediaSyncError(str(exc.detail)) from exc
    try:
        return await org_ops.get_org_by_id(oid)
    except HTTPException as exc:
        raise MediaSyncError(str(exc.detail)) from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m btrixcloud.sd.media_sync",
        description="Import or sync an offline Calibre or Audiobookshelf snapshot.",
    )
    parser.add_argument("--org", required=True, help="Organization UUID or slug")
    parser.add_argument(
        "--kind",
        required=True,
        choices=("calibre", "audiobookshelf"),
        help="Offline snapshot source kind",
    )
    parser.add_argument("--source", required=True, help="Local snapshot directory path")
    parser.add_argument(
        "--books",
        default=None,
        help="Folder with the book files, if metadata.db is kept elsewhere (Calibre)",
    )
    parser.add_argument(
        "--source-id",
        default=None,
        help="Stable source identifier (defaults to a deterministic kind+path key)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify files and print planned Mongo/S3 actions without mutating state",
    )
    parser.add_argument(
        "--withdraw-missing",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Withdraw active synced items from this source absent from the snapshot",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON report",
    )
    return parser


async def run_cli(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint using standalone DockerCrawlManager bootstrap (never k8s)."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    if "DEPLOY_MODE" not in os.environ and not os.environ.get("STORAGES_JSON"):
        os.environ["DEPLOY_MODE"] = "docker"

    dbclient, mdb = init_db()
    try:
        crawl_manager = DockerCrawlManager(mdb)
        email = EmailSender()
        invite_ops = InviteOps(mdb, email)
        user_manager = UserManager(mdb, email, invite_ops)
        org_ops = OrgOps(dbclient, mdb, invite_ops, user_manager, crawl_manager)
        storage_ops = StorageOps(org_ops, crawl_manager, mdb)
        await storage_ops.registry.refresh()
        store = MediaStorage(mdb, storage_ops)
        audit = AuditLog(mdb)
        org = await _resolve_org(org_ops, args.org)
        max_bytes = (await storage_ops.sd_settings.get_system()).storage.maxUploadBytes
        report = await sync_snapshot(
            mdb,
            org_ops,
            store,
            audit,
            org=org,
            kind=cast(SourceKind, args.kind),
            source=Path(args.source),
            source_id=args.source_id,
            books=Path(args.books) if args.books else None,
            dry_run=bool(args.dry_run),
            withdraw_missing=bool(args.withdraw_missing),
            max_upload_bytes=max_bytes,
        )
    except MediaSyncError as exc:
        if args.as_json:
            sys.stdout.write(
                json.dumps({"error": exc.code, "message": str(exc)}) + "\n"
            )
        else:
            sys.stderr.write(f"error: {exc.code}: {exc}\n")
        return 1
    finally:
        dbclient.close()

    if args.as_json:
        sys.stdout.write(json.dumps(report.to_dict(), ensure_ascii=False) + "\n")
    else:
        counts = report.to_dict()["counts"]
        sys.stdout.write(
            f"sync {'dry-run' if report.dry_run else 'complete'} "
            f"org={report.org_slug} kind={report.source_kind} "
            f"source_id={report.source_id} counts={counts}\n"
        )
    if report.conflicts or report.quota_exceeded:
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(run_cli(argv))


if __name__ == "__main__":
    raise SystemExit(main())
