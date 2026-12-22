"""Non-Docker unit tests for ``sd/migrations/sd_0003_crawl_tasks.py``."""

from datetime import UTC, datetime, timezone
from uuid import uuid4

import pytest

from btrixcloud.sd.migrations import (
    ALL_MIGRATIONS,
    get_sd_version,
    run_sd_migrations,
    set_sd_version,
)
from btrixcloud.sd.migrations.sd_0002_replica_takeover import Migration as Sd0002
from btrixcloud.sd.migrations.sd_0003_crawl_tasks import Migration
from test_sd._fake_mongo import FakeDatabase


def test_registered_after_0002():
    versions = [m.version for m in ALL_MIGRATIONS]
    assert versions == sorted(versions)
    assert any(isinstance(m, Migration) for m in ALL_MIGRATIONS)
    assert Migration.version == 3
    assert Migration.version > Sd0002.version


@pytest.mark.asyncio
async def test_backfill_active_crawls_and_qa_in_k8s_mode_and_idempotent(monkeypatch):
    monkeypatch.setenv("DEPLOY_MODE", "k8s")
    mdb = FakeDatabase()
    oid, cid, pid, dcid = uuid4(), uuid4(), uuid4(), uuid4()
    started = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)

    await mdb["crawls"].insert_many(
        [
            {
                "_id": "c-active",
                "type": "crawl",
                "state": "running",
                "oid": oid,
                "cid": cid,
                "started": started,
                "browserWindows": 4,
                "profileid": pid,
                "dedupeCollId": dcid,
                "proxyId": "proxy-1",
                "sdStorage": "pool-b",
            },
            {
                "_id": "c-done-with-qa",
                "type": "crawl",
                "state": "complete",
                "oid": oid,
                "cid": cid,
                "started": started,
                "qa": {"id": "qa-active", "state": "starting", "started": started},
            },
            {
                "_id": "c-done-no-qa",
                "type": "crawl",
                "state": "complete",
                "oid": oid,
                "cid": cid,
                "started": started,
            },
        ]
    )

    await Migration().migrate_up(mdb)
    assert await mdb["sd_crawl_tasks"].count_documents({}) == 2

    crawl_task = await mdb["sd_crawl_tasks"].find_one({"crawlId": "c-active"})
    assert crawl_task is not None
    assert crawl_task["type"] == "crawl"
    assert crawl_task["executor"] == "k8s"
    assert crawl_task["state"] == "running"
    assert crawl_task["storageId"] == "pool-b"
    assert crawl_task["requirements"] == {
        "browserWindows": 4,
        "needsProfile": True,
        "dedupe": True,
        "qa": False,
        "proxy": True,
        "regions": [],
        "nodeId": None,
    }

    qa_task = await mdb["sd_crawl_tasks"].find_one({"crawlId": "qa-active"})
    assert qa_task is not None
    assert qa_task["type"] == "qa"
    assert qa_task["qaSourceCrawlId"] == "c-done-with-qa"
    assert qa_task["executor"] == "k8s"
    assert qa_task["state"] == "running"
    assert qa_task["requirements"]["qa"] is True

    # Re-run is idempotent and preserves existing task _id
    await Migration().migrate_up(mdb)
    assert await mdb["sd_crawl_tasks"].count_documents({}) == 2
    assert (await mdb["sd_crawl_tasks"].find_one({"crawlId": "c-active"}))["_id"] == (
        crawl_task["_id"]
    )


@pytest.mark.asyncio
async def test_noop_in_docker_mode(monkeypatch):
    monkeypatch.setenv("DEPLOY_MODE", "docker")
    mdb = FakeDatabase()
    await mdb["crawls"].insert_one(
        {"_id": "c-active", "type": "crawl", "state": "running", "oid": uuid4()}
    )

    await Migration().migrate_up(mdb)
    assert await mdb["sd_crawl_tasks"].count_documents({}) == 0


@pytest.mark.asyncio
async def test_runs_through_migration_framework(monkeypatch):
    monkeypatch.setenv("DEPLOY_MODE", "k8s")
    mdb = FakeDatabase()
    await set_sd_version(mdb, Sd0002.version)
    await mdb["crawls"].insert_one(
        {"_id": "c-1", "type": "crawl", "state": "waiting_capacity", "oid": uuid4()}
    )

    applied = await run_sd_migrations(mdb, migrations=ALL_MIGRATIONS)
    assert applied == [Migration.version, 4]
    assert await get_sd_version(mdb) == 4
    assert await mdb["sd_crawl_tasks"].count_documents({"crawlId": "c-1"}) == 1
