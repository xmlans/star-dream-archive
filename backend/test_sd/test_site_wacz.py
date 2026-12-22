"""Offline fixture checks for per-host WACZ derivatives."""

import gzip
import hashlib
import json
import zipfile
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from btrixcloud.sd import site_wacz as site

HOST = "example.test"
PAGE = "https://example.test:8443/index"
FOREIGN = "https://sub.example.test/elsewhere"
STYLES = "http://example.test/main.css"


def record(url, content=b"hello", kind="response", extra=""):
    payload = b"HTTP/1.1 200 OK\r\n\r\n" + content
    return gzip.compress(
        (
            f"WARC/1.1\r\nWARC-Type: {kind}\r\nWARC-Target-URI: {url}\r\n"
            f"{extra}Content-Length: {len(payload)}\r\n\r\n"
        ).encode()
        + payload
        + b"\r\n\r\n"
    )


def fixture(records, *, compressed=False, extra=False, digest=None):
    output = BytesIO()
    warc = bytearray()
    lines = []
    pages = ['{"format":"json-pages-1.0","title":"omitted"}']
    for url, data in records:
        entry = {
            "filename": "original.warc.gz",
            "offset": str(len(warc)),
            "length": str(len(data)),
            "url": url,
            "referrer": FOREIGN,
        }
        if digest:
            entry["digest"] = digest
        lines.append(
            f"test,example)/{url.rsplit('/', 1)[-1]} 20251224121212 {json.dumps(entry)}\n".encode()
        )
        if url != STYLES:
            pages.append(
                json.dumps(
                    {"url": url, "ts": "2025-12-24T12:12:12Z", "text": "omitted"}
                )
            )
        warc.extend(data)
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("archive/original.warc.gz", warc)
        archive.writestr("logs/job.log", "omitted")
        archive.writestr("datapackage.json", '{"description":"omitted"}')
        archive.writestr(
            "pages/extraPages.jsonl" if extra else "pages/pages.jsonl", "\n".join(pages)
        )
        if compressed:
            # gzip members per block are used alongside index.idx.
            archive.writestr(
                "indexes/index.cdx.gz", b"".join(map(gzip.compress, reversed(lines)))
            )
            archive.writestr("indexes/index.idx", "omitted")
        else:
            archive.writestr("indexes/index.cdxj", b"".join(reversed(lines)))
    return output


def test_export_site_reindexes_filtered_records_across_archives():
    second = "https://example.test/blog"
    one = fixture(
        [
            (FOREIGN, record(FOREIGN, b"omitted")),
            (STYLES, record(STYLES, b"x" * 1100000)),
            (PAGE, record(PAGE)),
        ]
    )
    two = fixture(
        [(second, record(second)), (FOREIGN, record(FOREIGN))],
        compressed=True,
        extra=True,
    )
    result = BytesIO()
    site.export_site([one, two], result, HOST)
    assert result.tell() == 0
    with ZipFile(result) as archive:
        # A range reader infers the member start from the central directory.
        warc = archive.getinfo("archive/site.warc.gz")
        start = warc.header_offset + 30 + len(warc.filename.encode()) + len(warc.extra)
        assert result.getvalue()[start : start + 2] == b"\x1f\x8b"
        assert set(archive.namelist()) == {
            "archive/site.warc.gz",
            "indexes/index.cdxj",
            "pages/pages.jsonl",
            "datapackage.json",
            "datapackage-digest.json",
        }
        package = archive.read("datapackage.json")
        assert json.loads(archive.read("datapackage-digest.json"))["hash"] == (
            "sha256:" + hashlib.sha256(package).hexdigest()
        )
        for item in json.loads(package)["resources"]:
            data = archive.read(item["path"])
            assert item["bytes"] == len(data)
            assert item["hash"] == "sha256:" + hashlib.sha256(data).hexdigest()
            assert b"omitted" not in data and FOREIGN.encode() not in data
        pages = archive.read("pages/pages.jsonl").splitlines()
        assert [json.loads(p)["url"] for p in pages[1:]] == [PAGE, second]
        warc = archive.read("archive/site.warc.gz")
        assert FOREIGN.encode() not in gzip.decompress(warc)
        lines = archive.read("indexes/index.cdxj").splitlines()
        assert lines == sorted(lines)
        urls = []
        for line in lines:
            row = json.loads(line.split(b" ", 2)[2])
            offset, length = int(row["offset"]), int(row["length"])
            urls.append(row["url"])
            assert row["filename"] == "site.warc.gz"
            raw = gzip.decompress(warc[offset : offset + length])
            assert b"WARC-Target-URI: " + row["url"].encode() + b"\r\n" in raw
        assert set(urls) == {PAGE, second, STYLES}


@pytest.mark.parametrize(
    "url",
    [
        FOREIGN,
        STYLES,
        "https://example.test.invalid/",
        "https://example.test@elsewhere.test/",
        "https://elsewhere.test@example.test/",
        "urn:pageinfo:https://example.test/",
    ],
)
def test_no_matching_pages(url):
    with pytest.raises(site.NoSitePages):
        site.export_site([fixture([(url, record(url))])], BytesIO(), HOST)


@pytest.mark.parametrize(
    "data",
    [
        record(FOREIGN),
        record(PAGE) + record(FOREIGN),
        record(PAGE)[:-1],
        record(PAGE, kind="request"),
        record(PAGE, extra=f"WARC-Target-URI: {FOREIGN}\r\n"),
        gzip.compress(gzip.decompress(record(PAGE)) + gzip.decompress(record(FOREIGN))),
        b"invalid",
    ],
)
def test_invalid_or_misleading_range_is_rejected(data):
    with pytest.raises(site.InvalidArchive):
        site.export_site([fixture([(PAGE, data)])], BytesIO(), HOST)


@pytest.mark.parametrize(
    "budget",
    [
        "MAX_RECORD",
        "MAX_ARCHIVE",
        "MAX_METADATA",
        "MAX_ROWS",
        "MAX_INFLATED",
        "MAX_DIRECTORY",
    ],
)
def test_limits(monkeypatch, budget):
    monkeypatch.setattr(site, budget, 1)
    with pytest.raises(site.ExportTooLarge):
        site.export_site(
            [fixture([(PAGE, record(PAGE))], compressed=True)], BytesIO(), HOST
        )


@pytest.mark.parametrize("compressed", [True, False])
def test_screenshots_and_text_do_not_use_up_the_export(monkeypatch, compressed):
    source = fixture([(PAGE, record(PAGE))], compressed=compressed)
    urn = b"".join(
        b'urn:%s:%s 20251224121212 {"url":"urn:x"}\n' % (kind, PAGE.encode())
        for kind in (b"thumbnail", b"text", b"pageinfo") * 20
    )
    name = "indexes/more.cdx.gz" if compressed else "indexes/more.cdxj"
    with ZipFile(source, "a") as archive:
        archive.writestr(name, gzip.compress(urn) if compressed else urn)

    monkeypatch.setattr(site, "MAX_ROWS", 5)
    output = BytesIO()
    site.export_site([source], output, HOST)
    with ZipFile(output) as archive:
        assert b"urn:" not in archive.read("indexes/index.cdxj")

    monkeypatch.setattr(site, "MAX_INTERNAL", 100)
    with pytest.raises(site.ExportTooLarge):
        site.export_site([source], BytesIO(), HOST)


def test_invalid_container():
    with pytest.raises(site.InvalidArchive):
        site.export_site([BytesIO(b"not a WACZ")], BytesIO(), HOST)


def test_zip64_input(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(zipfile, "ZIP64_LIMIT", 100)
        source = fixture([(PAGE, record(PAGE))])
    output = BytesIO()
    site.export_site([source], output, HOST)
    assert PAGE.encode() in ZipFile(output).read("pages/pages.jsonl")


def test_real_https_capture_repeats_warc_protocol():
    # browsertrix-crawler writes one line per protocol layer
    data = record(PAGE, extra="WARC-Protocol: h2\r\nWARC-Protocol: tls/1.3\r\n")
    output = BytesIO()
    site.export_site([fixture([(PAGE, data)])], output, HOST)
    with ZipFile(output) as archive:
        assert archive.testzip() is None


CDN = "https://cdn.other.test/lib.js"
COPY = "https://example.test/lib.js"


def revisit(url, original, date="2025-12-24T12:12:12.345Z"):
    return record(
        url,
        b"",
        kind="revisit",
        extra=(
            f"WARC-Refers-To-Target-URI: {original}\r\nWARC-Refers-To-Date: {date}\r\n"
        ),
    )


def exported(sources, required=()):
    output = BytesIO()
    site.export_site(sources, output, HOST, required)
    with ZipFile(output) as archive:
        lines = archive.read("indexes/index.cdxj").splitlines()
        pages = archive.read("pages/pages.jsonl").splitlines()[1:]
        package = json.loads(archive.read("datapackage.json"))
    return (
        sorted(json.loads(line.split(b" ", 2)[2])["url"] for line in lines),
        [json.loads(page)["url"] for page in pages],
        package,
    )


def test_content_of_revisits_comes_along_from_other_hosts_and_archives():
    # The copy was stored under another host, in an earlier archive.
    first = fixture([(CDN, record(CDN, b"library")), (FOREIGN, record(FOREIGN))])
    second = fixture([(PAGE, record(PAGE)), (COPY, revisit(COPY, CDN))])
    urls, pages, package = exported([first, second])
    assert urls == sorted([PAGE, COPY, CDN])
    # Only this host is listed, and no unrelated record was added.
    assert pages == [PAGE, COPY]
    assert "description" not in package

    # An archive outside the collection gives its content, not its pages.
    outside = fixture([(CDN, record(CDN, b"library")), (STYLES, record(STYLES))])
    urls, pages, _ = exported([second], [outside])
    assert urls == sorted([PAGE, COPY, CDN]) and pages == [PAGE, COPY]


def test_missing_content_of_a_revisit_is_stated_in_the_file():
    source = fixture([(PAGE, record(PAGE)), (COPY, revisit(COPY, CDN))])
    urls, _, package = exported([source])
    assert urls == [PAGE, COPY] or urls == [COPY, PAGE]
    assert package["description"].startswith("1 repeated")


def test_revisit_cannot_point_outside_the_web():
    with pytest.raises(site.InvalidArchive):
        exported([fixture([(PAGE, revisit(PAGE, "urn:text:secret"))])])


def test_content_from_the_same_second_must_have_the_same_digest():
    # The address answered twice within a second. Only one answer is wanted.
    source = fixture(
        [(PAGE, record(PAGE)), (COPY, revisit(COPY, CDN))], digest="sha-256:11"
    )
    other = fixture([(CDN, record(CDN, b"private"))], digest="sha-256:22")
    wanted = fixture([(CDN, record(CDN, b"library"))], digest="sha256:11")
    urls, _, package = exported([source], [other])
    assert CDN not in urls and "description" in package
    urls, _, package = exported([source], [other, wanted])
    assert urls.count(CDN) == 1 and "description" not in package
