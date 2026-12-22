"""Offline snapshot reader tests for Calibre-Web and Audiobookshelf sources."""

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from btrixcloud.sd import media_sources
from btrixcloud.sd.media_sources import (
    MediaSourceError,
    _is_reserved_name,
    discover_audiobookshelf,
    discover_calibre,
)


def _create_calibre_db(
    root: Path, rows: list[tuple[str, str, str, str, list[str]]]
) -> None:
    db = root / "metadata.db"
    conn = sqlite3.connect(db)
    try:
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, path TEXT NOT NULL);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, author INTEGER NOT NULL);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT NOT NULL, name TEXT NOT NULL);
            """
        )
        author_ids: dict[str, int] = {}
        for book_idx, (title, rel_path, stem, fmt, authors) in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO books (id, title, path) VALUES (?, ?, ?)",
                (book_idx, title, rel_path),
            )
            conn.execute(
                "INSERT INTO data (id, book, format, name) VALUES (?, ?, ?, ?)",
                (book_idx, book_idx, fmt, stem),
            )
            for author in authors:
                aid = author_ids.get(author)
                if aid is None:
                    aid = len(author_ids) + 1
                    author_ids[author] = aid
                    conn.execute(
                        "INSERT INTO authors (id, name) VALUES (?, ?)", (aid, author)
                    )
                conn.execute(
                    "INSERT INTO books_authors_link (book, author) VALUES (?, ?)",
                    (book_idx, aid),
                )
        conn.commit()
    finally:
        conn.close()


def test_discover_calibre_reads_pdf_and_epub_with_author_order(tmp_path: Path) -> None:
    book_dir = tmp_path / "Author One" / "Star Book (1)"
    book_dir.mkdir(parents=True)
    pdf = book_dir / "star-book.pdf"
    pdf.write_bytes(b"%PDF-1.7\n")
    epub_dir = tmp_path / "Author Two" / "Dream Note (2)"
    epub_dir.mkdir(parents=True)
    epub = epub_dir / "dream-note.epub"
    epub.write_bytes(b"PK\x03\x04")
    _create_calibre_db(
        tmp_path,
        [
            (
                "Star Book",
                "Author One/Star Book (1)",
                "star-book",
                "PDF",
                ["Alice", "Bob"],
            ),
            ("Dream Note", "Author Two/Dream Note (2)", "dream-note", "epub", []),
            (
                "Ignored Mobi",
                "Author Two/Dream Note (2)",
                "dream-note",
                "MOBI",
                ["Alice"],
            ),
        ],
    )

    items = list(discover_calibre(tmp_path))
    assert len(items) == 2
    assert items[0].path == pdf
    assert items[0].title == "Star Book"
    assert items[0].authors == ["Alice", "Bob"]
    assert items[0].format == "pdf"
    assert items[1].path == epub
    assert items[1].authors == []
    assert items[1].format == "epub"

    # metadata.db on this server, book files on a mounted storage server
    database = tmp_path / "database"
    database.mkdir()
    (tmp_path / "metadata.db").rename(database / "metadata.db")
    assert list(discover_calibre(database, tmp_path)) == items
    with pytest.raises(MediaSourceError):
        list(discover_calibre(database))


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_discover_calibre_rejects_uncheckpointed_sqlite(
    tmp_path: Path, suffix: str
) -> None:
    _create_calibre_db(tmp_path, [])
    (tmp_path / f"metadata.db{suffix}").write_bytes(b"x")
    with pytest.raises(MediaSourceError, match="clean offline Calibre snapshot"):
        list(discover_calibre(tmp_path))


@pytest.mark.parametrize(
    "rel_path, stem",
    [
        ("../escape", "book"),
        ("Author/CON", "book"),
        ("Author/Book ", "book"),
        ("Author/Book", "bad:name"),
    ],
)
def test_discover_calibre_rejects_unsafe_paths(
    tmp_path: Path, rel_path: str, stem: str
) -> None:
    _create_calibre_db(tmp_path, [("Bad", rel_path, stem, "pdf", ["Alice"])])
    with pytest.raises(MediaSourceError):
        list(discover_calibre(tmp_path))


def test_discover_audiobookshelf_single_and_flat_collection(tmp_path: Path) -> None:
    single = tmp_path / "single"
    single.mkdir()
    track = single / "book.m4b"
    track.write_bytes(b"\x00\x00\x00\x18ftypM4B ")
    (single / "metadata.json").write_text(
        json.dumps(
            {
                "title": "星梦有声",
                "authors": [{"name": "李明"}, "Zhang"],
                "description": "Intro",
                "audioFiles": [{"ino": "1"}],
            }
        ),
        encoding="utf-8",
    )

    [item] = list(discover_audiobookshelf(single))
    assert item.path == track
    assert item.title == "星梦有声"
    assert item.authors == ["李明", "Zhang"]
    assert item.description == "Intro"
    assert item.format == "m4b"

    second = tmp_path / "second"
    second.mkdir()
    mp3 = second / "part.mp3"
    mp3.write_bytes(b"ID3\x04\x00")
    (second / "metadata.json").write_text(
        json.dumps({"title": "Second Story"}), encoding="utf-8-sig"
    )
    items = list(discover_audiobookshelf(tmp_path))
    assert [i.format for i in items] == ["mp3", "m4b"]


def test_discover_audiobookshelf_rejects_unsupported_and_multi_track(
    tmp_path: Path,
) -> None:
    unsupported = tmp_path / "bad_fmt"
    unsupported.mkdir()
    (unsupported / "metadata.json").write_text(
        json.dumps({"title": "Bad"}), encoding="utf-8"
    )
    (unsupported / "track.flac").write_bytes(b"fLaC")
    with pytest.raises(MediaSourceError, match="Unsupported audio format"):
        list(discover_audiobookshelf(unsupported))

    multi = tmp_path / "multi"
    multi.mkdir()
    (multi / "metadata.json").write_text(
        json.dumps({"title": "Multi"}), encoding="utf-8"
    )
    (multi / "1.mp3").write_bytes(b"ID3")
    (multi / "2.mp3").write_bytes(b"ID3")
    with pytest.raises(MediaSourceError, match="Expected one MP3 or M4B"):
        list(discover_audiobookshelf(multi))

    oversized = tmp_path / "huge"
    oversized.mkdir()
    (oversized / "metadata.json").write_bytes(b"{" + b" " * (1024 * 1024))
    with pytest.raises(MediaSourceError, match="exceeds 1 MiB"):
        list(discover_audiobookshelf(oversized))


@pytest.mark.parametrize(
    "name, expected",
    [
        ("CON", True),
        ("con.txt", True),
        ("LPT1", True),
        ("NUL", True),
        ("book.pdf", False),
    ],
)
def test_is_reserved_name_with_and_without_ntpath_isreserved(
    monkeypatch: pytest.MonkeyPatch, name: str, expected: bool
) -> None:
    assert _is_reserved_name(name) is expected
    monkeypatch.setattr(media_sources, "ntpath", SimpleNamespace())
    assert _is_reserved_name(name) is expected
