"""Page metadata for search engines and link previews.

The frontend is one HTML file that draws every page with JavaScript. Some
crawlers and all link previews don't run it, so the backend writes the title,
description, canonical address and a short plain version into that file.
Only content that anonymous visitors can already open is used here.
"""

import html
import json
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote
from uuid import UUID

from motor.motor_asyncio import AsyncIOMotorDatabase

from ..utils import default_origin
from .branding import (
    DEFAULT_PORTAL_INTRO,
    BrandingSettings,
    BrandingStore,
    inject_into_head,
    set_page_text,
)
from .portal_api import MEDIA_FORMATS, PAGE_SIZE, catalog_pipeline

Lang = Literal["en", "zh"]
Doc = dict[str, Any]

SITEMAP_LIMIT = 49_000  # The protocol allows 50,000 addresses in one file.
CACHE_SECONDS = 10.0
CACHE_PAGES = 512
MAX_LIST_PAGE = 1000

# Languages the frontend is translated into. It shows English for the others.
_ENGLISH_TEXT = ("en", "de", "es", "fr", "pt", "sv")
_PRIVATE = re.compile(
    r"/(?:orgs|admin|account|log-in|sign-up|join|invite|verify|reset-password|explore)"
    r"(?:/|$)"
)
_PUBLIC_ORG = re.compile(r"/explore/([^/]+)")
_PUBLIC_COLLECTION = re.compile(r"/explore/([^/]+)/collections/([^/]+)(?:/[^/]+)?")
_READER = re.compile(r"/library/read/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
_BODY_RE = re.compile(r"<body\b[^>]*>", re.IGNORECASE)
_HTML_RE = re.compile(r"<html\b(?![^>]*\slang=)", re.IGNORECASE)
_TWITTER_CARD_RE = re.compile(r"<meta\b[^>]*twitter:card[^>]*>\s*", re.IGNORECASE)

_TEXT: dict[Lang, dict[str, str]] = {
    "en": {
        "tagline": "Web archive, e-books and audiobooks",
        "home": "Search and replay saved web pages, browse public collections, "
        "read e-books and listen to audiobooks.",
        "collections": "Public collections",
        "collections_about": "Browse groups of saved web pages by subject. "
        "Open one to replay its pages or search inside it.",
        "ebook": "E-books",
        "ebook_about": "Search e-books by title or author, "
        "and read PDF books in your browser.",
        "audiobook": "Audiobooks",
        "audiobook_about": "Search audiobooks by title or author, "
        "and listen in your browser.",
        "search": "Search archives",
        "search_about": "Enter a web address or words from a page title "
        "to find saved copies.",
        "guide": "Guide",
        "guide_about": "How to find old web pages, open saved copies, read e-books, "
        "download archives and request a new one.",
        "missing": "Page not found",
        "page": " (page {n})",
        "collection_about": "Saved web pages in “{name}”, archived by {org}.",
        "org_about": "Public web archive collections by {org}.",
        "next": "Next page",
    },
    "zh": {
        "tagline": "网页存档、电子书与有声书",
        "home": "搜索和回放已保存的网页，浏览公开集合，阅读电子书，收听有声书。",
        "collections": "公开集合",
        "collections_about": "按主题浏览已保存的网页，打开集合即可回放或在其中搜索。",
        "ebook": "电子书",
        "ebook_about": "按书名或作者查找电子书，PDF 可以直接在浏览器中阅读。",
        "audiobook": "有声书",
        "audiobook_about": "按书名或作者查找有声书，直接在浏览器中收听。",
        "search": "搜索网页存档",
        "search_about": "输入网址或网页标题中的词，查找已保存的副本。",
        "guide": "使用指南",
        "guide_about": "了解如何查找旧网页、打开存档、阅读电子书、下载存档和申请存档。",
        "missing": "找不到页面",
        "page": "（第 {n} 页）",
        "collection_about": "“{name}”中已保存的网页，由 {org} 存档。",
        "org_about": "{org} 的公开网页存档集合。",
        "next": "下一页",
    },
}


@dataclass(frozen=True)
class Page:
    """What a crawler should know about one address."""

    title: str = ""
    description: str = ""
    path: str | None = None  # Preferred address. None if there isn't one.
    status: int = 200
    index: bool = True
    image: str = ""
    modified: str = ""
    parents: tuple[tuple[str, str], ...] = ()
    items: tuple[tuple[str, str, str], ...] = ()


def pick_text_language(accept_language: str) -> Lang:
    """Choose as the frontend does: the visitor's first supported language."""
    wanted = []
    for part in accept_language.split(","):
        tag, _, params = part.strip().partition(";")
        try:
            quality = float(params.strip().removeprefix("q=")) if params else 1.0
        except ValueError:
            quality = 0.0
        if tag and quality > 0:
            wanted.append((-quality, tag.split("-")[0].lower()))
    for _, tag in sorted(wanted, key=lambda item: item[0]):
        if tag == "zh":
            return "zh"
        if tag in _ENGLISH_TEXT:
            return "en"
    return "en"


def plain_text(markdown: str | None, limit: int = 160) -> str:
    """Turn a Markdown description into one short line."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", markdown or "")
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]*>|[*_`]{1,3}|^\s*(?:#+|>|[-+])\s", " ", text, flags=re.M)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _collection_path(org_slug: str, slug: str) -> str:
    return f"/explore/{quote(org_slug, safe='')}/collections/{quote(slug, safe='')}"


def _with_site(page_title: str, branding: BrandingSettings) -> str:
    values = {"page": page_title, "siteName": branding.siteName}
    return re.sub(
        r"\{(page|siteName)\}", lambda m: values[m.group(1)], branding.titleTemplate
    ).strip()


class SeoPages:
    """Look up page metadata, build the sitemap and rewrite the HTML."""

    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        branding: BrandingStore,
        *,
        origin: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.mdb = mdb
        self.branding = branding
        self.origin = (default_origin if origin is None else origin).rstrip("/")
        self.clock = clock
        self._pages: OrderedDict[tuple[str, Lang], tuple[float, Page]] = OrderedDict()
        self._sitemap: tuple[float, str] | None = None
        branding.register_invalidator(self._pages.clear)

    # Finding the page

    async def find(self, uri: str, lang: Lang) -> Page:
        """Describe the page at a request address, such as ``/collections?page=2``."""
        raw_path, _, raw_query = uri.partition("?")
        path = "/" + unquote(raw_path).strip("/")
        query = {
            key: values[0].strip()
            for key, values in parse_qs(raw_query[:4096], max_num_fields=20).items()
        }
        text = _TEXT[lang]

        if path in ("/", "/index.html"):
            return await self._home(text)
        if path == "/guide":
            return Page(text["guide"], text["guide_about"], "/guide")
        if path == "/search":
            # Every search has its own address. Only the empty form is a page.
            return Page(
                text["search"], text["search_about"], "/search", index=not query
            )

        number = query.get("page", "")
        page = int(number) if re.fullmatch(r"[1-9]\d{0,5}", number) else 1
        if path == "/collections":
            filtered = any(query.get(key) for key in ("q", "org", "sort"))
            kind = "collections"
            address = "/collections"
        elif path == "/library":
            filtered = bool(query.get("q"))
            kind = "audiobook" if query.get("kind") == "audiobook" else "ebook"
            address = f"/library?kind={kind}"
        elif match := _READER.fullmatch(path):
            return await self._book(UUID(match[1]), text)
        elif match := _PUBLIC_COLLECTION.fullmatch(path):
            owner, slug = match.groups()
            return await self._cached(
                path, lang, lambda: self._collection(owner, slug, lang)
            )
        elif match := _PUBLIC_ORG.fullmatch(path):
            owner = match[1]
            return await self._cached(path, lang, lambda: self._org(owner, lang))
        elif _PRIVATE.match(path):
            return Page(index=False)
        else:
            return self._missing(lang)

        if filtered or page > MAX_LIST_PAGE:
            return Page(text[kind], text[kind + "_about"], address, index=False)
        return await self._cached(
            f"{address}#{page}", lang, lambda: self._listing(kind, address, page, lang)
        )

    async def _cached(self, key: str, lang: Lang, load: Callable[[], Any]) -> Page:
        now = self.clock()
        hit = self._pages.get((key, lang))
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
        page = await load()
        self._pages[key, lang] = now, page
        self._pages.move_to_end((key, lang))
        while len(self._pages) > CACHE_PAGES:
            self._pages.popitem(last=False)
        return page

    @staticmethod
    def _missing(lang: Lang) -> Page:
        return Page(_TEXT[lang]["missing"], status=404, index=False)

    async def _home(self, text: dict[str, str]) -> Page:
        branding = await self.branding.get_branding()
        if branding.homepage != "portal":
            return Page(index=False)
        about = branding.description
        # The default intro sets a mood; it does not tell searchers what this is
        if not about and branding.portalIntro != DEFAULT_PORTAL_INTRO:
            about = plain_text(branding.portalIntro)
        return Page("", about or text["home"], "/")

    async def _listing(self, kind: str, address: str, page: int, lang: Lang) -> Page:
        text = _TEXT[lang]
        skip = (page - 1) * PAGE_SIZE
        window: list[Doc] = [{"$skip": skip}, {"$limit": PAGE_SIZE + 1}]
        if kind == "collections":
            rows = await self.mdb.collections.aggregate(
                [
                    {"$match": {"access": "public"}},
                    {"$sort": {"modified": -1, "_id": 1}},
                    *window,
                    *catalog_pipeline({}),
                ],
                maxTimeMS=5000,
            ).to_list(length=None)
            items = [
                (
                    _collection_path(row["orgSlug"], row["slug"]),
                    row["name"],
                    plain_text(row.get("caption") or row.get("description")),
                )
                for row in rows
            ]
        else:
            rows = (
                await self.mdb["sd_media_files"]
                .aggregate(
                    [
                        {"$match": _visible_media(kind)},
                        {"$sort": {"publication.title": 1, "_id": 1}},
                        *window,
                    ],
                    maxTimeMS=5000,
                )
                .to_list(length=None)
            )
            items = [
                (
                    "",
                    row["publication"]["title"],
                    " · ".join(
                        part
                        for part in (
                            ", ".join(row["publication"].get("authors") or []),
                            plain_text(row["publication"].get("description")),
                        )
                        if part
                    ),
                )
                for row in rows
            ]
        separator = "&" if "?" in address else "?"
        shown = tuple(items[:PAGE_SIZE])
        if len(items) > PAGE_SIZE:
            shown += ((f"{address}{separator}page={page + 1}", text["next"], ""),)
        suffix = text["page"].format(n=page) if page > 1 else ""
        return Page(
            text[kind] + suffix,
            text[kind + "_about"],
            f"{address}{separator}page={page}" if page > 1 else address,
            index=page == 1 or bool(shown),
            items=shown,
        )

    async def _book(self, file_id: UUID, text: dict[str, str]) -> Page:
        row = await self.mdb["sd_media_files"].find_one(
            {**_visible_media("ebook"), "_id": file_id, "format": "epub"}
        )
        if not row:
            return Page(text["missing"], status=404, index=False)
        # The text is only in the file, which crawlers are asked not to fetch
        about = plain_text(row["publication"].get("description"))
        return Page(row["publication"]["title"], about, f"/library/read/{file_id}")

    async def _find_org(self, slug: str) -> Doc | None:
        return await self.mdb.organizations.find_one(
            {"slug": slug},
            {"name": 1, "slug": 1, "enablePublicProfile": 1, "publicDescription": 1},
        )

    async def _org(self, slug: str, lang: Lang) -> Page:
        org = await self._find_org(slug)
        if not org or not org.get("enablePublicProfile"):
            return self._missing(lang)
        rows = (
            await self.mdb.collections.find(
                {"oid": org["_id"], "access": "public"},
                {"name": 1, "slug": 1, "caption": 1},
            )
            .sort([("modified", -1), ("_id", 1)])
            .to_list(length=100)
        )
        return Page(
            org["name"],
            plain_text(org.get("publicDescription"))
            or _TEXT[lang]["org_about"].format(org=org["name"]),
            f"/explore/{quote(org['slug'], safe='')}",
            items=tuple(
                (
                    _collection_path(org["slug"], row["slug"]),
                    row["name"],
                    plain_text(row.get("caption")),
                )
                for row in rows
            ),
        )

    async def _collection(self, org_slug: str, slug: str, lang: Lang) -> Page:
        org = await self._find_org(org_slug)
        if not org:
            return self._missing(lang)
        coll = None
        for key in ("slug", "previousSlugs"):
            coll = await self.mdb.collections.find_one({"oid": org["_id"], key: slug})
            if coll:
                break
        if not coll or coll.get("access") not in ("public", "unlisted"):
            return self._missing(lang)
        text = _TEXT[lang]
        path = _collection_path(org["slug"], coll["slug"])
        parents = [("/collections", text["collections"])]
        if org.get("enablePublicProfile"):
            parents = [(f"/explore/{quote(org['slug'], safe='')}", org["name"])]
        modified = coll.get("modified")
        return Page(
            coll["name"],
            plain_text(coll.get("caption") or coll.get("description"))
            or text["collection_about"].format(name=coll["name"], org=org["name"]),
            path,
            # An unlisted collection is for people who were given its link.
            index=coll["access"] == "public",
            image=f"/api/public/orgs/{path.removeprefix('/explore/')}/thumbnail"
            if coll.get("thumbnail")
            else "",
            modified=modified.strftime("%Y-%m-%d") if modified else "",
            parents=tuple(parents),
        )

    # Writing the page

    def _url(self, path: str) -> str:
        return self.origin + path

    def _schema(self, page: Page, title: str, branding: BrandingSettings) -> list[Doc]:
        if not self.origin or not page.index or page.path is None:
            return []
        site = {
            "@type": "WebSite",
            "name": branding.siteName,
            "url": self._url("/"),
        }
        if page.path == "/":
            return [
                {
                    "@context": "https://schema.org",
                    **site,
                    "description": page.description,
                    "potentialAction": {
                        "@type": "SearchAction",
                        "target": {
                            "@type": "EntryPoint",
                            "urlTemplate": self._url("/search?q={search_term_string}"),
                        },
                        "query-input": "required name=search_term_string",
                    },
                }
            ]
        if not page.parents:
            return []
        collection: Doc = {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": page.title,
            "description": page.description,
            "url": self._url(page.path),
            "isPartOf": site,
        }
        if page.modified:
            collection["dateModified"] = page.modified
        if page.image:
            collection["image"] = self._url(page.image)
        steps = [("/", branding.siteName), *page.parents, (page.path, page.title)]
        return [
            collection,
            {
                "@context": "https://schema.org",
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": number,
                        "name": name,
                        "item": self._url(path),
                    }
                    for number, (path, name) in enumerate(steps, 1)
                ],
            },
        ]

    def _plain_version(self, page: Page, heading: str, text: dict[str, str]) -> str:
        """The page for crawlers and browsers without JavaScript."""

        def link(href: str, label: str) -> str:
            label = html.escape(label)
            return f'<a href="{html.escape(href)}">{label}</a>' if href else label

        rows = "".join(
            f"<li>{link(href, name)}{f' – {html.escape(note)}' if note else ''}</li>"
            for href, name, note in page.items
        )
        nav = " · ".join(
            link(href, text[key])
            for href, key in (
                ("/collections", "collections"),
                ("/library?kind=ebook", "ebook"),
                ("/library?kind=audiobook", "audiobook"),
                ("/search", "search"),
                ("/guide", "guide"),
            )
        )
        return (
            f"<noscript><h1>{html.escape(heading)}</h1>"
            f"<p>{html.escape(page.description)}</p>"
            f"{f'<ul>{rows}</ul>' if rows else ''}<nav>{nav}</nav></noscript>"
        )

    async def render(self, index_html: str, page: Page, lang: Lang) -> str:
        """Write the page's metadata into the branded index.html."""
        branding = await self.branding.get_branding()
        text = _TEXT[lang]
        if page.title:
            title = _with_site(page.title, branding)
        elif page.path == "/":
            title = f"{branding.siteName} - {text['tagline']}"
        else:
            title = branding.siteName
        out = set_page_text(
            index_html, title, page.description or branding.description or text["home"]
        )
        card = "summary_large_image" if page.image else "summary"
        out = _TWITTER_CARD_RE.sub("", out)
        head = [
            f'<meta name="twitter:card" content="{card}" />',
            '<meta property="og:type" content="website" />',
            f'<meta property="og:locale" content="{"zh_CN" if lang == "zh" else "en_US"}" />',
        ]
        if not page.index:
            head.append('<meta name="robots" content="noindex" />')
        if self.origin and page.path is not None:
            address = html.escape(self._url(page.path), quote=True)
            image = html.escape(self._url(page.image or "/icon-512.png"), quote=True)
            head += [
                f'<link rel="canonical" href="{address}" />',
                f'<meta property="og:url" content="{address}" />',
                f'<meta property="og:image" content="{image}" />',
                f'<meta name="twitter:image" content="{image}" />',
            ]
        for schema in self._schema(page, title, branding):
            # "<" could close the script element early.
            data = json.dumps(schema, ensure_ascii=False).replace("<", "\\u003c")
            head.append(f'<script type="application/ld+json">{data}</script>')
        out = inject_into_head(out, head)
        out = _HTML_RE.sub(
            f'<html lang="{"zh-Hans" if lang == "zh" else "en"}"', out, count=1
        )
        if page.path is not None:
            plain = self._plain_version(page, page.title or branding.siteName, text)
            out = _BODY_RE.sub(lambda m: m.group(0) + plain, out, count=1)
        return out

    # Sitemap

    async def sitemap(self) -> str | None:
        """All public pages. None if APP_ORIGIN isn't set."""
        if not self.origin:
            return None
        now = self.clock()
        if self._sitemap and now - self._sitemap[0] < 60:
            return self._sitemap[1]
        branding = await self.branding.get_branding()
        entries: list[tuple[str, str]] = []
        if branding.homepage == "portal":
            entries.append(("/", ""))
        entries += [("/collections", ""), ("/search", ""), ("/guide", "")]
        for kind in ("ebook", "audiobook"):
            if await self.mdb["sd_media_files"].find_one(
                _visible_media(kind), {"_id": 1}
            ):
                entries.append((f"/library?kind={kind}", ""))
        async for org in self.mdb.organizations.find(
            {"enablePublicProfile": True}, {"slug": 1}
        ).limit(1000):
            entries.append((f"/explore/{quote(org['slug'], safe='')}", ""))
        async for coll in self.mdb.collections.aggregate(
            [
                {"$match": {"access": "public", "crawlCount": {"$gt": 0}}},
                {"$sort": {"modified": -1, "_id": 1}},
                {"$limit": SITEMAP_LIMIT - len(entries)},
                *catalog_pipeline({}),
            ],
            allowDiskUse=True,
        ):
            modified = coll.get("modified")
            entries.append(
                (
                    _collection_path(coll["orgSlug"], coll["slug"]),
                    modified.strftime("%Y-%m-%d") if modified else "",
                )
            )
        rows = "".join(
            f"<url><loc>{html.escape(self._url(path))}</loc>"
            f"{f'<lastmod>{date}</lastmod>' if date else ''}</url>\n"
            for path, date in entries
        )
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{rows}</urlset>\n"
        )
        self._sitemap = now, body
        return body


def _visible_media(kind: str) -> Doc:
    return {
        "kind": kind,
        "format": {"$in": MEDIA_FORMATS[kind]},
        "publication.public": True,
        "retiring": {"$ne": True},
        "size": {"$gt": 0},
    }
