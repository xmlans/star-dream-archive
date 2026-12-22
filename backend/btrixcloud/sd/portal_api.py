"""Anonymous portal. The derived index is never an authorization boundary."""

import re
import time
from collections import OrderedDict
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import ExecutionTimeout

from .branding import BrandingStore
from .portal import CAPTURES, LIVE, normalize_url

PAGE_SIZE = 20
CAPTURE_SIZE = 100
Doc = dict[str, Any]
MEDIA_FORMATS: dict[str, list[str]] = {
    "ebook": ["pdf", "epub"],
    "audiobook": ["mp3", "m4b"],
}


class PortalLimit:
    """One shared token bucket per client IP per process. Trust ASGI peer only."""

    def __init__(self):
        self.buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    async def __call__(self, request: Request) -> None:
        ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        while self.buckets and next(iter(self.buckets.values()))[0] <= now - 60:
            self.buckets.popitem(last=False)
        if ip not in self.buckets and len(self.buckets) >= 50000:
            raise HTTPException(429, "portal_busy", headers={"Retry-After": "1"})
        last, tokens = self.buckets.pop(ip, (now, 60.0))
        tokens = min(60.0, tokens + now - last)
        self.buckets[ip] = now, tokens - 1 if tokens >= 1 else tokens
        if tokens < 1:
            raise HTTPException(429, "rate_limited", headers={"Retry-After": "1"})


def _join(
    source: str, key: str, name: str, fields: Doc, match: Doc | None = None
) -> Doc:
    return {
        "$lookup": {
            "from": source,
            "localField": key,
            "foreignField": "_id",
            "as": name,
            "let": {"owner": "$oid"},
            "pipeline": [{"$match": match or {}}, {"$project": fields}],
        }
    }


def _org() -> list[Doc]:
    return [
        _join("organizations", "oid", "org", {"slug": 1, "name": 1}),
        {"$unwind": "$org"},
        {"$set": {"orgSlug": "$org.slug", "orgName": "$org.name"}},
    ]


def _live_captures(match: Doc) -> list[Doc]:
    same_owner = {"$expr": {"$eq": ["$oid", "$$owner"]}}
    return [
        {"$match": match},
        _join(
            "crawls",
            "crawlId",
            "crawl",
            {"collectionIds": 1, "externalLinks": 1},
            {**LIVE, **same_owner},
        ),
        {"$unwind": "$crawl"},
        {
            "$set": {
                "members": {
                    "$setIntersection": [
                        "$collIds",
                        {"$ifNull": ["$crawl.collectionIds", []]},
                    ]
                }
            }
        },
        _join(
            "collections",
            "members",
            "collections",
            {"_id": 0, "id": "$_id", "name": 1, "slug": 1},
            {"access": "public", **same_owner},
        ),
        {"$match": {"collections.0": {"$exists": True}}},
        # A reimport can replace a page before the refresh queue runs.
        _join(
            "pages",
            "pageId",
            "page",
            {"crawl_id": 1, "url": 1, "ts": 1, "title": 1},
            same_owner,
        ),
        {"$unwind": "$page"},
        {
            "$match": {
                "$expr": {
                    "$and": [
                        {"$eq": [f"$page.{a}", f"${b}"]}
                        for a, b in (
                            ("crawl_id", "crawlId"),
                            ("url", "url"),
                            ("ts", "ts"),
                            ("title", "title"),
                        )
                    ]
                }
            }
        },
        *_org(),
        {
            "$project": {
                "_id": 0,
                "id": "$_id",
                "url": 1,
                "urlKey": 1,
                "host": 1,
                "ts": 1,
                "title": 1,
                "status": 1,
                "mime": 1,
                "oid": 1,
                "crawlId": 1,
                "orgSlug": 1,
                "orgName": 1,
                "collections": 1,
                "collIds": "$collections.id",
                "externalLinks": {"$ifNull": ["$crawl.externalLinks", []]},
            }
        },
    ]


def catalog_pipeline(match: Doc) -> list[Doc]:
    return [
        {"$match": {**match, "access": "public"}},
        *_org(),
        {
            "$project": {
                "_id": 0,
                "id": "$_id",
                "oid": 1,
                "slug": 1,
                "name": 1,
                "orgSlug": 1,
                "orgName": 1,
                "caption": 1,
                "description": 1,
                "modified": 1,
                "pageCount": {"$ifNull": ["$pageCount", 0]},
                "crawlCount": 1,
                "dateEarliest": 1,
                "dateLatest": 1,
                "defaultThumbnailName": 1,
                "hasThumbnail": {"$gt": ["$thumbnail", None]},
                "allowPublicDownload": {"$ifNull": ["$allowPublicDownload", True]},
            }
        },
    ]


async def _archive_totals(mdb: AsyncIOMotorDatabase) -> Doc | None:
    """Count each visible archived item once, even across multiple collections.

    Use Browsertrix's per-item counters (including repeat captures). Do not
    count storage replicas or enumerate all page records on every home visit.
    """
    pipeline: list[Doc] = [
        {"$match": {**LIVE, "collectionIds.0": {"$exists": True}}},
        _join(
            "collections",
            "collectionIds",
            "public",
            {"_id": 1},
            {"access": "public", "$expr": {"$eq": ["$oid", "$$owner"]}},
        ),
        {"$match": {"public.0": {"$exists": True}}},
        *_org(),
        {
            "$group": {
                "_id": {"$cond": [{"$eq": ["$type", "upload"]}, "upload", "crawl"]},
                "items": {"$sum": 1},
                "pages": {"$sum": "$pageCount"},
                "bytes": {"$sum": {"$ifNull": ["$fileSize", {"$sum": "$files.size"}]}},
            }
        },
    ]
    try:
        rows = await mdb.crawls.aggregate(pipeline, maxTimeMS=3000).to_list(length=2)
    except ExecutionTimeout:
        # Search and editorial selections must remain available on large sites.
        return None
    return {
        "crawl": {"items": 0, "pages": 0, "bytes": 0},
        "upload": {"items": 0, "pages": 0, "bytes": 0},
        **{row.pop("_id"): row for row in rows},
    }


async def _paged(
    source: Any,
    pipeline: list[Doc],
    page: int,
    sort: Doc,
    *,
    captures: bool = False,
    year: int | None = None,
    directory: bool = False,
) -> Doc:
    size = CAPTURE_SIZE if captures else PAGE_SIZE
    selected = (
        [{"$match": {"$expr": {"$eq": [{"$year": "$ts"}, year]}}}] if year else []
    )
    facets: Doc = {
        "items": [
            *selected,
            {"$sort": sort},
            {"$skip": (page - 1) * size},
            {"$limit": size},
        ],
        "counts": [*selected, {"$count": "n"}],
    }
    if captures:
        facets["years"] = [
            {"$group": {"_id": {"$year": "$ts"}, "count": {"$sum": 1}}},
            {"$project": {"_id": 0, "year": "$_id", "count": 1}},
            {"$sort": {"year": -1}},
        ]
    if directory:
        facets["orgs"] = [
            {
                "$group": {
                    "_id": "$oid",
                    "name": {"$first": "$orgName"},
                    "slug": {"$first": "$orgSlug"},
                }
            },
            {"$project": {"_id": 0, "oid": "$_id", "name": 1, "slug": 1}},
            {"$sort": {"name": 1}},
        ]
    result = (
        await source.aggregate(
            [*pipeline, {"$facet": facets}], maxTimeMS=15000
        ).to_list(length=1)
    )[0]
    counts = result.pop("counts")
    return dict(result, page=page, pageSize=size, total=counts[0]["n"] if counts else 0)


def init_portal_api(
    app: Any, mdb: AsyncIOMotorDatabase, branding: BrandingStore
) -> None:
    """Attach to the existing /api router."""
    router = APIRouter(
        prefix="/sd/public", dependencies=[Depends(PortalLimit())], tags=["stardream"]
    )
    newest = {"ts": -1, "id": 1}

    @router.get("/captures")
    async def captures(
        url: str = Query(min_length=1, max_length=8192),
        prefix: bool = False,
        year: int | None = Query(None, ge=1, le=9999),
        page: int = Query(1, ge=1, le=1000000),
    ):
        try:
            key, host = normalize_url(url)
        except ValueError as exc:
            raise HTTPException(400, "invalid_url") from exc
        match: Doc = {"urlKey": key}
        if prefix:
            match = {"host": host, "urlKey": {"$regex": "^" + re.escape(key)}}
        result = await _paged(
            mdb[CAPTURES], _live_captures(match), page, newest, captures=True, year=year
        )
        return dict(result, url=url, urlKey=key, prefix=prefix, year=year)

    @router.get("/search")
    async def search(
        q: str = Query(min_length=1, max_length=200),
        page: int = Query(1, ge=1, le=1000000),
    ):
        q = q.strip()
        if not q:
            raise HTTPException(400, "empty_search")
        # Mongo's tokenizer does not segment Chinese title substrings.
        match: Doc = (
            {"$text": {"$search": q}}
            if q.isascii()
            else {"title": {"$regex": re.escape(q), "$options": "i"}}
        )
        return dict(
            await _paged(mdb[CAPTURES], _live_captures(match), page, newest), q=q
        )

    @router.get("/library-search")
    async def library_search(
        q: str = Query(min_length=1, max_length=200),
        limit: int = Query(10, ge=1, le=50),
    ):
        q = q.strip()
        if not q:
            raise HTTPException(400, "empty_search")
        web_match: Doc = (
            {"$text": {"$search": q}}
            if q.isascii()
            else {"title": {"$regex": re.escape(q), "$options": "i"}}
        )
        web_facet = (
            await mdb[CAPTURES]
            .aggregate(
                [
                    *_live_captures(web_match),
                    {
                        "$facet": {
                            "items": [{"$sort": newest}, {"$limit": limit}],
                            "count": [{"$count": "n"}],
                        }
                    },
                ],
                maxTimeMS=15000,
            )
            .to_list(length=1)
        )[0]
        web = {
            "items": web_facet["items"],
            "total": web_facet["count"][0]["n"] if web_facet["count"] else 0,
        }

        term = {"$regex": re.escape(q), "$options": "i"}

        async def search_media(kind: Literal["ebook", "audiobook"]) -> Doc:
            media_match: Doc = {
                "kind": kind,
                "format": {"$in": MEDIA_FORMATS[kind]},
                "publication.public": True,
                "retiring": {"$ne": True},
                "size": {"$gt": 0},
                "$or": [{"publication.title": term}, {"publication.authors": term}],
            }
            facet = (
                await mdb["sd_media_files"]
                .aggregate(
                    [
                        {"$match": media_match},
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
                                    {"$limit": limit},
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
                )
                .to_list(length=1)
            )[0]
            return {
                "items": facet["items"],
                "total": facet["count"][0]["n"] if facet["count"] else 0,
            }

        ebook = await search_media("ebook")
        audiobook = await search_media("audiobook")
        return {
            "q": q,
            "limit": limit,
            "web": web,
            "ebook": ebook,
            "audiobook": audiobook,
            "total": web["total"] + ebook["total"] + audiobook["total"],
        }

    @router.get("/collections")
    async def collections(
        q: str = Query("", max_length=200),
        org: str = Query("", max_length=200),
        sort: Literal["modified", "name"] = "modified",
        page: int = Query(1, ge=1, le=1000000),
    ):
        match: Doc = {}
        if q.strip():
            match["name"] = {"$regex": re.escape(q.strip()), "$options": "i"}
        pipeline = catalog_pipeline(match)
        if org:
            try:
                pipeline.append({"$match": {"oid": UUID(org)}})
            except ValueError:
                pipeline.append({"$match": {"orgSlug": org}})
        return await _paged(
            mdb.collections,
            pipeline,
            page,
            {sort: 1 if sort == "name" else -1, "id": 1},
            directory=True,
        )

    @router.get("/portal")
    async def portal():
        settings = await branding.get_branding()
        ids = settings.portalFeaturedCollections
        featured = await mdb.collections.aggregate(
            catalog_pipeline({"_id": {"$in": ids}})
        ).to_list(length=None)
        by_id = {item["id"]: item for item in featured}
        catalog = (
            await mdb.collections.aggregate(
                [
                    *catalog_pipeline({}),
                    {
                        "$facet": {
                            "recent": [
                                {"$sort": {"modified": -1, "id": 1}},
                                {"$limit": 12},
                            ],
                            "count": [{"$count": "n"}],
                            "downloadable": [
                                {"$match": {"allowPublicDownload": True}},
                                {"$count": "n"},
                            ],
                        }
                    },
                ]
            ).to_list(length=1)
        )[0]
        totals = await _archive_totals(mdb)
        return {
            "siteName": settings.siteName,
            "portalIntro": settings.portalIntro,
            "featuredCollections": [by_id[i] for i in ids if i in by_id],
            "recentCollections": catalog["recent"],
            "stats": {
                "collections": catalog["count"][0]["n"] if catalog["count"] else 0,
                "downloadable": catalog["downloadable"][0]["n"]
                if catalog["downloadable"]
                else 0,
                "pages": sum(v["pages"] for v in totals.values()) if totals else None,
                "bytes": sum(v["bytes"] for v in totals.values()) if totals else None,
                "byType": totals,
            },
        }

    app.include_router(router)
