"""Dedupe index for Docker mode, kept in MongoDB.

Replaces the per-collection kvrocks pod of Kubernetes mode. The crawler only
asks one question, "is this content hash stored already?", so external nodes
get a read-only lookup and never touch the index itself.

There is a single write operation, ``reconcile``: make the index of one
collection match the archives in that collection. Import, commit, removal and
deletion only queue it, so every step can be interrupted and repeated. Rows
come from the CDXJ of archives that are already stored and verified, never
from what a node claims.
"""

import asyncio
import gzip
import json
import os
import re
import zipfile
import zlib
from collections.abc import Collection as Ids
from collections.abc import Iterator
from datetime import timedelta
from itertools import islice
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID, uuid4

import structlog
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument, UpdateOne
from remotezip import RemoteZip

from ..models import (
    RUNNING_AND_WAITING_STATES,
    SUCCESSFUL_STATES,
    CrawlDedupeStats,
    CrawlFile,
    DedupeIndexStats,
    Organization,
)
from ..utils import dt_now
from . import storage_io
from .indexes import DEDUPE_CRAWLS as CRAWLS
from .indexes import DEDUPE_ENTRIES as ENTRIES
from .worker_jobs import WorkerContext, check_leadership

if TYPE_CHECKING:
    from ..storages import StorageOps

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

QUEUE = "sd_dedupe_queue"

BLOCKED = "archived_item_required_by_others"

MAX_LOOKUP = 200
HASH_PATTERN = r"^[A-Za-z0-9+/=_-]{16,128}$"
_HASH = re.compile(HASH_PATTERN)

# A revisit record costs about this much itself. The upstream indexer uses the
# same limit to decide what counts as redundant.
MIN_SIZE = 1000
MAX_LINE = 1 << 20
BATCH = 1000
# Fallbacks if the first archive with the content has just been removed.
CANDIDATES = 4
RETRY = timedelta(minutes=2)
# Lets the request that queued a collection finish its own writes first.
SETTLE = timedelta(seconds=3)

_BROKEN = (
    zipfile.BadZipFile,
    gzip.BadGzipFile,
    zlib.error,
    EOFError,
    UnicodeDecodeError,
)


class Row(NamedTuple):
    """One CDXJ line that matters for the index."""

    hash: str
    url: str
    ts: str
    size: int
    revisit: bool


# ----------------------------------------------------------------------------
# Queue


async def enqueue(
    mdb: AsyncIOMotorDatabase, coll_id: UUID, *, rebuild: bool = False
) -> None:
    """A new revision keeps changes made during a run queued."""
    values: dict[str, Any] = {
        "collId": coll_id,
        "revision": uuid4(),
        "queued": dt_now() + SETTLE,
    }
    if rebuild:
        values["rebuild"] = True
    await mdb[QUEUE].update_one({"_id": str(coll_id)}, {"$set": values}, upsert=True)


async def run_dedupe_queue(ctx: WorkerContext) -> None:
    """Worker job: bring queued collections up to date."""
    queue = ctx.mdb[QUEUE]
    async for job in queue.find({"queued": {"$lte": dt_now()}}).sort("queued", 1):
        match = {"_id": job["_id"], "revision": job["revision"]}
        try:
            complete = await reconcile(ctx, job)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("dedupe_reconcile_failed", coll_id=job["_id"])
            complete = False
        check_leadership()
        if complete:
            await queue.delete_one(match)
        else:
            await queue.update_one(match, {"$set": {"queued": dt_now() + RETRY}})


# ----------------------------------------------------------------------------
# Index contents


async def reconcile(ctx: WorkerContext, job: dict[str, Any]) -> bool:
    """Make one index match its collection. False if an archive must be retried."""
    mdb, coll_id = ctx.mdb, job["collId"]
    coll = await mdb["collections"].find_one(
        {"_id": coll_id, "indexState": {"$ne": None}}, {"oid": 1}
    )
    if not coll or job.get("rebuild"):
        check_leadership()
        await mdb[ENTRIES].delete_many({"c": coll_id})
        await mdb[CRAWLS].delete_many({"collId": coll_id})
        await mdb[QUEUE].update_one(
            {"_id": job["_id"], "revision": job["revision"]},
            {"$unset": {"rebuild": ""}},
        )
    if not coll:
        return True

    known = {
        doc["crawlId"]: doc["files"]
        async for doc in mdb[CRAWLS].find(
            {"collId": coll_id}, {"crawlId": 1, "files": 1}
        )
    }
    missing = []
    members = mdb["crawls"].find(
        {
            "oid": coll["oid"],
            "collectionIds": coll_id,
            "state": {"$in": list(SUCCESSFUL_STATES)},
            "files.0": {"$exists": True},
            "deleting": None,
            "deleted": {"$ne": True},
        },
        {"files.filename": 1},
    )
    # Originals first, so the savings of later archives can be computed.
    async for crawl in members.sort([("finished", 1), ("_id", 1)]):
        if known.pop(crawl["_id"], None) != _names(crawl):
            missing.append(crawl["_id"])

    for crawl_id in known:
        await _drop(mdb, coll_id, crawl_id)

    complete = True
    if missing:
        org = await ctx.org_ops.get_org_by_id(coll["oid"])
        for done, crawl_id in enumerate(missing):
            try:
                await _import(ctx.storage_ops, mdb, org, coll_id, crawl_id)
            except Exception:  # pylint: disable=broad-exception-caught
                # Storage may be down. Keep the other archives searchable.
                logger.exception(
                    "dedupe_import_failed", coll_id=coll_id, crawl_id=crawl_id
                )
                complete = False
            check_leadership()
            await mdb["collections"].update_one(
                {"_id": coll_id, "indexState": {"$ne": None}},
                {"$set": {"indexStats.updateProgress": (done + 1) / len(missing)}},
            )

    await _drop_stale_claims(mdb, coll_id)
    stats = await _collection_stats(mdb, coll_id)
    check_leadership()
    await mdb["collections"].update_one(
        {"_id": coll_id, "indexState": {"$ne": None}},
        {"$set": {"indexStats": stats.model_dump(), "indexState": "ready"}},
    )
    return complete


def _names(crawl: dict[str, Any]) -> list[str]:
    return [file["filename"] for file in crawl.get("files") or []]


async def _drop(mdb: AsyncIOMotorDatabase, coll_id: UUID, crawl_id: str) -> None:
    check_leadership()
    # Rows first: the crawl entry is what makes a later run look again.
    await mdb[ENTRIES].delete_many({"c": coll_id, "k": crawl_id})
    await mdb[CRAWLS].delete_one({"_id": f"{coll_id}:{crawl_id}"})


async def forget(mdb: AsyncIOMotorDatabase, crawl_id: str) -> None:
    """Offer nothing from an archive that may have lost files.

    Its ``CRAWLS`` entries stay, so that it is not imported again.
    """
    colls = await mdb[CRAWLS].distinct("collId", {"crawlId": crawl_id})
    await mdb[ENTRIES].delete_many({"c": {"$in": colls}, "k": crawl_id})


async def _drop_stale_claims(mdb: AsyncIOMotorDatabase, coll_id: UUID) -> None:
    """Crawls that ended without a result can leave claims behind."""
    claims = {
        doc["_id"]: set(doc["requiredByCrawls"])
        async for doc in mdb["crawls"].find(
            {"collectionIds": coll_id, "requiredByCrawls.0": {"$exists": True}},
            {"requiredByCrawls": 1},
        )
    }
    needed = await blockers(mdb, list(claims))
    for crawl_id, ids in claims.items():
        if stale := ids - needed.get(crawl_id, set()):
            check_leadership()
            await release(mdb, [crawl_id], stale)


async def _import(
    storage_ops: "StorageOps",
    mdb: AsyncIOMotorDatabase,
    org: Organization,
    coll_id: UUID,
    crawl_id: str,
) -> None:
    crawl = await mdb["crawls"].find_one(
        {"_id": crawl_id}, {"files": 1, "dedupeCollId": 1}
    )
    if not crawl:
        return
    await _drop(mdb, coll_id, crawl_id)
    # Lets a later run find the rows if this one stops halfway.
    await mdb[CRAWLS].insert_one(
        {
            "_id": f"{coll_id}:{crawl_id}",
            "collId": coll_id,
            "crawlId": crawl_id,
            "files": None,
        }
    )

    stats = CrawlDedupeStats()
    problems = []
    revisits: list[tuple[str, int]] = []
    for number, raw in enumerate(crawl["files"]):
        file = CrawlFile.model_validate(raw)
        refs = await storage_ops.sign_storage_refs(file.storage, [file.filename])
        storage = storage_ops.get_org_storage_by_ref(org, refs[file.filename])
        # Large archives can take longer than the default signature lasts.
        rows = cdx_rows(await storage_io.presign_get(storage, file.filename, 6 * 3600))
        while True:
            try:
                batch = await asyncio.to_thread(list, islice(rows, BATCH))
            except _BROKEN as exc:
                # Retrying cannot repair the file. Skip the rest of it.
                problems.append(f"{os.path.basename(file.filename)}: {exc}"[:200])
                logger.warning(
                    "dedupe_archive_unreadable", crawl_id=crawl_id, error=str(exc)
                )
                break
            if not batch:
                break
            check_leadership()
            stats.totalUrls += len(batch)
            stats.dupeUrls += sum(row.revisit for row in batch)
            originals = {
                row.hash: row
                for row in reversed(batch)
                if not row.revisit and row.size >= MIN_SIZE
            }
            if originals:
                result = await mdb[ENTRIES].bulk_write(
                    [
                        UpdateOne(
                            {"c": coll_id, "h": row.hash, "k": crawl_id},
                            {
                                "$setOnInsert": {
                                    "f": number,
                                    "u": row.url,
                                    "t": row.ts,
                                    "s": row.size,
                                }
                            },
                            upsert=True,
                        )
                        for row in originals.values()
                    ],
                    ordered=False,
                )
                stats.uniqueHashes += result.upserted_count
            stats.conservedSize += await _saved(
                mdb, coll_id, [(r.hash, r.size) for r in batch if r.revisit], revisits
            )
    # A revisit can be listed before the original of the same archive.
    stats.conservedSize += await _saved(mdb, coll_id, revisits, None)

    check_leadership()
    await mdb[CRAWLS].replace_one(
        {"_id": f"{coll_id}:{crawl_id}"},
        {
            "collId": coll_id,
            "crawlId": crawl_id,
            "files": _names(crawl),
            "size": sum(int(file["size"]) for file in crawl["files"]),
            "stats": stats.model_dump(),
            "problems": problems,
            "imported": dt_now(),
        },
        upsert=True,
    )
    if crawl.get("dedupeCollId") == coll_id:
        await mdb["crawls"].update_one(
            {"_id": crawl_id}, {"$set": {"dedupeStats": stats.model_dump()}}
        )


async def _saved(
    mdb: AsyncIOMotorDatabase,
    coll_id: UUID,
    revisits: list[tuple[str, int]],
    unknown: list[tuple[str, int]] | None,
) -> int:
    """Bytes not stored again. Revisits without a known original go to ``unknown``."""
    total = 0
    for start in range(0, len(revisits), BATCH):
        part = revisits[start : start + BATCH]
        sizes = {
            doc["h"]: doc["s"]
            async for doc in mdb[ENTRIES].find(
                {"c": coll_id, "h": {"$in": list({hash_ for hash_, _ in part})}},
                {"_id": 0, "h": 1, "s": 1},
            )
        }
        for hash_, size in part:
            if hash_ in sizes:
                total += max(0, sizes[hash_] - size)
            elif unknown is not None and len(unknown) < 100_000:
                unknown.append((hash_, size))
    return total


async def _collection_stats(
    mdb: AsyncIOMotorDatabase, coll_id: UUID
) -> DedupeIndexStats:
    stats = DedupeIndexStats(updateProgress=1)
    async for doc in mdb[CRAWLS].aggregate(
        [
            {"$match": {"collId": coll_id, "files": {"$ne": None}}},
            {
                "$group": {
                    "_id": None,
                    "totalCrawls": {"$sum": 1},
                    "totalCrawlSize": {"$sum": "$size"},
                    "totalUrls": {"$sum": "$stats.totalUrls"},
                    "dupeUrls": {"$sum": "$stats.dupeUrls"},
                    "conservedSize": {"$sum": "$stats.conservedSize"},
                }
            },
        ]
    ):
        doc.pop("_id")
        stats = stats.model_copy(update=doc)
    async for doc in mdb[ENTRIES].aggregate(
        [
            {"$match": {"c": coll_id}},
            {"$group": {"_id": "$h"}},
            {"$count": "hashes"},
        ],
        allowDiskUse=True,
    ):
        stats.uniqueHashes = doc["hashes"]
    return stats


def cdx_rows(url: str) -> Iterator[Row]:
    """Read only the CDXJ files of a remote WACZ. Blocking, for a worker thread."""
    with RemoteZip(
        url,
        timeout=storage_io.READ_TIMEOUT_SECONDS,
        headers={"User-Agent": storage_io.USER_AGENT},
        allow_redirects=False,
    ) as archive:
        for name in archive.namelist():
            if not name.startswith("indexes/") or not name.endswith(
                (".cdx", ".cdxj", ".cdx.gz", ".cdxj.gz")
            ):
                continue
            with archive.open(name) as raw:
                stream: Any = (
                    gzip.GzipFile(fileobj=raw, mode="rb")
                    if name.endswith(".gz")
                    else raw
                )
                while line := stream.readline(MAX_LINE):
                    if row := parse_row(line):
                        yield row


def parse_row(line: bytes) -> Row | None:
    """The fields of one CDXJ line, or None if it cannot be an original or a copy."""
    try:
        _, ts, data = line.split(b" ", 2)
        entry = json.loads(data)
        url = entry["url"]
        hash_ = str(entry["digest"]).rsplit(":", 1)[-1]
        size = int(entry["length"])
        stamp = ts.decode("ascii")
    except (ValueError, KeyError, TypeError):
        return None
    if (
        not isinstance(url, str)
        or not url.startswith(("http://", "https://"))
        # The crawler splits the stored value at spaces.
        or any(char.isspace() for char in url)
        or not re.fullmatch(r"[0-9]{14}", stamp)
        or not _HASH.match(hash_)
        or size <= 0
    ):
        return None
    return Row(hash_, url, stamp, size, entry.get("mime") == "warc/revisit")


# ----------------------------------------------------------------------------
# Lookup for running crawls


def _add_to(field: str, values: list[str]) -> list[dict[str, Any]]:
    # Older documents have null here, which $addToSet refuses.
    return [{"$set": {field: {"$setUnion": [{"$ifNull": [f"${field}", []]}, values]}}}]


async def lookup(
    mdb: AsyncIOMotorDatabase, crawl: dict[str, Any], hashes: Ids[str]
) -> dict[str, dict[str, Any]]:
    """Find stored copies for a running crawl and protect them from deletion.

    A copy is returned only after its archive has recorded the dependency. That
    write and the start of a deletion are conditional updates of the same
    document, so an archive cannot disappear between the two.
    """
    coll_id, oid, crawl_id = crawl.get("dedupeCollId"), crawl["oid"], crawl["_id"]
    if not coll_id or not await mdb["collections"].find_one(
        {"_id": coll_id, "oid": oid, "indexState": {"$ne": None}}, {"_id": 1}
    ):
        return {}

    linked: dict[str, list[dict[str, Any]] | None] = {}

    async def files_of(source: str) -> list[dict[str, Any]] | None:
        if source not in linked:
            indexed = await mdb[CRAWLS].find_one({"_id": f"{coll_id}:{source}"})
            names = indexed and indexed["files"]
            # The rows are only valid for the files they were read from.
            doc = names and await mdb["crawls"].find_one_and_update(
                {
                    "_id": source,
                    "oid": oid,
                    "collectionIds": coll_id,
                    "deleting": None,
                    "deleted": {"$ne": True},
                    "state": {"$in": list(SUCCESSFUL_STATES)},
                    "$expr": {"$eq": ["$files.filename", names]},
                },
                _add_to("requiredByCrawls", [crawl_id]),
                projection={"files": 1},
                return_document=ReturnDocument.AFTER,
            )
            linked[source] = doc["files"] if doc else None
        return linked[source]

    found: dict[str, dict[str, Any]] = {}
    async for group in mdb[ENTRIES].aggregate(
        [
            {
                "$match": {
                    "c": coll_id,
                    "h": {"$in": list(hashes)},
                    "k": {"$ne": crawl_id},
                }
            },
            # The same archive wins every time, which keeps dependencies few.
            {"$sort": {"h": 1, "k": 1}},
            {
                "$group": {
                    "_id": "$h",
                    "rows": {"$firstN": {"n": CANDIDATES, "input": "$$ROOT"}},
                }
            },
        ]
    ):
        for row in group["rows"]:
            files = await files_of(row["k"])
            if not files:
                continue
            file = files[row["f"]]
            found[group["_id"]] = {
                "crawlId": row["k"],
                "index": row["f"],
                "url": row["u"],
                "ts": row["t"],
                "size": row["s"],
                "filename": os.path.basename(file["filename"]),
                "fileSize": file["size"],
                "fileHash": file["hash"],
            }
            break

    if sources := sorted({item["crawlId"] for item in found.values()}):
        await mdb["crawls"].update_one(
            {"_id": crawl_id, "oid": oid}, _add_to("requiresCrawls", sources)
        )
    return found


async def finish_crawl(
    mdb: AsyncIOMotorDatabase, crawl: dict[str, Any], *, success: bool
) -> None:
    """Commit a finished crawl, or give up its claims. Safe to repeat."""
    if not crawl.get("dedupeCollId"):
        return
    if success:
        await enqueue(mdb, crawl["dedupeCollId"])
    else:
        await abandon(mdb, crawl["_id"])


async def abandon(mdb: AsyncIOMotorDatabase, crawl_id: str) -> None:
    """Give up the claims of a crawl that ends without a result."""
    doc = await mdb["crawls"].find_one({"_id": crawl_id}, {"requiresCrawls": 1})
    if sources := (doc or {}).get("requiresCrawls"):
        await release(mdb, sources, [crawl_id])
        await mdb["crawls"].update_one(
            {"_id": crawl_id}, {"$set": {"requiresCrawls": []}}
        )


# ----------------------------------------------------------------------------
# Deletion


async def release(
    mdb: AsyncIOMotorDatabase, sources: Ids[str], dependents: Ids[str]
) -> None:
    """Archives in ``dependents`` no longer need ``sources``."""
    gone = {"$in": list(dependents)}
    if sources and dependents:
        await mdb["crawls"].update_many(
            {"_id": {"$in": list(sources)}, "requiredByCrawls": gone},
            {"$pull": {"requiredByCrawls": gone}},
        )


async def blockers(
    mdb: AsyncIOMotorDatabase, crawl_ids: Ids[str]
) -> dict[str, set[str]]:
    """Archives that still need each of ``crawl_ids``.

    Ids left behind by deleted or failed crawls do not count, nor those of
    finished crawls that do not list the archive themselves.
    """
    needed: dict[str, set[str]] = {}
    async for doc in mdb["crawls"].find(
        {"_id": {"$in": list(crawl_ids)}, "requiredByCrawls.0": {"$exists": True}},
        {"requiredByCrawls": 1},
    ):
        needed[doc["_id"]] = set(doc["requiredByCrawls"])
    if not needed:
        return {}
    # None for a running crawl: it is linked here first, so its own list may lag.
    alive: dict[str, list[str] | None] = {
        doc["_id"]: None
        if doc["state"] in RUNNING_AND_WAITING_STATES
        else doc.get("requiresCrawls") or []
        async for doc in mdb["crawls"].find(
            {
                "_id": {"$in": list(set().union(*needed.values()))},
                "state": {"$in": [*RUNNING_AND_WAITING_STATES, *SUCCESSFUL_STATES]},
                "deleted": {"$ne": True},
            },
            {"state": 1, "requiresCrawls": 1},
        )
    }
    result = {}
    for key, ids in needed.items():
        using = set()
        for dependent in ids & alive.keys():
            sources = alive[dependent]
            if sources is None or key in sources:
                using.add(dependent)
        if using:
            result[key] = using
    return result


async def deletion_order(mdb: AsyncIOMotorDatabase, crawl_ids: list[str]) -> list[str]:
    """Refuse to delete what others need. Otherwise put dependents first."""
    needed = await blockers(mdb, crawl_ids)
    wanted = set(crawl_ids)
    if any(ids - wanted for ids in needed.values()):
        raise HTTPException(status_code=400, detail=BLOCKED)
    order: list[str] = []
    while wanted:
        ready = [
            i for i in crawl_ids if i in wanted and not needed.get(i, set()) & wanted
        ]
        # A cycle cannot arise. If it did, the check per item would refuse it.
        ready = ready or [i for i in crawl_ids if i in wanted]
        order += dict.fromkeys(ready)
        wanted -= set(ready)
    return order


async def not_needed(
    mdb: AsyncIOMotorDatabase, crawl_id: str, deleted: Ids[str] = ()
) -> dict[str, Any] | None:
    """Filter for the write that starts a deletion, None if it must not start.

    ``deleted`` lost their files in this request, but are still in the database.

    The list is read before the check. A crawl that claims the archive later is
    either seen by the check, or not in the list and makes the write fail.
    """
    doc = await mdb["crawls"].find_one({"_id": crawl_id}, {"requiredByCrawls": 1})
    stale = (doc or {}).get("requiredByCrawls") or []
    if (await blockers(mdb, [crawl_id])).get(crawl_id, set()) - set(deleted):
        return None
    return {"requiredByCrawls": {"$not": {"$elemMatch": {"$nin": stale}}}}
