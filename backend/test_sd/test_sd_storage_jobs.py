import asyncio
import base64
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from btrixcloud.sd.file_catalog import FileRef
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.secrets import SecretBox
from btrixcloud.sd.storage_admin import StorageAdmin
from btrixcloud.sd.storage_jobs import (
    QUICK_CHECK_STATE,
    check_storage_health,
    recount_storage_usage,
    reencrypt_secrets,
    run_pending_deletes,
    schedule_quick_checks,
    storage_jobs,
)
from btrixcloud.sd.storage_models import StorageStatus
from btrixcloud.sd.worker_jobs import WorkerContext, load_state, save_state
from btrixcloud.utils import dt_now
from test_sd.conftest import get_bytes, put_bytes, register_bucket
from test_sd.test_sd_storage_health import SeqProbe

NOW = datetime(2026, 12, 16, 10, 30, tzinfo=UTC)
FIRE = datetime(2026, 12, 13, 3, tzinfo=UTC)


@pytest.fixture
def ctx(sd_ops):
    return WorkerContext(sd_ops.registry.mdb, sd_ops, None, None, None)


def test_job_table():
    jobs = storage_jobs()
    assert [(j.name, j.interval_seconds, j.timeout_seconds) for j in jobs] == [
        ("storage-health", 60, 300),
        ("storage-usage-recount", 86400, None),
        ("storage-replication", 60, None),
        ("storage-ops", 5, None),
        ("storage-quick-check-schedule", 300, None),
        ("storage-pending-deletes", 600, None),
        ("secrets-reencrypt", 21600, None),
    ]
    assert jobs[3].jitter_seconds == 1
    assert len({job.name for job in jobs}) == len(jobs)


@pytest.mark.asyncio
async def test_quick_check_first_run_only_records(ctx):
    assert await schedule_quick_checks(ctx, now=NOW) == []
    assert await load_state(ctx.mdb, QUICK_CHECK_STATE) == {"lastFire": FIRE}
    assert await ctx.mdb["sd_storage_ops"].count_documents({}) == 0


@pytest.mark.asyncio
async def test_quick_check_fires_once_per_schedule(ctx):
    await save_state(ctx.mdb, QUICK_CHECK_STATE, {"lastFire": FIRE - timedelta(days=7)})
    ids = await schedule_quick_checks(ctx, now=NOW)
    assert len(ids) == 1
    doc = await ctx.mdb["sd_storage_ops"].find_one({"_id": ids[0]})
    assert (doc["type"], doc["kind"], doc["source"], doc["trigger"]) == (
        "verify",
        "quick",
        "default",
        "schedule",
    )
    assert await schedule_quick_checks(ctx, now=NOW) == []
    assert await ctx.mdb["sd_storage_ops"].count_documents({}) == 1


@pytest.mark.asyncio
async def test_quick_check_parallel_rounds_and_replay_after_completion(ctx):
    await create_sd_indexes(ctx.mdb)
    previous = {"lastFire": FIRE - timedelta(days=7)}
    await save_state(ctx.mdb, QUICK_CHECK_STATE, previous)
    results = await asyncio.gather(
        *(schedule_quick_checks(ctx, now=NOW) for _ in range(3))
    )
    assert sum(map(len, results)) == 1
    ops = ctx.mdb["sd_storage_ops"]
    await ops.update_one(
        {}, {"$set": {"state": "complete"}, "$unset": {"activeKey": ""}}
    )
    # Simulate a crash after enqueuing but before saving the cursor.
    await save_state(ctx.mdb, QUICK_CHECK_STATE, previous)
    assert await schedule_quick_checks(ctx, now=NOW) == []
    assert await ops.count_documents({}) == 1
    assert len(await schedule_quick_checks(ctx, now=NOW + timedelta(days=7))) == 1


@pytest.mark.asyncio
async def test_quick_check_invalid_cron(ctx):
    await ctx.storage_ops.sd_settings.update_system(
        {"storage": {"quickCheckCron": "nope"}}
    )
    assert await schedule_quick_checks(ctx, now=NOW) == []
    assert await load_state(ctx.mdb, QUICK_CHECK_STATE) == {}


@pytest.mark.asyncio
async def test_health_job_checks_due_buckets(ctx, s3_bucket_factory):
    probe = SeqProbe(True)
    registry = ctx.storage_ops.registry
    admin = StorageAdmin(registry, ctx.storage_ops.sd_settings, probe=probe)
    await register_bucket(
        registry, "off", await s3_bucket_factory(), status=StorageStatus.DISABLED
    )
    now = dt_now()
    assert await check_storage_health(ctx, admin=admin, now=now) == 1
    assert len(probe.calls) == 1
    assert await check_storage_health(ctx, admin=admin, now=now) == 0
    checked = (await registry.get("default")).healthLog[-1].at
    assert (
        await check_storage_health(ctx, admin=admin, now=checked + timedelta(minutes=5))
        == 1
    )


@pytest.mark.asyncio
async def test_recount_job_fixes_drift(ctx):
    registry = ctx.storage_ops.registry
    drift = {"usedBytes": 999, "objectCount": 999, "replicaBytes": 999}
    await registry.coll.update_one({"_id": "default"}, {"$set": drift})
    await recount_storage_usage(ctx)
    doc = await registry.coll.find_one({"_id": "default"})
    assert all(doc[field] == 0 for field in drift)


@pytest.mark.asyncio
async def test_reencrypt_job(ctx):
    assert await reencrypt_secrets(ctx) is None
    old = base64.b64decode(os.environ["SD_SECRETS_KEY"])
    ctx.storage_ops.registry.box = SecretBox(os.urandom(32), previous=old)
    result = await reencrypt_secrets(ctx)
    assert (result.rewritten, result.failed, result.skipped) == (1, 0, 0)


@pytest.mark.asyncio
async def test_pending_deletes_job_runs_both(ctx, s3_bucket):
    await put_bytes(s3_bucket, "o/x.txt", b"x")
    past = dt_now() - timedelta(seconds=1)
    await ctx.storage_ops.pending_deletes.schedule(
        "default",
        "o/x.txt",
        ref=FileRef("crawls", "missing", "files"),
        not_before=past,
        reason="migrated",
    )
    await ctx.mdb["sd_org_cleanups"].insert_one(
        {"_id": uuid4(), "notBefore": past, "done": []}
    )
    await run_pending_deletes(ctx)
    assert await get_bytes(s3_bucket, "o/x.txt") is None
    for name in ("sd_pending_deletes", "sd_org_cleanups"):
        assert await ctx.mdb[name].count_documents({}) == 0
