"""External download links attached to archived crawls (design section 9)."""

from typing import Annotated
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import AfterValidator, BaseModel, Field, field_validator

MAX_EXTERNAL_LINKS = 10


def _validate_http_url(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("url must be a string")
    trimmed = value.strip()
    if not trimmed or len(trimmed) > 2048:
        raise ValueError("url length must be between 1 and 2048 characters")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in trimmed):
        raise ValueError("url must not contain whitespace or control characters")
    parts = urlsplit(trimmed)
    if (
        parts.scheme.lower() not in ("http", "https")
        or not parts.netloc
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("url must be an http:// or https:// URL")
    return trimmed


def _clean_optional_text(value: object, *, max_len: int, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    trimmed = value.strip()
    if not trimmed:
        return None
    if len(trimmed) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters")
    return trimmed


class ExternalLink(BaseModel):
    """One external download link on a crawl (e.g. cloud drive mirror)."""

    id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=40)
    url: str = Field(min_length=1, max_length=2048)
    code: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=200)

    @field_validator("id", mode="before")
    @classmethod
    def _clean_id(cls, value: object) -> str:
        if value is None:
            return uuid4().hex
        if not isinstance(value, str):
            raise ValueError("id must be a string")
        trimmed = value.strip()
        if not trimmed:
            return uuid4().hex
        if len(trimmed) > 64:
            raise ValueError("id must be at most 64 characters")
        return trimmed

    @field_validator("label", mode="before")
    @classmethod
    def _clean_label(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("label must be a string")
        trimmed = value.strip()
        if not trimmed or len(trimmed) > 40:
            raise ValueError("label length must be between 1 and 40 characters")
        return trimmed

    @field_validator("url", mode="before")
    @classmethod
    def _clean_url(cls, value: object) -> str:
        return _validate_http_url(value)

    @field_validator("code", mode="before")
    @classmethod
    def _clean_code(cls, value: object) -> str | None:
        return _clean_optional_text(value, max_len=32, field_name="code")

    @field_validator("note", mode="before")
    @classmethod
    def _clean_note(cls, value: object) -> str | None:
        return _clean_optional_text(value, max_len=200, field_name="note")


def validate_external_links(links: list[ExternalLink] | None) -> list[ExternalLink]:
    """Validate count (<= 10) and uniqueness of ``id`` across external links."""
    if links is None:
        return []
    if len(links) > MAX_EXTERNAL_LINKS:
        raise ValueError(f"at most {MAX_EXTERNAL_LINKS} external links are allowed")
    seen: set[str] = set()
    validated: list[ExternalLink] = []
    for item in links:
        link = (
            item
            if isinstance(item, ExternalLink)
            else ExternalLink.model_validate(item)
        )
        if link.id in seen:
            raise ValueError(f"duplicate external link id: {link.id!r}")
        seen.add(link.id)
        validated.append(link)
    return validated


ExternalLinkList = Annotated[
    list[ExternalLink], AfterValidator(validate_external_links)
]
