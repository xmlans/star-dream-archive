"""Every file record, bucket by bucket (design 2.8-2.10).

File records live in five collections:

- ``crawls``: ``files``, ``qa.files`` and ``qaFinished.<run>.files`` (lists)
- ``profiles``: ``resource``
- ``file_uploads``: the document itself (seed files)
- ``collections``: ``thumbnail``
- ``sd_media_files``: the document itself (books and audio)

``collections.indexFile`` (the dedupe index) is left out on purpose: it is
derived data rewritten in place, and design 2.9 keeps it where it is. Files
in org custom storages (``storage.custom``) are left out too.

``iter_docs`` reads the collections page by page in ``_id`` order and yields
a cursor after each document, so long jobs can stop and continue later
without holding a server-side cursor open.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from motor.motor_asyncio import AsyncIOMotorDatabase

from .worker_jobs import check_leadership

MEDIA_FILES = "sd_media_files"
ROOT_COLLECTIONS = ("file_uploads", MEDIA_FILES)
# Positions are persisted in worker cursors. Only append new collections.
CATALOG_COLLECTIONS = ("crawls", "profiles", "file_uploads", "collections", MEDIA_FILES)
ROOT = ""
PAGE_SIZE = 50

PROJECTIONS: dict[str, dict[str, int]] = {
    "crawls": {"oid": 1, "files": 1, "qa.files": 1, "qaFinished": 1},
    "profiles": {"oid": 1, "resource": 1},
    "file_uploads": {"oid": 1, "filename": 1, "size": 1, "hash": 1, "storage": 1},
    "collections": {"oid": 1, "thumbnail": 1},
    MEDIA_FILES: {
        "oid": 1,
        "filename": 1,
        "size": 1,
        "hash": 1,
        "storage": 1,
        "retiring": 1,
    },
}


@dataclass(frozen=True)
class FileRef:
    """Where a file record lives: collection, document ``_id`` and field
    path (``""`` for the document itself)."""

    collection: str
    doc_id: Any
    path: str

    @property
    def is_array(self) -> bool:
        """The path names a list of files (crawl files, QA files)."""
        return self.path == "files" or self.path.endswith(".files")

    def to_doc(self) -> dict[str, Any]:
        """Stored form."""
        return {"collection": self.collection, "docId": self.doc_id, "path": self.path}

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> "FileRef":
        """From the stored form."""
        return cls(doc["collection"], doc["docId"], doc["path"])


@dataclass(frozen=True)
class FileEntry:
    """One file record in a registry bucket."""

    ref: FileRef
    oid: UUID | None
    filename: str
    size: int
    hash: str | None
    storage_name: str


@dataclass(frozen=True)
class CatalogCursor:
    """Position after a document: index into CATALOG_COLLECTIONS and the
    last ``_id`` done there."""

    collection_index: int = 0
    last_id: Any = None

    def to_doc(self) -> dict[str, Any]:
        """Stored form."""
        return {"collectionIndex": self.collection_index, "lastId": self.last_id}

    @classmethod
    def from_doc(cls, doc: dict[str, Any] | None) -> "CatalogCursor":
        """From the stored form (start if None)."""
        if not doc:
            return cls()
        return cls(doc.get("collectionIndex", 0), doc.get("lastId"))


def _file(
    ref: FileRef, oid: UUID | None, raw: Any, storage_id: str | None
) -> FileEntry | None:
    if not isinstance(raw, dict):
        return None
    if ref.collection == MEDIA_FILES and raw.get("retiring"):
        return None
    storage = raw.get("storage") or {}
    name, filename = storage.get("name"), raw.get("filename")
    if not name or not filename or storage.get("custom"):
        return None
    if storage_id is not None and name != storage_id:
        return None
    return FileEntry(
        ref, oid, filename, int(raw.get("size") or 0), raw.get("hash"), name
    )


def _get_path(doc: dict[str, Any], path: str) -> Any:
    if path == ROOT:
        return doc
    value: Any = doc
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _paths(collection: str, doc: dict[str, Any]) -> list[str]:
    if collection == "crawls":
        paths = ["files", "qa.files"]
        finished = doc.get("qaFinished")
        if isinstance(finished, dict):
            # run ids are plain keys; anything an update path cannot name is skipped
            paths += [
                f"qaFinished.{run}.files"
                for run in sorted(finished)
                if "." not in run and not run.startswith("$")
            ]
        return paths
    if collection == "profiles":
        return ["resource"]
    if collection in ROOT_COLLECTIONS:
        return [ROOT]
    return ["thumbnail"]


def _items(ref: FileRef, value: Any) -> list[Any]:
    if ref.is_array:
        return value if isinstance(value, list) else []
    return [value]


def entries_of(
    collection: str, doc: dict[str, Any], storage_id: str | None = None
) -> list[FileEntry]:
    """File records in one document (only those in ``storage_id`` if given)."""
    oid = doc.get("oid")
    out: list[FileEntry] = []
    for path in _paths(collection, doc):
        ref = FileRef(collection, doc["_id"], path)
        for raw in _items(ref, _get_path(doc, path)):
            entry = _file(ref, oid, raw, storage_id)
            if entry:
                out.append(entry)
    return out


def _query(collection: str, storage_id: str | None, oid: UUID | None) -> dict[str, Any]:
    query: dict[str, Any] = {} if oid is None else {"oid": oid}
    finished_qa = {"qaFinished": {"$type": "object", "$ne": {}}}
    if collection == "crawls":
        if storage_id is None:
            query["$or"] = [
                {"files.0": {"$exists": True}},
                {"qa.files.0": {"$exists": True}},
                finished_qa,
            ]
        else:
            query["$or"] = [
                {"files.storage.name": storage_id},
                {"qa.files.storage.name": storage_id},
                finished_qa,
            ]
        return query
    if collection == MEDIA_FILES:
        query["retiring"] = {"$ne": True}
    field = {
        "profiles": "resource.storage.name",
        "file_uploads": "storage.name",
        MEDIA_FILES: "storage.name",
        "collections": "thumbnail.storage.name",
    }[collection]
    query[field] = storage_id if storage_id is not None else {"$exists": True}
    return query


async def iter_docs(
    mdb: AsyncIOMotorDatabase,
    *,
    storage_id: str | None = None,
    oid: UUID | None = None,
    after: CatalogCursor | None = None,
) -> AsyncIterator[tuple[CatalogCursor, list[FileEntry]]]:
    """(cursor after this document, its file records), document by document."""
    start = after or CatalogCursor()
    for index in range(start.collection_index, len(CATALOG_COLLECTIONS)):
        collection = CATALOG_COLLECTIONS[index]
        query = _query(collection, storage_id, oid)
        last = start.last_id if index == start.collection_index else None
        while True:
            page_query = dict(query)
            if last is not None:
                page_query["_id"] = {"$gt": last}
            docs = (
                await mdb[collection]
                .find(page_query, PROJECTIONS[collection])
                .sort("_id", 1)
                .limit(PAGE_SIZE)
                .to_list(PAGE_SIZE)
            )
            if not docs:
                break
            for doc in docs:
                last = doc["_id"]
                yield (
                    CatalogCursor(index, last),
                    entries_of(collection, doc, storage_id),
                )


async def count_files(
    mdb: AsyncIOMotorDatabase,
    *,
    storage_id: str | None = None,
    oid: UUID | None = None,
) -> tuple[int, int]:
    """(number of files, total bytes)."""
    count = total = 0
    async for _, entries in iter_docs(mdb, storage_id=storage_id, oid=oid):
        count += len(entries)
        total += sum(entry.size for entry in entries)
    return count, total


async def find_entry(
    mdb: AsyncIOMotorDatabase, ref: FileRef, filename: str
) -> FileEntry | None:
    """The file record ``filename`` at ``ref`` as it is now, or None."""
    if ref.path == ROOT:
        projection = PROJECTIONS[ref.collection]
    else:
        projection = {"oid": 1, ref.path: 1}
    doc = await mdb[ref.collection].find_one({"_id": ref.doc_id}, projection)
    if not doc:
        return None
    for raw in _items(ref, _get_path(doc, ref.path)):
        if isinstance(raw, dict) and raw.get("filename") == filename:
            return _file(ref, doc.get("oid"), raw, None)
    return None


async def find_in_doc(
    mdb: AsyncIOMotorDatabase, ref: FileRef, filename: str
) -> FileEntry | None:
    """``filename`` anywhere in the document of ``ref``, or None. QA files
    move from ``qa.files`` to ``qaFinished.<run>.files`` when a run ends, so
    a stored ref can go stale while the file still exists."""
    doc = await mdb[ref.collection].find_one(
        {"_id": ref.doc_id}, PROJECTIONS[ref.collection]
    )
    if not doc:
        return None
    for entry in entries_of(ref.collection, doc):
        if entry.filename == filename:
            return entry
    return None


async def ref_points_to(
    mdb: AsyncIOMotorDatabase,
    ref: FileRef,
    filename: str,
    storage_id: str | None = None,
) -> bool:
    """Does the record still name ``filename`` (in ``storage_id``, if given)?"""
    entry = await find_entry(mdb, ref, filename)
    return entry is not None and (
        storage_id is None or entry.storage_name == storage_id
    )


async def repoint(
    mdb: AsyncIOMotorDatabase, entry: FileEntry, source: str, target: str
) -> bool:
    """Move the record from bucket ``source`` to ``target`` if it still names
    the same file in ``source``. True if it was changed."""
    coll = mdb[entry.ref.collection]
    path = entry.ref.path
    match: dict[str, Any] = {
        "filename": entry.filename,
        "storage.name": source,
        "storage.custom": {"$ne": True},
        "hash": entry.hash,
        "size": entry.size,
    }
    if entry.ref.collection == MEDIA_FILES:
        match.update(oid=entry.oid, retiring={"$ne": True})
    check_leadership()
    if entry.ref.is_array:
        # A QA can finish during a copy, removing the original array.
        res = await coll.update_one(
            {"_id": entry.ref.doc_id, path: {"$elemMatch": match}},
            {"$set": {f"{path}.$.storage.name": target}},
        )
    else:
        prefix = f"{path}." if path else ""
        res = await coll.update_one(
            {
                "_id": entry.ref.doc_id,
                **{f"{prefix}{k}": v for k, v in match.items()},
            },
            {"$set": {f"{prefix}storage.name": target}},
        )
    return res.modified_count == 1
