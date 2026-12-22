"""Export one hostname from ordinary Browsertrix WACZs, without source logs.

Use the CDXJ as a locator only. Check the actual WARC record before copying
any bytes. The caller bounds the aggregate source size and owns all streams.

A revisit record holds no content, only the address and time of an identical
copy. That copy can belong to another host or an earlier archive, so a second
pass adds the copies the export refers to. They are not listed as pages.
"""

import gzip
import hashlib
import json
import re
import struct
import zlib
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from itertools import groupby
from typing import IO, Any, BinaryIO
from urllib.parse import urldefrag, urlsplit
from zipfile import ZIP64_LIMIT, ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

MAX_METADATA = 64 << 20
MAX_DIRECTORY = 2 << 20
MAX_ROWS = 100_000
MAX_LINE = 1 << 20
# Screenshots, text and page details of the crawler ("urn:thumbnail:...").
# They are never exported, so they only stop an endless index.
MAX_INTERNAL = 128 << 20
MAX_RECORD = 64 << 20
MAX_INFLATED = 8 << 30
MAX_ARCHIVE = ZIP64_LIMIT
MAX_HEADER = 64 << 10
WARC = "site.warc.gz"


class NoSitePages(Exception):
    """No archived pages for this host."""


class InvalidArchive(Exception):
    """Malformed or unsupported WACZ input."""


class ExportTooLarge(Exception):
    """An export would exceed the resource budget."""


def _check_directory(source: BinaryIO) -> None:
    """Bound the central directory before ZipFile reads it into memory.

    ZIP end records are 22 bytes plus a comment of at most 65535 bytes.
    ZIP64 archives can put a 56-byte end record and 20-byte locator before it.
    """
    end = source.seek(0, 2)
    source.seek(max(0, end - (65535 + 22 + 76)))
    tail = source.read()
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or len(tail) < pos + 22:
        raise InvalidArchive
    size = struct.unpack_from("<I", tail, pos + 12)[0]
    if pos >= 20 and tail[pos - 20 : pos - 16] == b"PK\x06\x07":
        if pos < 76 or tail[pos - 76 : pos - 72] != b"PK\x06\x06":
            raise InvalidArchive
        size = struct.unpack_from("<Q", tail, pos - 76 + 40)[0]
    if size > MAX_DIRECTORY:
        raise ExportTooLarge


def _matches(url: str, host: str) -> bool:
    target = urlsplit(url)
    return (
        target.scheme in ("http", "https")
        and target.username is None
        and "\\" not in target.netloc
        and target.hostname is not None
        and target.hostname == host
    )


def _json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def _resource(name: str, size: int, digest: str) -> dict[str, Any]:
    return {
        "name": name.rsplit("/", 1)[-1].lower(),
        "path": name,
        "bytes": size,
        "hash": "sha256:" + digest,
    }


# These decide what a record is, so a second value would be ambiguous. Others may
# repeat: the crawler writes WARC-Protocol once for h2 and once for tls/1.3.
_SINGLE_HEADERS = {
    "content-length",
    "warc-refers-to-date",
    "warc-refers-to-target-uri",
    "warc-target-uri",
    "warc-type",
}


# URL, second and digest. One URL can change within a second.
Place = tuple[str, str, str]


def _digest(entry: dict[str, Any]) -> str:
    return str(entry.get("digest", "")).rsplit(":", 1)[-1]


def _stamp(date: str) -> str:
    """The 14 digits a CDXJ line uses for a WARC date."""
    return re.sub(r"[^0-9]", "", date)[:14]


def _validate(record: bytes, url: str) -> tuple[int, tuple[str, str] | None]:
    """Verify one gzip member contains exactly one WARC response for ``url``.

    Returns its inflated size and, for a revisit, where the content is.
    """
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    start = decoder.decompress(record, MAX_HEADER)
    headers, sep, _ = start.partition(b"\r\n\r\n")
    lines = headers.decode().split("\r\n")
    if not sep or lines[0] not in ("WARC/1.0", "WARC/1.1"):
        raise InvalidArchive
    fields = {}
    for line in lines[1:]:
        key, value = line.split(":", 1)
        key = key.lower()
        if key in fields and key in _SINGLE_HEADERS:
            raise InvalidArchive
        fields[key] = value.strip()
    if fields["warc-target-uri"].strip("<>") != url or fields["warc-type"] not in (
        "response",
        "resource",
        "revisit",
    ):
        raise InvalidArchive
    source = None
    if fields["warc-type"] == "revisit":
        refers = fields.get("warc-refers-to-target-uri", url).strip("<>")
        if urlsplit(refers).scheme not in ("http", "https"):
            raise InvalidArchive
        source = refers, _stamp(fields.get("warc-refers-to-date", ""))

    # Do not accept extra compressed members or trailing records in one range.
    size = len(start)
    tail = start[-4:]
    while decoder.unconsumed_tail and not decoder.eof:
        chunk = decoder.decompress(decoder.unconsumed_tail, 1 << 20)
        size += len(chunk)
        if size > 4 * MAX_RECORD:
            raise ExportTooLarge
        tail = (tail + chunk)[-4:]
    if (
        not decoder.eof
        or decoder.unused_data
        or tail != b"\r\n\r\n"
        or size != len(headers) + 8 + int(fields["content-length"])
    ):
        raise InvalidArchive
    return size, source


class _Export:
    def __init__(self, host: str) -> None:
        self.host = host
        self.remaining = MAX_METADATA
        self.rows = MAX_ROWS
        self.internal = MAX_INTERNAL
        self.inflated = MAX_INFLATED
        self.offset = 0
        self.digest = hashlib.sha256()
        self.index: list[bytes] = []
        self.urls: set[str] = set()
        self.pages: list[tuple[str, bytes]] = []
        self.stored: set[Place] = set()
        self.needed: set[Place] = set()

    def missing(self) -> set[Place]:
        """Content that exported revisits refer to and the output lacks."""
        return self.needed - self.stored

    def lines(self, source: IO[bytes] | gzip.GzipFile) -> Iterator[bytes]:
        while line := source.readline(MAX_LINE + 1):
            if line.startswith(b"urn:"):
                self.internal -= len(line)
                if self.internal < 0 or len(line) > MAX_LINE:
                    raise ExportTooLarge
                continue
            self.remaining -= len(line)
            self.rows -= 1
            if self.rows < 0 or self.remaining < 0 or len(line) > MAX_LINE:
                raise ExportTooLarge
            if line.strip():
                yield line

    def read_pages(self, archive: ZipFile) -> None:
        for file in ("pages/pages.jsonl", "pages/extraPages.jsonl"):
            if file not in archive.namelist():
                continue
            with archive.open(file) as stream:
                for line in self.lines(stream):
                    page = json.loads(line)
                    if not self._same_site(page.get("url")):
                        continue
                    # Never copy source filenames, extracted text or collection data.
                    fields = ("id", "url", "title", "ts", "mime", "status")
                    clean = {k: page[k] for k in fields if k in page}
                    self.pages.append((urldefrag(page["url"]).url, _json(clean)))

    def _same_site(self, url: str | None) -> bool:
        return bool(url and _matches(url, self.host))

    def records(
        self,
        stream: IO[bytes] | gzip.GzipFile,
        wanted: Callable[[dict[str, Any], str], bool],
    ) -> Iterator[tuple[str, int, bytes, dict[str, Any]]]:
        for line in self.lines(stream):
            key, ts, raw = line.rstrip().split(b" ", 2)
            entry = json.loads(raw)
            if not wanted(entry, ts.decode()):
                continue
            if not key or not re.fullmatch(rb"[0-9]{14}", ts):
                raise InvalidArchive
            filename = entry["filename"].removeprefix("archive/")
            if "/" in filename or not filename.endswith(".warc.gz"):
                raise InvalidArchive
            clean = {
                k: entry[k]
                for k in ("url", "mime", "status", "digest", "method")
                if k in entry
            }
            clean["length"] = int(entry["length"])
            yield "archive/" + filename, int(entry["offset"]), key + b" " + ts, clean

    def add(self, archive: ZipFile, output: IO[bytes]) -> None:
        """Copy the pages and records of this host."""
        self._copy(archive, output, lambda entry, _: self._same_site(entry.get("url")))

    def add_originals(self, archive: ZipFile, output: IO[bytes]) -> None:
        """Copy content that already exported revisits refer to."""
        missing = self.missing()
        self._copy(
            archive,
            output,
            lambda entry, ts: (
                entry.get("mime") != "warc/revisit"
                and (entry.get("url"), ts, _digest(entry)) in missing
            ),
            originals=True,
        )

    def _copy(
        self,
        archive: ZipFile,
        output: IO[bytes],
        wanted: Callable[[dict[str, Any], str], bool],
        originals: bool = False,
    ) -> None:
        files = archive.infolist()
        if len(files) > 4096:
            raise ExportTooLarge
        if len(files) != len(set(archive.namelist())) or any(
            f.compress_type not in (ZIP_STORED, ZIP_DEFLATED) for f in files
        ):
            raise InvalidArchive
        if not originals:
            self.read_pages(archive)
        indexes = [
            name
            for name in archive.namelist()
            if name.endswith((".cdxj", ".cdx", ".cdx.gz", ".cdxj.gz"))
            and name.startswith("indexes/")
        ]
        if not indexes:
            raise InvalidArchive
        ranges = []
        for name in indexes:
            with archive.open(name) as stream:
                if name.endswith(".gz"):
                    with gzip.GzipFile(fileobj=stream, mode="rb") as unzipped:
                        ranges.extend(self.records(unzipped, wanted))
                else:
                    ranges.extend(self.records(stream, wanted))

        # Read each member in offset order. Backward ZipExtFile seeks would
        # restart decompression from byte zero on every selected record.
        ranges.sort(key=lambda r: (r[0], r[1]))
        for name, selected in groupby(ranges, key=lambda r: r[0]):
            self.inflated -= archive.getinfo(name).file_size
            if self.inflated < 0:
                raise ExportTooLarge
            with archive.open(name) as warc:
                for _, offset, prefix, entry in selected:
                    digest = _digest(entry)
                    place = entry["url"], prefix[-14:].decode(), digest
                    if originals and place in self.stored:
                        continue
                    length = int(entry["length"])
                    if length > MAX_RECORD or self.offset + length > MAX_ARCHIVE:
                        raise ExportTooLarge
                    if (
                        length <= 0
                        or offset < warc.tell()
                        or warc.seek(offset) != offset
                    ):
                        raise InvalidArchive
                    record = warc.read(length)
                    if len(record) != length:
                        raise InvalidArchive
                    inflated, source = _validate(record, entry["url"])
                    self.inflated -= inflated
                    if self.inflated < 0:
                        raise ExportTooLarge
                    if source is None:
                        self.stored.add(place)
                    elif originals:
                        raise InvalidArchive
                    else:
                        self.needed.add((*source, digest))
                    entry.update(
                        filename=WARC, offset=str(self.offset), length=str(length)
                    )
                    self.index.append(prefix + b" " + _json(entry) + b"\n")
                    if not originals:
                        self.urls.add(urldefrag(entry["url"]).url)
                    output.write(record)
                    self.digest.update(record)
                    self.offset += length

    def finish(self, target: ZipFile) -> None:
        pages = [line for url, line in self.pages if url in self.urls]
        if not pages:
            raise NoSitePages
        resources = [_resource("archive/" + WARC, self.offset, self.digest.hexdigest())]
        header = {
            "format": "json-pages-1.0",
            "id": "pages",
            "title": self.host,
            "hasText": False,
        }
        # All matching pages, including non-seed pages, are browsable directly.
        for path, content in (
            ("indexes/index.cdxj", b"".join(sorted(self.index))),
            ("pages/pages.jsonl", _json(header) + b"\n" + b"\n".join(pages) + b"\n"),
        ):
            target.writestr(path, content)
            resources.append(
                _resource(path, len(content), hashlib.sha256(content).hexdigest())
            )
        package_data: dict[str, Any] = {
            "resources": resources,
            "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "wacz_version": "1.1.1",
            "software": "Star Dream Archive",
        }
        if missing := len(self.missing()):
            # The archive that held the content is gone. Say so in the file.
            package_data["description"] = (
                f"{missing} repeated resources refer to content that is no longer stored."
            )
        package = _json(package_data)
        target.writestr("datapackage.json", package)
        target.writestr(
            "datapackage-digest.json",
            _json(
                {
                    "path": "datapackage.json",
                    "hash": "sha256:" + hashlib.sha256(package).hexdigest(),
                }
            ),
        )


def export_site(
    sources: Sequence[BinaryIO],
    output: BinaryIO,
    host: str,
    required: Sequence[BinaryIO] = (),
) -> None:
    """Write a new unsigned WACZ to an empty stream. Discard output on error.

    ``required`` are archives outside the collection that hold content of its
    revisit records. Nothing else is taken from them.
    """
    export = _Export(host)
    try:
        with ZipFile(output, "w") as target:
            # Forced ZIP64 adds a local-only extra field on small archives.
            # ReplayWeb.page computes byte ranges from the central directory
            # and would read every compressed WARC record 20 bytes too early.
            with target.open("archive/" + WARC, "w") as warc:
                for source in sources:
                    _check_directory(source)
                    with ZipFile(source) as archive:
                        export.add(archive, warc)
                # The second pass reads the same indexes again.
                export.remaining, export.rows = MAX_METADATA, MAX_ROWS
                export.internal = MAX_INTERNAL
                for source in (*sources, *required):
                    if not export.missing():
                        break
                    _check_directory(source)
                    with ZipFile(source) as archive:
                        export.add_originals(archive, warc)
            export.finish(target)
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        BadZipFile,
        EOFError,
        gzip.BadGzipFile,
        zlib.error,
        RuntimeError,
        OverflowError,
        RecursionError,
    ) as exc:
        raise InvalidArchive from exc
    output.seek(0)
