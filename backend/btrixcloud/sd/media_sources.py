"""Read explicitly selected, stationary local library snapshots.

Discovery is read-only and performs no network requests. Keep the snapshot
unchanged until the importer finishes opening the returned files. Exhaust the
iterator before uploading to catch malformed later entries in a preflight.
"""

import json
import ntpath
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path, PureWindowsPath


class MediaSourceError(ValueError):
    """The selected snapshot cannot be imported as supplied."""


@dataclass(frozen=True)
class MediaSource:
    path: Path
    title: str
    authors: list[str]
    description: str
    format: str


def _check(path: Path, *, directory: bool) -> Path:
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise MediaSourceError(f"Links are not supported: {path.name}")
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise MediaSourceError(f"Unexpected file type: {path.name}")
    return path


def _root(root: Path) -> Path:
    if (
        str(root).startswith(("//", "\\\\"))
        or ".." in root.parts
        or (root.drive and not root.is_absolute())
    ):
        raise MediaSourceError("Expected a local snapshot directory")
    root = root.absolute()
    for parent in reversed(root.parents):
        _check(parent, directory=True)
    return _check(root, directory=True)


def _is_reserved_name(name: str) -> bool:
    checker = getattr(ntpath, "isreserved", None)
    if checker is not None:
        return bool(checker(name))
    return PureWindowsPath(name).is_reserved()


def _child(parent: Path, name: str, *, directory: bool = False) -> Path:
    # Calibre stores slash-separated relative directories and extensionless
    # basenames. Validate each component before touching anything beneath it.
    if (
        not name
        or name.endswith((" ", "."))
        or any(c in '/\\:<>"|?*' or ord(c) < 32 for c in name)
        or _is_reserved_name(name)
    ):
        raise MediaSourceError("Unsafe library path component")
    return _check(parent / name, directory=directory)


def _text(value: object, limit: int, field: str) -> str:
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
        raise MediaSourceError(f"Invalid {field}")
    return value.strip()


def _source(
    path: Path, title: object, authors: object, description: object
) -> MediaSource:
    if not isinstance(authors, list) or len(authors) > 32:
        raise MediaSourceError("Invalid authors")
    names = [
        _text(a.get("name") if isinstance(a, dict) else a, 120, "author")
        for a in authors
    ]
    if description is None:
        description = ""
    if not isinstance(description, str) or len(description.strip()) > 3000:
        raise MediaSourceError("Invalid description")
    return MediaSource(
        path,
        _text(title, 300, "title"),
        names,
        description.strip(),
        path.suffix[1:].lower(),
    )


def discover_calibre(root: Path, books: Path | None = None) -> Iterator[MediaSource]:
    """Read a checkpointed Calibre snapshot. Emit one item per PDF or EPUB.

    ``books`` is the folder with the book files when it is not the folder of
    metadata.db (Calibre-Web: "Separate Book Files from Library").
    """
    try:
        root = _root(root)
        books = _root(books) if books else root
        db = _child(root, "metadata.db")
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                (root / (db.name + suffix)).lstat()
            except FileNotFoundError:
                continue
            raise MediaSourceError("Use a clean offline Calibre snapshot")
        with closing(
            sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            rows = conn.execute(
                """
                SELECT d.rowid, b.title, b.path, d.name, lower(d.format), a.name
                FROM data AS d
                JOIN books AS b ON b.id=d.book
                LEFT JOIN books_authors_link AS l ON l.book=b.id
                LEFT JOIN authors AS a ON a.id=l.author
                WHERE lower(d.format) IN ('pdf', 'epub')
                ORDER BY b.id, d.rowid, l.rowid
                """
            )
            for _, entries in groupby(rows, lambda row: row[0]):
                first = next(entries)
                _, title, relative, stem, fmt, author = first
                if (
                    not isinstance(relative, str)
                    or not isinstance(stem, str)
                    or not stem
                ):
                    raise MediaSourceError("Invalid Calibre path")
                directory = books
                for part in relative.split("/"):
                    directory = _child(directory, part, directory=True)
                path = _child(directory, f"{stem}.{fmt}")
                authors = [author] if author is not None else []
                authors.extend(row[5] for row in entries if row[5] is not None)
                yield _source(path, title, authors, "")
    except (sqlite3.Error, OSError) as exc:
        raise MediaSourceError(f"Cannot read Calibre snapshot: {exc}") from exc


_AUDIO = {".mp3", ".m4b"}
_OTHER_AUDIO = {
    ".aac",
    ".m4a",
    ".ogg",
    ".opus",
    ".flac",
    ".wma",
    ".wav",
    ".mp4",
    ".aax",
}
_MAX_SIDECAR = 1024 * 1024


def _audiobook(directory: Path) -> MediaSource:
    sidecar = _child(directory, "metadata.json")
    with sidecar.open("rb") as source:
        content = source.read(_MAX_SIDECAR + 1)
    if len(content) > _MAX_SIDECAR:
        raise MediaSourceError("Audiobookshelf metadata exceeds 1 MiB")
    metadata = json.loads(content.decode("utf-8-sig"))
    if not isinstance(metadata, dict):
        raise MediaSourceError("Invalid Audiobookshelf metadata")
    tracks = []
    for path in directory.iterdir():
        _child(directory, path.name)
        suffix = path.suffix.lower()
        if suffix in _OTHER_AUDIO:
            raise MediaSourceError(f"Unsupported audio format in {directory.name}")
        if suffix in _AUDIO:
            tracks.append(path)
    declared = metadata.get("audioFiles")
    if len(tracks) != 1 or (
        declared is not None and (not isinstance(declared, list) or len(declared) != 1)
    ):
        raise MediaSourceError(f"Expected one MP3 or M4B in {directory.name}")
    return _source(
        tracks[0],
        metadata.get("title"),
        metadata.get("authors", []),
        metadata.get("description"),
    )


def discover_audiobookshelf(root: Path) -> Iterator[MediaSource]:
    """Read a single book directory or a flat set of such directories.

    Each must contain a UTF-8 metadata.json with top-level title, optional
    authors and description. Embedded chapters in a single file are fine.
    """
    try:
        root = _root(root)
        entries = sorted(root.iterdir())
        if root / "metadata.json" in entries:
            yield _audiobook(root)
            return
        for path in entries:
            yield _audiobook(_child(root, path.name, directory=True))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise MediaSourceError(f"Cannot read Audiobookshelf snapshot: {exc}") from exc
