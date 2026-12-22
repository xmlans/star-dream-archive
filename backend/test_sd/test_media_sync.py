"""Offline snapshot importer and sync CLI tests against MongoDB and MinIO."""

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio

from btrixcloud.models import Organization, OrgQuotas, StorageRef
from btrixcloud.orgs import OrgOps
from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.file_catalog import MEDIA_FILES
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.media_storage import (
    MediaIngestCancelled,
    MediaStorage,
    MediaStorageError,
)
from btrixcloud.sd.media_sync import (
    MediaSyncError,
    default_source_id,
    run_cli,
    sync_snapshot,
)
from test_sd.conftest import s3_client

pytestmark = pytest.mark.asyncio

PDF_A = b"%PDF-1.7\nalpha-book\n%%EOF"
PDF_B = b"%PDF-1.7\nbeta-book-updated\n%%EOF"
EPUB_A = b"PK\x03\x04\x14\x00\x00\x00\x00\x00mimetypeapplication/epub+zip"
MP3_A = b"ID3\x04\x00\x00\x00\x00\x00\x00audio-a"
M4B_A = b"\x00\x00\x00\x18ftypM4B \x00\x00\x00\x00M4B "


def _create_calibre_db(
    root: Path, rows: list[tuple[str, str, str, str, list[str]]]
) -> None:
    db = root / "metadata.db"
    if db.exists():
        db.unlink()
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


async def _list_bucket_keys(bucket_name: str) -> list[str]:
    async with s3_client() as client:
        resp = await client.list_objects_v2(Bucket=bucket_name)
        return [obj["Key"] for obj in resp.get("Contents", [])]


@pytest_asyncio.fixture
async def sync_env(mdb, sd_ops):
    await create_sd_indexes(mdb)
    await sd_ops.registry.refresh()
    oid = uuid4()
    org = Organization(
        id=oid,
        name="Sync Org",
        slug="sync-org",
        storage=StorageRef(name="default"),
        quotas=OrgQuotas(),
    )
    await mdb["organizations"].insert_one(org.to_dict())
    org_ops = OrgOps.__new__(OrgOps)
    org_ops.orgs = mdb["organizations"]
    store = MediaStorage(mdb, sd_ops)
    audit = AuditLog(mdb)
    return mdb, org_ops, store, audit, org


async def test_calibre_dry_run_import_idempotent_update_withdraw_relink_and_replace(
    sync_env, s3_bucket, tmp_path
) -> None:
    mdb, org_ops, store, audit, org = sync_env
    snap = tmp_path / "calibre"
    (snap / "Alice" / "Book One (1)").mkdir(parents=True)
    (snap / "Bob" / "Book Two (2)").mkdir(parents=True)
    pdf_path = snap / "Alice" / "Book One (1)" / "book-one.pdf"
    epub_path = snap / "Bob" / "Book Two (2)" / "book-two.epub"
    pdf_path.write_bytes(PDF_A)
    epub_path.write_bytes(EPUB_A)
    _create_calibre_db(
        snap,
        [
            ("Book One", "Alice/Book One (1)", "book-one", "pdf", ["Alice"]),
            ("Book Two", "Bob/Book Two (2)", "book-two", "epub", ["Bob"]),
        ],
    )

    # Dry-run preflight performs zero DB/S3/audit mutations.
    audit_before = await audit.coll.count_documents({})
    dry = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
        dry_run=True,
    )
    assert dry.dry_run is True
    assert dry.counts["create"] == 2
    assert dry.bytes_added == len(PDF_A) + len(EPUB_A)
    assert await mdb[MEDIA_FILES].count_documents({}) == 0
    assert await audit.coll.count_documents({}) == audit_before
    assert await _list_bucket_keys(s3_bucket.bucket) == []
    assert (await mdb["organizations"].find_one({"_id": org.id}))["bytesStored"] == 0

    # Initial import: fail-private defaults, never puts metadata.db on S3.
    first = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
    )
    assert first.counts["create"] == 2
    keys = await _list_bucket_keys(s3_bucket.bucket)
    assert len(keys) == 2
    assert all("/media/" in key and not key.endswith("metadata.db") for key in keys)
    docs = await mdb[MEDIA_FILES].find({"oid": org.id}).to_list(length=10)
    assert len(docs) == 2
    for doc in docs:
        assert doc["publication"]["public"] is False
        assert doc["publication"]["allowDownload"] is False
        assert doc["sync"]["sourceKind"] == "calibre"
        assert doc["sync"]["sourceId"] == "calibre-main"
        assert doc["sync"]["status"] == "active"

    # Curator publishes Book One; re-import is idempotent and preserves visibility.
    book_one = next(d for d in docs if d["format"] == "pdf")
    await mdb[MEDIA_FILES].update_one(
        {"_id": book_one["_id"]},
        {"$set": {"publication.public": True, "publication.allowDownload": True}},
    )
    repeat = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
    )
    assert repeat.counts["unchanged"] == 2
    assert (await mdb["organizations"].find_one({"_id": org.id}))["bytesStored"] == len(
        PDF_A
    ) + len(EPUB_A)

    # Metadata update preserves public/allowDownload.
    _create_calibre_db(
        snap,
        [
            (
                "Book One Revised",
                "Alice/Book One (1)",
                "book-one",
                "pdf",
                ["Alice", "Carol"],
            ),
            ("Book Two", "Bob/Book Two (2)", "book-two", "epub", ["Bob"]),
        ],
    )
    meta_up = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
    )
    assert meta_up.counts["update_metadata"] == 1
    assert meta_up.counts["unchanged"] == 1
    refreshed = await mdb[MEDIA_FILES].find_one({"_id": book_one["_id"]})
    assert refreshed["publication"] == {
        "title": "Book One Revised",
        "authors": ["Alice", "Carol"],
        "description": "",
        "public": True,
        "allowDownload": True,
    }

    # --no-withdraw-missing keeps missing items active.
    _create_calibre_db(
        snap,
        [("Book Two", "Bob/Book Two (2)", "book-two", "epub", ["Bob"])],
    )
    no_withdraw = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
        withdraw_missing=False,
    )
    assert no_withdraw.counts["withdraw"] == 0
    assert (await mdb[MEDIA_FILES].find_one({"_id": book_one["_id"]}))["sync"][
        "status"
    ] == "active"

    # Default withdraw_missing=True withdraws missing Book One privately.
    withdrawn = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
    )
    assert withdrawn.counts["withdraw"] == 1
    w_doc = await mdb[MEDIA_FILES].find_one({"_id": book_one["_id"]})
    assert w_doc["publication"]["public"] is False
    assert w_doc["publication"]["allowDownload"] is False
    assert w_doc["sync"]["status"] == "withdrawn"
    assert w_doc["sync"]["withdrawnAt"] is not None

    # Returning Book One relinks it privately and clears withdrawnAt without re-uploading.
    _create_calibre_db(
        snap,
        [
            ("Book One Back", "Alice/Book One (1)", "book-one", "pdf", ["Alice"]),
            ("Book Two", "Bob/Book Two (2)", "book-two", "epub", ["Bob"]),
        ],
    )
    relinked = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
    )
    assert relinked.counts["relink"] == 1
    assert len(await _list_bucket_keys(s3_bucket.bucket)) == 2
    r_doc = await mdb[MEDIA_FILES].find_one({"_id": book_one["_id"]})
    assert r_doc["sync"]["status"] == "active"
    assert "withdrawnAt" not in r_doc["sync"]
    assert r_doc["publication"]["public"] is False
    assert r_doc["publication"]["allowDownload"] is False

    # Replacing content at the same sourceKey supersedes old and ingests new privately.
    await mdb[MEDIA_FILES].update_one(
        {"_id": book_one["_id"]}, {"$set": {"publication.public": True}}
    )
    pdf_path.write_bytes(PDF_B)
    replaced = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
    )
    assert replaced.counts["replace_content"] == 1
    old_after = await mdb[MEDIA_FILES].find_one({"_id": book_one["_id"]})
    assert old_after["sync"]["status"] == "superseded"
    assert old_after["publication"]["public"] is False
    new_doc = await mdb[MEDIA_FILES].find_one(
        {"oid": org.id, "hash": hashlib.sha256(PDF_B).hexdigest()}
    )
    assert new_doc["sync"]["status"] == "active"
    assert new_doc["publication"]["public"] is False

    # Reverting sourceKey back to PDF_A relinks previously superseded doc and supersedes PDF_B.
    pdf_path.write_bytes(PDF_A)
    reverted = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="calibre-main",
    )
    assert reverted.counts["replace_content"] == 1
    assert (await mdb[MEDIA_FILES].find_one({"_id": book_one["_id"]}))["sync"][
        "status"
    ] == "active"
    assert (await mdb[MEDIA_FILES].find_one({"_id": new_doc["_id"]}))["sync"][
        "status"
    ] == "superseded"


async def test_audiobookshelf_import_never_uploads_metadata_json(
    sync_env, s3_bucket, tmp_path
) -> None:
    mdb, org_ops, store, audit, org = sync_env
    snap = tmp_path / "abs"
    (snap / "book-a").mkdir(parents=True)
    (snap / "book-b").mkdir(parents=True)
    (snap / "book-a" / "track.mp3").write_bytes(MP3_A)
    (snap / "book-a" / "metadata.json").write_text(
        json.dumps({"title": "星梦音频", "authors": ["张三"], "description": "简介"}),
        encoding="utf-8",
    )
    (snap / "book-b" / "track.m4b").write_bytes(M4B_A)
    (snap / "book-b" / "metadata.json").write_text(
        json.dumps({"title": "Second Audio", "authors": [{"name": "Lee"}]}),
        encoding="utf-8",
    )

    res = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="audiobookshelf",
        source=snap,
    )
    assert res.source_id == default_source_id("audiobookshelf", snap)
    assert res.counts["create"] == 2
    keys = await _list_bucket_keys(s3_bucket.bucket)
    assert len(keys) == 2
    assert all(not k.endswith("metadata.json") for k in keys)


async def test_ownership_protection_and_retiring_conflicts(sync_env, tmp_path) -> None:
    mdb, org_ops, store, audit, org = sync_env
    snap = tmp_path / "snap"
    (snap / "a").mkdir(parents=True)
    (snap / "b").mkdir(parents=True)
    (snap / "c").mkdir(parents=True)
    (snap / "d").mkdir(parents=True)
    (snap / "e").mkdir(parents=True)

    f_manual = snap / "a" / "manual.pdf"
    f_other_src = snap / "b" / "other.pdf"
    f_active_key = snap / "c" / "renamed.pdf"
    f_retiring = snap / "d" / "retiring.pdf"
    f_valid = snap / "e" / "valid.pdf"

    b_manual = b"%PDF-1.7\nmanual\n%%EOF"
    b_other = b"%PDF-1.7\nother\n%%EOF"
    b_active = b"%PDF-1.7\nactive-key\n%%EOF"
    b_retire = b"%PDF-1.7\nretiring\n%%EOF"
    b_valid = b"%PDF-1.7\nvalid\n%%EOF"

    for path, data in [
        (f_manual, b_manual),
        (f_other_src, b_other),
        (f_active_key, b_active),
        (f_retiring, b_retire),
        (f_valid, b_valid),
    ]:
        path.write_bytes(data)

    _create_calibre_db(
        snap,
        [
            ("Manual Override", "a", "manual", "pdf", ["A"]),
            ("Other Source", "b", "other", "pdf", ["B"]),
            ("Renamed Key", "c", "renamed", "pdf", ["C"]),
            ("Retiring", "d", "retiring", "pdf", ["D"]),
            ("Valid", "e", "valid", "pdf", ["E"]),
        ],
    )

    manual_id, other_id, active_id, retiring_id = uuid4(), uuid4(), uuid4(), uuid4()
    await mdb[MEDIA_FILES].insert_many(
        [
            {
                "_id": manual_id,
                "oid": org.id,
                "kind": "ebook",
                "format": "pdf",
                "filename": f"{org.id}/media/{manual_id.hex}",
                "size": len(b_manual),
                "hash": hashlib.sha256(b_manual).hexdigest(),
                "storage": {"name": "default", "custom": False},
                "publication": {
                    "title": "Keep Manual Title",
                    "authors": ["Owner"],
                    "description": "",
                    "public": True,
                    "allowDownload": True,
                },
            },
            {
                "_id": other_id,
                "oid": org.id,
                "kind": "ebook",
                "format": "pdf",
                "filename": f"{org.id}/media/{other_id.hex}",
                "size": len(b_other),
                "hash": hashlib.sha256(b_other).hexdigest(),
                "storage": {"name": "default", "custom": False},
                "sync": {
                    "sourceKind": "calibre",
                    "sourceId": "other-source",
                    "sourceKey": "b/other.pdf",
                    "status": "active",
                },
                "publication": {
                    "title": "Other Source Title",
                    "authors": ["Other"],
                    "description": "",
                    "public": True,
                    "allowDownload": False,
                },
            },
            {
                "_id": active_id,
                "oid": org.id,
                "kind": "ebook",
                "format": "pdf",
                "filename": f"{org.id}/media/{active_id.hex}",
                "size": len(b_active),
                "hash": hashlib.sha256(b_active).hexdigest(),
                "storage": {"name": "default", "custom": False},
                "sync": {
                    "sourceKind": "calibre",
                    "sourceId": "src-1",
                    "sourceKey": "c/original.pdf",
                    "status": "active",
                },
                "publication": {
                    "title": "Original Key",
                    "authors": ["C"],
                    "description": "",
                    "public": True,
                    "allowDownload": False,
                },
            },
            {
                "_id": retiring_id,
                "oid": org.id,
                "kind": "ebook",
                "format": "pdf",
                "filename": f"{org.id}/media/{retiring_id.hex}",
                "size": len(b_retire),
                "hash": hashlib.sha256(b_retire).hexdigest(),
                "storage": {"name": "default", "custom": False},
                "retiring": True,
            },
        ]
    )

    report = await sync_snapshot(
        mdb,
        org_ops,
        store,
        audit,
        org=org,
        kind="calibre",
        source=snap,
        source_id="src-1",
    )
    assert report.counts["create"] == 1
    assert report.counts["conflict"] == 4
    reasons = {c.reason for c in report.conflicts}
    assert reasons == {
        "manual_upload_conflict",
        "other_source_conflict",
        "active_source_key_conflict",
        "retiring_media",
    }

    # Manual upload and other-source records are completely untouched even with withdraw_missing=True.
    manual_doc = await mdb[MEDIA_FILES].find_one({"_id": manual_id})
    assert "sync" not in manual_doc
    assert manual_doc["publication"]["title"] == "Keep Manual Title"
    assert manual_doc["publication"]["public"] is True

    other_doc = await mdb[MEDIA_FILES].find_one({"_id": other_id})
    assert other_doc["sync"]["sourceId"] == "other-source"
    assert other_doc["sync"]["status"] == "active"
    assert other_doc["publication"]["public"] is True

    # The unreferenced key c/original.pdf was withdrawn without stealing ownership to c/renamed.pdf.
    active_doc = await mdb[MEDIA_FILES].find_one({"_id": active_id})
    assert active_doc["sync"]["sourceKey"] == "c/original.pdf"
    assert active_doc["sync"]["status"] == "withdrawn"

    retiring_doc = await mdb[MEDIA_FILES].find_one({"_id": retiring_id})
    assert retiring_doc["retiring"] is True
    assert "sync" not in retiring_doc


async def test_readonly_quota_and_preflight_rejections(
    sync_env, tmp_path, monkeypatch
) -> None:
    mdb, org_ops, store, audit, org = sync_env
    snap = tmp_path / "snap"
    (snap / "Book (1)").mkdir(parents=True)
    pdf = snap / "Book (1)" / "book.pdf"
    pdf.write_bytes(PDF_A)
    _create_calibre_db(snap, [("Book", "Book (1)", "book", "pdf", ["Alice"])])

    org.readOnly = True
    with pytest.raises(MediaSyncError, match="org_read_only"):
        await sync_snapshot(
            mdb, org_ops, store, audit, org=org, kind="calibre", source=snap
        )
    org.readOnly = False

    # Quota exceeded in dry-run reports quota_exceeded without writes; live raises upfront.
    await mdb["organizations"].update_one(
        {"_id": org.id}, {"$set": {"quotas.storageQuota": len(PDF_A)}}
    )
    dry_quota = await sync_snapshot(
        mdb, org_ops, store, audit, org=org, kind="calibre", source=snap, dry_run=True
    )
    assert dry_quota.quota_exceeded is True
    with pytest.raises(MediaSyncError, match="storage_quota_reached"):
        await sync_snapshot(
            mdb, org_ops, store, audit, org=org, kind="calibre", source=snap
        )
    assert await mdb[MEDIA_FILES].count_documents({}) == 0

    # Clear quota and verify rollback on failed/cancelled ingest vs ingest_uncertain.
    await mdb["organizations"].update_one(
        {"_id": org.id}, {"$set": {"quotas.storageQuota": 0}}
    )
    monkeypatch.setattr(
        MediaStorage,
        "ingest",
        AsyncMock(side_effect=MediaStorageError("storage_full")),
    )
    with pytest.raises(MediaSyncError, match="storage_full"):
        await sync_snapshot(
            mdb, org_ops, store, audit, org=org, kind="calibre", source=snap
        )
    assert (await mdb["organizations"].find_one({"_id": org.id}))["bytesStored"] == 0

    monkeypatch.setattr(
        MediaStorage, "ingest", AsyncMock(side_effect=MediaIngestCancelled())
    )
    with pytest.raises(asyncio.CancelledError):
        await sync_snapshot(
            mdb, org_ops, store, audit, org=org, kind="calibre", source=snap
        )
    assert (await mdb["organizations"].find_one({"_id": org.id}))["bytesStored"] == 0

    monkeypatch.setattr(
        MediaStorage,
        "ingest",
        AsyncMock(side_effect=MediaStorageError("ingest_uncertain")),
    )
    with pytest.raises(MediaSyncError, match="ingest_uncertain"):
        await sync_snapshot(
            mdb, org_ops, store, audit, org=org, kind="calibre", source=snap
        )
    assert (await mdb["organizations"].find_one({"_id": org.id}))["bytesStored"] == len(
        PDF_A
    )

    # Bad magic header fails in preflight before DB/S3 writes.
    pdf.write_bytes(b"<html>not a pdf</html>")
    with pytest.raises(MediaSyncError, match="invalid_media"):
        await sync_snapshot(
            mdb, org_ops, store, audit, org=org, kind="calibre", source=snap
        )

    # Empty file fails in preflight.
    pdf.write_bytes(b"")
    with pytest.raises(MediaSyncError, match="empty_media_file"):
        await sync_snapshot(
            mdb, org_ops, store, audit, org=org, kind="calibre", source=snap
        )

    # Exceeding maxUploadBytes fails in preflight.
    pdf.write_bytes(PDF_A)
    with pytest.raises(MediaSyncError, match="media_too_large"):
        await sync_snapshot(
            mdb,
            org_ops,
            store,
            audit,
            org=org,
            kind="calibre",
            source=snap,
            max_upload_bytes=5,
        )

    # Duplicate content in same snapshot fails deterministically in preflight.
    (snap / "Book (2)").mkdir(parents=True)
    (snap / "Book (2)" / "dup.pdf").write_bytes(PDF_A)
    _create_calibre_db(
        snap,
        [
            ("Book 1", "Book (1)", "book", "pdf", ["Alice"]),
            ("Book 2", "Book (2)", "dup", "pdf", ["Alice"]),
        ],
    )
    with pytest.raises(MediaSyncError, match="duplicate_snapshot_content"):
        await sync_snapshot(
            mdb, org_ops, store, audit, org=org, kind="calibre", source=snap
        )


async def test_cli_standalone_bootstrap_and_json_output(
    sync_env, tmp_path, monkeypatch, capsys
) -> None:
    mdb, _, _, _, org = sync_env
    snap = tmp_path / "cli-abs"
    (snap / "track").mkdir(parents=True)
    (snap / "track" / "book.mp3").write_bytes(MP3_A)
    (snap / "track" / "metadata.json").write_text(
        json.dumps({"title": "CLI Audio", "authors": ["Narrator"]}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "btrixcloud.sd.media_sync.init_db",
        lambda: (type("Client", (), {"close": lambda self: None})(), mdb),
    )
    # Fail immediately if k8s CrawlManager were ever imported/instantiated.
    monkeypatch.setattr(
        "btrixcloud.crawlmanager.CrawlManager",
        lambda *a, **kw: pytest.fail("k8s CrawlManager must not be called"),
    )
    monkeypatch.setenv("DEPLOY_MODE", "docker")
    monkeypatch.delenv("STORAGES_JSON", raising=False)

    rc = await run_cli(
        [
            "--org",
            org.slug,
            "--kind",
            "audiobookshelf",
            "--source",
            str(snap),
            "--source-id",
            "cli-abs-1",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["source_id"] == "cli-abs-1"
    assert payload["counts"]["create"] == 1

    rc_live = await run_cli(
        [
            "--org",
            str(org.id),
            "--kind",
            "audiobookshelf",
            "--source",
            str(snap),
            "--source-id",
            "cli-abs-1",
            "--no-withdraw-missing",
            "--json",
        ]
    )
    assert rc_live == 0
    live_payload = json.loads(capsys.readouterr().out)
    assert live_payload["dry_run"] is False
    assert live_payload["withdraw_missing"] is False
    assert live_payload["counts"]["create"] == 1
    doc = await mdb[MEDIA_FILES].find_one({"oid": org.id})
    assert doc is not None and doc["publication"]["public"] is False


async def test_cli_module_help_runs_without_k8s() -> None:
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "btrixcloud.sd.media_sync", "--help"],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "DEPLOY_MODE": "docker"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--withdraw-missing" in proc.stdout


@pytest.mark.asyncio
async def test_empty_snapshot_does_not_withdraw_the_whole_source(sync_env, tmp_path):
    mdb, org_ops, store, audit, org = sync_env
    active_id = uuid4()
    await mdb[MEDIA_FILES].insert_one(
        {
            "_id": active_id,
            "oid": org.id,
            "kind": "audiobook",
            "format": "m4b",
            "filename": f"{org.id}/media/{active_id.hex}",
            "size": 10,
            "hash": "a" * 64,
            "storage": {"name": "default", "custom": False},
            "publication": {"title": "Kept", "public": True, "allowDownload": True},
            "sync": {
                "sourceKind": "audiobookshelf",
                "sourceId": "shelf",
                "sourceKey": "book/audio.m4b",
                "status": "active",
            },
        }
    )
    unmounted = tmp_path / "unmounted"
    unmounted.mkdir()

    async def sync(**options):
        return await sync_snapshot(
            mdb,
            org_ops,
            store,
            audit,
            org=org,
            kind="audiobookshelf",
            source=unmounted,
            source_id="shelf",
            **options,
        )

    for dry_run in (True, False):
        with pytest.raises(MediaSyncError, match="empty_snapshot"):
            await sync(dry_run=dry_run)
    assert (await sync(withdraw_missing=False)).items == []

    doc = await mdb[MEDIA_FILES].find_one({"_id": active_id})
    assert doc["sync"]["status"] == "active"
    assert doc["publication"]["public"] is True
