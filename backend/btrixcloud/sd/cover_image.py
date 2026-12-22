"""Check a collection cover before it is stored.

Covers are served from the site's own address, so the type has to come from the
content. A file name is chosen by whoever uploads the file.
"""

from collections.abc import AsyncIterable

from fastapi import HTTPException

TOO_LARGE = "max_thumbnail_size_2_mb_exceeded"
NOT_AN_IMAGE = "thumbnail_not_an_image"


def detect_image(data: bytes) -> tuple[str, str] | None:
    """(MIME type, file extension) of a picture that every browser can show."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif", ".avif"
    return None


async def read_cover(
    stream: AsyncIterable[bytes], max_size: int
) -> tuple[bytes, str, str]:
    """Read a whole cover: (content, MIME type, file extension)."""
    data = bytearray()
    async for chunk in stream:
        data += chunk
        if len(data) > max_size:
            raise HTTPException(status_code=400, detail=TOO_LARGE)

    image = detect_image(bytes(data[:16]))
    if not image:
        raise HTTPException(status_code=400, detail=NOT_AN_IMAGE)
    return bytes(data), *image
