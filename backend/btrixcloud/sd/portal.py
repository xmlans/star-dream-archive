"""Materialize public page metadata only. Readers must recheck live access."""

from datetime import datetime
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReplaceOne, UpdateOne

from ..models import SUCCESSFUL_STATES
from ..utils import dt_now
from .indexes import CAPTURES, QUEUE
from .worker_jobs import WorkerContext, check_leadership, load_state, save_state

LIVE = {
    "state": {"$in": list(SUCCESSFUL_STATES)},
    "deleting": None,
    "deleted": {"$ne": True},
}
logger = structlog.get_logger(__name__)


def normalize_url(url: str) -> tuple[str, str]:
    """Fold HTTP(S) and www, but preserve path, escaping and query order."""
    if not url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("invalid_url")
    parts = urlsplit(url)
    host_part = parts.netloc.rsplit("]", 1)[-1] if "]" in parts.netloc else parts.netloc
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or "\\" in parts.netloc
        or (":" in host_part and host_part.rsplit(":", 1)[-1] == "")
    ):
        raise ValueError("invalid_url")
    host = parts.hostname.lower().removeprefix("www.")
    if not host:
        raise ValueError("invalid_url")
    authority = f"[{host}]" if ":" in host else host
    if parts.port is not None and parts.port != (
        443 if parts.scheme == "https" else 80
    ):
        authority += f":{parts.port}"
    return urlunsplit(("https", authority, parts.path or "/", parts.query, "")), host


async def mark_crawls(mdb: AsyncIOMotorDatabase, ids: list[str]) -> None:
    """A new revision keeps concurrent changes queued during a refresh."""
    for start in range(0, len(ids), 500):
        check_leadership()
        await mdb[QUEUE].bulk_write(
            [
                UpdateOne(
                    {"_id": "crawl:" + cid},
                    {"$set": {"crawlId": cid, "revision": uuid4(), "queued": dt_now()}},
                    upsert=True,
                )
                for cid in ids[start : start + 500]
            ]
        )


async def mark_collection(mdb: AsyncIOMotorDatabase, coll_id: UUID) -> None:
    await mdb[QUEUE].update_one(
        {"_id": f"coll:{coll_id}"},
        {"$set": {"collId": coll_id, "revision": uuid4(), "queued": dt_now()}},
        upsert=True,
    )


async def _discover(mdb: AsyncIOMotorDatabase, coll_id: UUID | None) -> None:
    # Include old members to remove snapshots after deletion or revocation.
    current = (
        {"collectionIds": coll_id}
        if coll_id
        else {"collectionIds.0": {"$exists": True}}
    )
    old = {"collIds": coll_id} if coll_id else {}
    for cursor in (
        mdb.crawls.find(current, {"_id": 1}),
        mdb[CAPTURES].aggregate(
            [{"$match": old}, {"$group": {"_id": "$crawlId"}}], allowDiskUse=True
        ),
    ):
        while batch := await cursor.to_list(length=500):
            await mark_crawls(mdb, [row["_id"] for row in batch])


async def rebuild_crawl(mdb: AsyncIOMotorDatabase, cid: str) -> None:
    """Upsert in bounded batches, then prune removed pages on a complete pass."""
    crawl = await mdb.crawls.find_one(
        {"_id": cid, **LIVE}, {"oid": 1, "collectionIds": 1}
    )
    public = []
    if crawl and crawl.get("collectionIds"):
        public = await mdb.collections.distinct(
            "_id",
            {
                "oid": crawl["oid"],
                "_id": {"$in": crawl["collectionIds"]},
                "access": "public",
            },
        )
    dest = mdb[CAPTURES]
    if not crawl or not public:
        check_leadership()
        await dest.delete_many({"crawlId": cid})
        return
    revision = uuid4()
    pages = mdb.pages.find(
        {"crawl_id": cid, "oid": crawl["oid"]},
        {"url": 1, "ts": 1, "title": 1, "status": 1, "mime": 1},
    )
    while batch := await pages.to_list(length=250):
        ops = []
        for page in batch:
            if not isinstance(page.get("ts"), datetime) or not isinstance(
                page.get("url"), str
            ):
                continue
            try:
                key, host = normalize_url(page["url"])
            except ValueError:
                continue
            pid = page.pop("_id")
            doc = dict(
                page,
                _id=f"{cid}:{pid}",
                pageId=pid,
                urlKey=key,
                host=host,
                crawlId=cid,
                oid=crawl["oid"],
                collIds=public,
                revision=revision,
            )
            ops.append(ReplaceOne({"_id": doc["_id"]}, doc, upsert=True))
        if ops:
            check_leadership()
            await dest.bulk_write(ops)
    check_leadership()
    await dest.delete_many({"crawlId": cid, "revision": {"$ne": revision}})


async def refresh_portal(ctx: WorkerContext) -> None:
    """Reconcile on first start and on the first tick each UTC day."""
    mdb = ctx.mdb
    day = dt_now().date().isoformat()
    if (await load_state(mdb, "portal-reconcile")).get("day") != day:
        await _discover(mdb, None)
        await save_state(mdb, "portal-reconcile", {"day": day})
    queue = mdb[QUEUE]
    async for job in queue.find().sort("queued", 1).limit(100):
        match = {"_id": job["_id"], "revision": job["revision"]}
        try:
            if "collId" in job:
                await _discover(mdb, job["collId"])
            else:
                await rebuild_crawl(mdb, job["crawlId"])
        except Exception:
            logger.exception("portal_refresh_failed", job=job["_id"])
            check_leadership()
            await queue.update_one(match, {"$set": {"queued": dt_now()}})
            continue
        check_leadership()
        await queue.delete_one(match)
