"""Runtime-editable site branding, static assets, and index.html rewriting (design 7.1, 7.3)."""

import hashlib
import html
import os
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit
from uuid import UUID

import aiohttp
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..utils import dt_now
from .audit import AuditLog
from .settings import SETTINGS_COLLECTION

BRANDING_ID = "branding"
SETTINGS_FILES_COLLECTION = "sd_settings_files"
DEFAULT_SOURCE_CODE_URL = "https://github.com/xmlans/star-dream-archive"
DEFAULT_PORTAL_INTRO = "那些属于我们的记忆，已经渐渐模糊了..."

BrandingAssetKind = Literal["favicon", "logo", "logoDark", "displayFont"]
BRANDING_ASSET_KINDS: tuple[BrandingAssetKind, ...] = (
    "favicon",
    "logo",
    "logoDark",
    "displayFont",
)
HomepageMode = Literal["portal", "login"]

_ASSET_MAX_BYTES: dict[BrandingAssetKind, int] = {
    "favicon": 256 * 1024,
    "logo": 512 * 1024,
    "logoDark": 512 * 1024,
    "displayFont": 1024 * 1024,
}

_GENERIC_BINARY_MIMES = frozenset(
    {"", "application/octet-stream", "binary/octet-stream"}
)
_ICO_MIMES = frozenset({"image/x-icon", "image/vnd.microsoft.icon"})
_PNG_MIMES = frozenset({"image/png"})
_SVG_MIMES = frozenset({"image/svg+xml"})
_WEBP_MIMES = frozenset({"image/webp"})
_WOFF2_MIMES = frozenset({"font/woff2", "application/font-woff2"})
_OTF_MIMES = frozenset(
    {"font/otf", "application/vnd.ms-opentype", "application/font-sfnt"}
)
_TTF_MIMES = frozenset({"font/ttf", "application/x-font-ttf", "application/font-sfnt"})

_TITLE_RE = re.compile(r"<title\b[^>]*>.*?</title>", re.IGNORECASE | re.DOTALL)
_HEAD_CLOSE_RE = re.compile(r"</head\s*>", re.IGNORECASE)
_META_NAME_DESCRIPTION_RE = re.compile(
    r"<meta\b(?=[^>]*\bname\s*=\s*(?:\"description\"|'description'|description\b))[^>]*>",
    re.IGNORECASE,
)
_META_OG_TITLE_RE = re.compile(
    r"<meta\b(?=[^>]*\bproperty\s*=\s*(?:\"og:title\"|'og:title'))[^>]*>",
    re.IGNORECASE,
)
_META_OG_SITE_NAME_RE = re.compile(
    r"<meta\b(?=[^>]*\bproperty\s*=\s*(?:\"og:site_name\"|'og:site_name'))[^>]*>",
    re.IGNORECASE,
)
_META_OG_DESC_RE = re.compile(
    r"<meta\b(?=[^>]*\bproperty\s*=\s*(?:\"og:description\"|'og:description'))[^>]*>",
    re.IGNORECASE,
)
_META_TWITTER_TITLE_RE = re.compile(
    r"<meta\b(?=[^>]*\b(?:property|name)\s*=\s*(?:\"twitter:title\"|'twitter:title'))[^>]*>",
    re.IGNORECASE,
)
_META_TWITTER_DESC_RE = re.compile(
    r"<meta\b(?=[^>]*\b(?:property|name)\s*=\s*"
    r"(?:\"twitter:description\"|'twitter:description'))[^>]*>",
    re.IGNORECASE,
)
_LINK_ICON_RE = re.compile(
    r"<link\b(?=[^>]*\brel\s*=\s*(?:\"[^\"]*\bicon\b[^\"]*\"|'[^']*\bicon\b[^']*'))[^>]*>\s*",
    re.IGNORECASE,
)
_STYLE_DISPLAY_FONT_RE = re.compile(
    r"<style\b[^>]*\bid\s*=\s*(?:\"sd-display-font\"|'sd-display-font')[^>]*>.*?</style>\s*",
    re.IGNORECASE | re.DOTALL,
)
_SVG_DOCTYPE_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _validate_http_url(value: object, *, field_name: str = "sourceCodeUrl") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    trimmed = value.strip()
    if not trimmed or len(trimmed) > 2048:
        raise ValueError(f"{field_name} must be a non-empty URL (<= 2048 chars)")
    if any(ch.isspace() or ord(ch) < 32 for ch in trimmed):
        raise ValueError(f"{field_name} must not contain whitespace or control chars")
    parts = urlsplit(trimmed)
    if (
        parts.scheme.lower() not in ("http", "https")
        or not parts.netloc
        or not parts.hostname
    ):
        raise ValueError(f"{field_name} must be an http:// or https:// URL")
    return trimmed


def _clean_required_text(value: object, *, field_name: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    trimmed = value.strip()
    if not trimmed or len(trimmed) > max_len:
        raise ValueError(f"{field_name} length must be between 1 and {max_len}")
    return trimmed


def _dedupe_uuids(values: list[UUID]) -> list[UUID]:
    return list(dict.fromkeys(values))


class BrandingSettings(BaseModel):
    """Stored ``branding`` document in ``sd_settings``."""

    siteName: str = Field(default="星梦档案馆", min_length=1, max_length=120)
    titleTemplate: str = Field(
        default="{page} - {siteName}", min_length=1, max_length=160
    )
    description: str = Field(default="", max_length=500)
    homepage: HomepageMode = "portal"
    portalFeaturedCollections: list[UUID] = Field(default_factory=list)
    portalIntro: str = Field(default=DEFAULT_PORTAL_INTRO, max_length=4000)
    footerText: str = Field(default="", max_length=500)
    sourceCodeUrl: str = Field(default=DEFAULT_SOURCE_CODE_URL)
    faviconHash: str | None = None
    logoHash: str | None = None
    logoDarkHash: str | None = None
    displayFontHash: str | None = None

    @field_validator("siteName", mode="before")
    @classmethod
    def _clean_site_name(cls, value: object) -> str:
        return _clean_required_text(value, field_name="siteName", max_len=120)

    @field_validator("titleTemplate", mode="before")
    @classmethod
    def _clean_title_template(cls, value: object) -> str:
        return _clean_required_text(value, field_name="titleTemplate", max_len=160)

    @field_validator("sourceCodeUrl", mode="before")
    @classmethod
    def _clean_source_url(cls, value: object) -> str:
        return _validate_http_url(value, field_name="sourceCodeUrl")

    @field_validator("portalFeaturedCollections")
    @classmethod
    def _unique_featured(cls, value: list[UUID]) -> list[UUID]:
        return _dedupe_uuids(value)


class BrandingUpdate(BaseModel):
    """Partial update for ``PUT /api/sd/branding``."""

    model_config = ConfigDict(extra="forbid")

    siteName: str | None = Field(default=None, min_length=1, max_length=120)
    titleTemplate: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=500)
    homepage: HomepageMode | None = None
    portalFeaturedCollections: list[UUID] | None = None
    portalIntro: str | None = Field(default=None, max_length=4000)
    footerText: str | None = Field(default=None, max_length=500)
    sourceCodeUrl: str | None = None

    @field_validator("siteName", mode="before")
    @classmethod
    def _clean_site_name(cls, value: object) -> str | None:
        if value is None:
            return None
        return _clean_required_text(value, field_name="siteName", max_len=120)

    @field_validator("titleTemplate", mode="before")
    @classmethod
    def _clean_title_template(cls, value: object) -> str | None:
        if value is None:
            return None
        return _clean_required_text(value, field_name="titleTemplate", max_len=160)

    @field_validator("sourceCodeUrl", mode="before")
    @classmethod
    def _clean_source_url(cls, value: object) -> str | None:
        if value is None:
            return None
        return _validate_http_url(value, field_name="sourceCodeUrl")

    @field_validator("portalFeaturedCollections")
    @classmethod
    def _unique_featured(cls, value: list[UUID] | None) -> list[UUID] | None:
        if value is None:
            return None
        return _dedupe_uuids(value)

    @model_validator(mode="after")
    def _reject_explicit_nulls(self) -> "BrandingUpdate":
        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


@dataclass(frozen=True)
class BrandingAsset:
    """Binary branding asset stored in ``sd_settings_files``."""

    kind: BrandingAssetKind
    content_type: str
    data: bytes
    sha256: str
    size: int
    modified: datetime | None = None


def _is_valid_svg(content: bytes) -> bool:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    stripped = text.lstrip()
    if not stripped or _SVG_DOCTYPE_RE.search(stripped):
        return False
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError:
        return False
    return root.tag in ("svg", "{http://www.w3.org/2000/svg}svg")


def _detect_favicon_mime(content: bytes) -> tuple[frozenset[str], str] | None:
    if content.startswith(b"\x00\x00\x01\x00"):
        return _ICO_MIMES, "image/x-icon"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return _PNG_MIMES, "image/png"
    if _is_valid_svg(content):
        return _SVG_MIMES, "image/svg+xml"
    return None


def _detect_logo_mime(content: bytes) -> tuple[frozenset[str], str] | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return _PNG_MIMES, "image/png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return _WEBP_MIMES, "image/webp"
    if _is_valid_svg(content):
        return _SVG_MIMES, "image/svg+xml"
    return None


def _detect_font_mime(content: bytes) -> tuple[frozenset[str], str] | None:
    if content.startswith(b"wOF2"):
        return _WOFF2_MIMES, "font/woff2"
    if content.startswith(b"OTTO"):
        return _OTF_MIMES, "font/otf"
    if content.startswith((b"\x00\x01\x00\x00", b"true")):
        return _TTF_MIMES, "font/ttf"
    return None


_ASSET_DETECTORS = {
    "favicon": _detect_favicon_mime,
    "logo": _detect_logo_mime,
    "logoDark": _detect_logo_mime,
    "displayFont": _detect_font_mime,
}


def _detect_asset_mime(
    kind: BrandingAssetKind, content: bytes, declared_mime: str
) -> str:
    detector = _ASSET_DETECTORS.get(kind)
    if detector is None:
        raise HTTPException(status_code=400, detail="invalid_asset_kind")
    detected = detector(content)
    if detected is None:
        raise HTTPException(status_code=400, detail="invalid_asset_format")
    allowed, canonical = detected
    if declared_mime in _GENERIC_BINARY_MIMES:
        return canonical
    if declared_mime not in allowed:
        raise HTTPException(status_code=400, detail="invalid_asset_mime")
    if kind == "favicon" and declared_mime in _ICO_MIMES:
        return declared_mime
    return canonical


def validate_branding_asset(
    kind: BrandingAssetKind, content: bytes, content_type: str | None = None
) -> tuple[str, str]:
    """Validate size, magic bytes, and MIME; return ``(content_type, sha256)``."""
    if kind not in _ASSET_MAX_BYTES:
        raise HTTPException(status_code=400, detail="invalid_asset_kind")
    if not content:
        raise HTTPException(status_code=400, detail="empty_asset")
    if len(content) > _ASSET_MAX_BYTES[kind]:
        raise HTTPException(status_code=400, detail="asset_too_large")

    declared = (content_type or "").split(";", 1)[0].strip().lower()
    canonical_mime = _detect_asset_mime(kind, content, declared)
    digest = hashlib.sha256(content).hexdigest()
    return canonical_mime, digest


def _replace_or_collect(
    pattern: re.Pattern[str],
    text: str,
    replacement: str,
    head_injections: list[str],
) -> str:
    if pattern.search(text):
        return pattern.sub(lambda _match: replacement, text)
    head_injections.append(replacement)
    return text


def inject_into_head(html_text: str, snippets: list[str]) -> str:
    if not snippets:
        return html_text
    block = "\n    ".join(snippets)
    if _HEAD_CLOSE_RE.search(html_text):
        return _HEAD_CLOSE_RE.sub(
            lambda match: f"\n    {block}\n{match.group(0)}", html_text, count=1
        )
    return f"{html_text}\n{block}"


def set_page_text(html_text: str, title: str, description: str) -> str:
    """Set the title and description in the head and in link previews."""
    title = html.escape(title, quote=True)
    description = html.escape(description, quote=True)
    head: list[str] = []
    out = html_text
    for pattern, tag in (
        (_TITLE_RE, f"<title>{title}</title>"),
        (
            _META_NAME_DESCRIPTION_RE,
            f'<meta name="description" content="{description}" />',
        ),
        (_META_OG_TITLE_RE, f'<meta property="og:title" content="{title}" />'),
        (
            _META_OG_DESC_RE,
            f'<meta property="og:description" content="{description}" />',
        ),
        (
            _META_TWITTER_TITLE_RE,
            f'<meta property="twitter:title" content="{title}" />',
        ),
        (
            _META_TWITTER_DESC_RE,
            f'<meta property="twitter:description" content="{description}" />',
        ),
    ):
        out = _replace_or_collect(pattern, out, tag, head)
    return inject_into_head(out, head)


def render_rewritten_index_html(raw_html: str, branding: BrandingSettings) -> str:
    """Rewrite index.html title, meta tags, favicon, and optional display font."""
    escaped_site = html.escape(branding.siteName, quote=True)
    out = _STYLE_DISPLAY_FONT_RE.sub("", raw_html)
    out = set_page_text(out, branding.siteName, branding.description)
    out = _META_OG_SITE_NAME_RE.sub(
        lambda _m: f'<meta property="og:site_name" content="{escaped_site}" />', out
    )
    head_injections: list[str] = []

    if branding.faviconHash:
        favicon_v = quote(branding.faviconHash, safe="")
        favicon_tag = (
            f'<link rel="icon" href="/api/sd/branding/favicon?v={favicon_v}" />'
        )
        if _LINK_ICON_RE.search(out):
            replaced = False

            def _replace_first_icon(_match: re.Match[str]) -> str:
                nonlocal replaced
                if not replaced:
                    replaced = True
                    return f"{favicon_tag}\n    "
                return ""

            out = _LINK_ICON_RE.sub(_replace_first_icon, out)
        else:
            head_injections.append(favicon_tag)

    if branding.displayFontHash:
        font_v = quote(branding.displayFontHash, safe="")
        head_injections.append(
            '<style id="sd-display-font">'
            '@font-face { font-family: "SD Display"; '
            f'src: url("/api/sd/branding/displayFont?v={font_v}"); '
            "font-display: swap; } "
            ':root { --sd-font-display: "SD Display"; }'
            "</style>"
        )

    return inject_into_head(out, head_injections)


def default_frontend_index_url() -> str:
    """Resolve the upstream raw index.html URL from environment variables."""
    explicit = os.environ.get("SD_FRONTEND_INDEX_URL", "").strip()
    if explicit:
        return explicit
    origin = os.environ.get("FRONTEND_ORIGIN", "").strip().rstrip("/")
    if not origin:
        deploy_mode = os.environ.get("DEPLOY_MODE", "k8s").strip().lower()
        if deploy_mode == "docker":
            origin = "http://frontend"
        else:
            ns = os.environ.get("DEFAULT_NAMESPACE", "default").strip() or "default"
            origin = f"http://browsertrix-cloud-frontend.{ns}"
    return f"{origin}/_sd_raw_index.html"


class BrandingStore:
    """Cached access to ``sd_settings[_id='branding']`` and ``sd_settings_files``."""

    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        ttl: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
        *,
        audit: AuditLog | None = None,
    ):
        self.mdb = mdb
        self.coll = mdb[SETTINGS_COLLECTION]
        self.files_coll = mdb[SETTINGS_FILES_COLLECTION]
        self.ttl = ttl
        self.clock = clock
        self.audit = audit
        self._branding: BrandingSettings | None = None
        self._loaded_at = 0.0
        self._invalidators: list[Callable[[], None]] = []

    def register_invalidator(self, callback: Callable[[], None]) -> None:
        """Register a dependent cache invalidation callback (e.g. IndexHtmlCache)."""
        if callback not in self._invalidators:
            self._invalidators.append(callback)

    def invalidate(self) -> None:
        """Drop cached branding and notify dependent caches."""
        self._branding = None
        for callback in self._invalidators:
            callback()

    async def _read_branding_doc(self) -> dict[str, Any]:
        doc = await self.coll.find_one({"_id": BRANDING_ID}) or {}
        doc.pop("_id", None)
        return doc

    async def get_branding(self) -> BrandingSettings:
        """Branding settings, at most ``ttl`` seconds old."""
        now = self.clock()
        if self._branding is None or now - self._loaded_at >= self.ttl:
            self._branding = BrandingSettings.model_validate(
                await self._read_branding_doc()
            )
            self._loaded_at = now
        return self._branding

    async def update_branding(
        self,
        update: BrandingUpdate,
        mdb: AsyncIOMotorDatabase | None = None,
        *,
        audit: AuditLog | None = None,
        actor: Any = None,
    ) -> BrandingSettings:
        """Validate and persist partial branding updates."""
        target_mdb = self.mdb if mdb is None else mdb
        effective_audit = audit or self.audit

        changes = update.model_dump(exclude_unset=True)
        if not changes:
            return await self.get_branding()

        if "portalFeaturedCollections" in changes:
            coll_ids = list(dict.fromkeys(changes["portalFeaturedCollections"]))
            if coll_ids:
                docs = (
                    await target_mdb["collections"]
                    .find({"_id": {"$in": coll_ids}})
                    .to_list(None)
                )
                if len(docs) != len(coll_ids) or any(
                    doc.get("access") != "public" for doc in docs
                ):
                    raise HTTPException(
                        status_code=400, detail="featured_collection_not_public"
                    )
            changes["portalFeaturedCollections"] = coll_ids

        # Keep concurrent asset hashes and other administrators' edits intact.
        await self.coll.update_one({"_id": BRANDING_ID}, {"$set": changes}, upsert=True)
        self.invalidate()

        if effective_audit is not None:
            await effective_audit.record(
                "branding.update",
                BRANDING_ID,
                actor=actor,
                details={
                    k: ([str(item) for item in v] if isinstance(v, list) else v)
                    for k, v in changes.items()
                },
            )
        return await self.get_branding()

    async def upload_asset(
        self,
        kind: BrandingAssetKind,
        content: bytes,
        content_type: str | None = None,
        *,
        audit: AuditLog | None = None,
        actor: Any = None,
    ) -> BrandingSettings:
        """Validate, store, and hash-reference a branding binary asset."""
        effective_audit = audit or self.audit
        canonical_mime, sha256 = validate_branding_asset(kind, content, content_type)
        now = dt_now()
        await self.files_coll.update_one(
            {"_id": kind},
            {
                "$set": {
                    "contentType": canonical_mime,
                    "data": content,
                    "sha256": sha256,
                    "size": len(content),
                    "modified": now,
                }
            },
            upsert=True,
        )
        hash_field = f"{kind}Hash"
        await self.coll.update_one(
            {"_id": BRANDING_ID}, {"$set": {hash_field: sha256}}, upsert=True
        )
        self.invalidate()

        if effective_audit is not None:
            await effective_audit.record(
                "branding.asset_upload",
                kind,
                actor=actor,
                details={
                    "kind": kind,
                    "contentType": canonical_mime,
                    "size": len(content),
                    "sha256": sha256,
                },
            )
        return await self.get_branding()

    async def delete_asset(
        self,
        kind: BrandingAssetKind,
        *,
        audit: AuditLog | None = None,
        actor: Any = None,
    ) -> BrandingSettings:
        """Delete a branding asset and clear its hash reference."""
        if kind not in _ASSET_MAX_BYTES:
            raise HTTPException(status_code=400, detail="invalid_asset_kind")
        effective_audit = audit or self.audit

        if hasattr(self.files_coll, "delete_one"):
            await self.files_coll.delete_one({"_id": kind})
        else:  # pragma: no cover - defensive fallback for minimal fake collections
            await self.files_coll.update_one(
                {"_id": kind}, {"$set": {"data": None, "sha256": None}}
            )

        hash_field = f"{kind}Hash"
        await self.coll.update_one(
            {"_id": BRANDING_ID}, {"$set": {hash_field: None}}, upsert=True
        )
        self.invalidate()

        if effective_audit is not None:
            await effective_audit.record(
                "branding.asset_delete",
                kind,
                actor=actor,
                details={"kind": kind},
            )
        return await self.get_branding()

    async def get_asset(self, kind: BrandingAssetKind) -> BrandingAsset | None:
        """Load one branding asset from ``sd_settings_files``, or None."""
        if kind not in _ASSET_MAX_BYTES:
            return None
        doc = await self.files_coll.find_one({"_id": kind})
        if not doc or not doc.get("data"):
            return None
        raw = bytes(doc["data"])
        return BrandingAsset(
            kind=kind,
            content_type=str(doc.get("contentType") or "application/octet-stream"),
            data=raw,
            sha256=str(doc.get("sha256") or hashlib.sha256(raw).hexdigest()),
            size=int(doc.get("size") or len(raw)),
            modified=doc.get("modified"),
        )


class IndexHtmlCache:
    """10s-cached raw index.html loader + branding rewriter."""

    def __init__(
        self,
        branding_store: BrandingStore,
        *,
        ttl: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
        index_path: str | None = None,
        index_url: str | None = None,
        fetcher: Callable[[], Awaitable[str]] | None = None,
    ):
        self.branding_store = branding_store
        self.ttl = ttl
        self.clock = clock
        self.index_path = index_path
        self.index_url = index_url
        self.fetcher = fetcher
        self._raw_html: str | None = None
        self._raw_loaded_at = 0.0
        self._rendered_html: str | None = None
        self._rendered_at = 0.0
        branding_store.register_invalidator(self.invalidate)

    def invalidate(self) -> None:
        """Clear cached raw and rewritten HTML."""
        self._raw_html = None
        self._rendered_html = None

    async def _load_raw_html(self) -> str:
        if self.fetcher is not None:
            return await self.fetcher()

        configured_path = (
            self.index_path
            if self.index_path is not None
            else os.environ.get("SD_FRONTEND_INDEX_PATH", "").strip()
        )
        if configured_path:
            path = Path(configured_path)
            if path.is_file():
                return path.read_text(encoding="utf-8")

        url = self.index_url or default_frontend_index_url()
        timeout = aiohttp.ClientTimeout(total=5)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    url,
                    allow_redirects=False,
                    headers={"User-Agent": "Star Dream AI support@xmyun.org"},
                ) as resp:
                    status = resp.status
                    body = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise HTTPException(
                status_code=503, detail="frontend_index_unavailable"
            ) from exc
        if status != 200:
            raise HTTPException(status_code=503, detail="frontend_index_unavailable")
        return body

    async def get_html(self) -> str:
        """Return rewritten index.html, cached for ``ttl`` seconds."""
        now = self.clock()
        if self._rendered_html is not None and now - self._rendered_at < self.ttl:
            return self._rendered_html

        if self._raw_html is None or now - self._raw_loaded_at >= self.ttl:
            self._raw_html = await self._load_raw_html()
            self._raw_loaded_at = now

        branding = await self.branding_store.get_branding()
        rendered = render_rewritten_index_html(self._raw_html, branding)
        self._rendered_html = rendered
        self._rendered_at = now
        return rendered
