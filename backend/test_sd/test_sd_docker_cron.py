"""Unit tests for ``run_docker_workflow_crons`` in ``btrixcloud.sd.worker_bg``."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from btrixcloud.sd.locks import LOCKS_COLLECTION
from btrixcloud.sd.storage_select import StorageSelectionError
from btrixcloud.sd.task_queue import TASKS_COLLECTION
from btrixcloud.sd.worker_bg import run_docker_workflow_crons
from btrixcloud.sd.worker_jobs import WorkerContext
from test_sd._fake_mongo import FakeDatabase


def _make_cron_ctx(
    mdb,
    *,
    orgs_by_id=None,
    users_by_id=None,
    profile_info=("profiles/p1.tar.gz", "", "default"),
    profile_storage=None,
    require_writable_err=None,
):
    orgs_by_id = orgs_by_id or {}
    users_by_id = users_by_id or {}

    async def get_org_by_id(oid):
        return orgs_by_id.get(oid)

    async def get_user_by_id(uid):
        return users_by_id.get(uid)

    user_manager = SimpleNamespace(get_by_id=AsyncMock(side_effect=get_user_by_id))
    profiles = SimpleNamespace(
        get_profile_filename_proxy_channel=AsyncMock(return_value=profile_info),
        get_profile_storage=AsyncMock(return_value=profile_storage),
    )
    crawl_config_ops = SimpleNamespace(
        user_manager=user_manager,
        profiles=profiles,
        get_crawler_proxy=MagicMock(return_value=None),
        add_new_crawl=AsyncMock(),
    )
    org_ops = SimpleNamespace(
        get_org_by_id=AsyncMock(side_effect=get_org_by_id),
        user_manager=user_manager,
        crawl_config_ops=crawl_config_ops,
    )
    registry = SimpleNamespace(
        audit=None,
        is_loaded=MagicMock(return_value=True),
        require_writable=AsyncMock(side_effect=require_writable_err),
    )
    storage_ops = SimpleNamespace(registry=registry)
    crawl_ops = SimpleNamespace(crawl_configs=crawl_config_ops)

    ctx = WorkerContext(
        mdb=mdb,
        storage_ops=storage_ops,
        org_ops=org_ops,
        coll_ops=SimpleNamespace(),
        crawl_ops=crawl_ops,
        user_manager=user_manager,
    )
    return ctx, crawl_config_ops


def _workflow_doc(
    *,
    cid=None,
    oid=None,
    uid=None,
    schedule="0 12 * * *",
    inactive=False,
    browser_windows=2,
    profileid=None,
    dedupe_coll_id=None,
):
    return {
        "_id": cid or uuid4(),
        "oid": oid or uuid4(),
        "modifiedBy": uid,
        "schedule": schedule,
        "inactive": inactive,
        "browserWindows": browser_windows,
        "profileid": profileid,
        "dedupeCollId": dedupe_coll_id,
    }


@pytest.mark.asyncio
async def test_run_docker_workflow_crons_dedupes_concurrent_ticks_via_sd_locks():
    mdb = FakeDatabase()
    oid, uid, cid, dedupe_id = uuid4(), uuid4(), uuid4(), uuid4()
    org = SimpleNamespace(id=oid, readOnly=False)
    user = SimpleNamespace(id=uid, name="Alice")
    ctx, cc_ops = _make_cron_ctx(mdb, orgs_by_id={oid: org}, users_by_id={uid: user})

    await mdb["crawl_configs"].insert_one(
        _workflow_doc(
            cid=cid,
            oid=oid,
            uid=uid,
            schedule="30 10 * * *",
            browser_windows=4,
            dedupe_coll_id=dedupe_id,
        )
    )

    now = datetime(2026, 12, 20, 10, 30, 45, tzinfo=UTC)
    results = await asyncio.gather(
        run_docker_workflow_crons(ctx, now=now),
        run_docker_workflow_crons(ctx, now=now),
    )
    assert sum(results) == 1

    expected_crawl_id = f"sched-20261220103000-{str(cid)[:12]}"
    cc_ops.add_new_crawl.assert_awaited_once()
    assert cc_ops.add_new_crawl.await_args.args[0] == expected_crawl_id
    assert cc_ops.add_new_crawl.await_args.kwargs["manual"] is False

    lock_id = f"cron:{cid}:20261220T1030Z"
    assert await mdb[LOCKS_COLLECTION].find_one({"_id": lock_id}) is not None

    assert await mdb[TASKS_COLLECTION].count_documents({}) == 1
    task = await mdb[TASKS_COLLECTION].find_one({"crawlId": expected_crawl_id})
    assert task is not None
    assert task["oid"] == oid
    assert task["cid"] == cid
    assert task["type"] == "crawl"
    assert task["state"] == "queued"
    assert task["requirements"]["browserWindows"] == 4
    assert task["requirements"]["dedupe"] is True
    assert task["requirements"]["needsProfile"] is False
    assert task["requirements"]["qa"] is False
    assert task["requirements"]["proxy"] is False


@pytest.mark.asyncio
async def test_run_docker_workflow_crons_skips_inactive_readonly_and_stale():
    mdb = FakeDatabase()
    oid_active, oid_ro, uid = uuid4(), uuid4(), uuid4()
    org_active = SimpleNamespace(id=oid_active, readOnly=False)
    org_ro = SimpleNamespace(id=oid_ro, readOnly=True)
    user = SimpleNamespace(id=uid, name="Bob")
    ctx, cc_ops = _make_cron_ctx(
        mdb,
        orgs_by_id={oid_active: org_active, oid_ro: org_ro},
        users_by_id={uid: user},
    )

    now = datetime(2026, 12, 20, 12, 1, 0, tzinfo=UTC)
    await mdb["crawl_configs"].insert_many(
        [
            # Inactive workflow
            _workflow_doc(
                oid=oid_active, uid=uid, schedule="0 12 * * *", inactive=True
            ),
            # Read-only org
            _workflow_doc(oid=oid_ro, uid=uid, schedule="0 12 * * *", inactive=False),
            # Stale (fired 15 minutes ago, outside 120s window)
            _workflow_doc(
                oid=oid_active, uid=uid, schedule="45 11 * * *", inactive=False
            ),
            # Missing org
            _workflow_doc(oid=uuid4(), uid=uid, schedule="0 12 * * *", inactive=False),
            # Missing user
            _workflow_doc(
                oid=oid_active, uid=uuid4(), schedule="0 12 * * *", inactive=False
            ),
        ]
    )

    triggered = await run_docker_workflow_crons(ctx, now=now)
    assert triggered == 0
    cc_ops.add_new_crawl.assert_not_awaited()
    assert await mdb[TASKS_COLLECTION].count_documents({}) == 0


@pytest.mark.asyncio
async def test_run_docker_workflow_crons_logs_and_skips_invalid_schedule_without_crashing(
    monkeypatch,
):
    mdb = FakeDatabase()
    oid, uid, cid_valid = uuid4(), uuid4(), uuid4()
    org = SimpleNamespace(id=oid, readOnly=False)
    user = SimpleNamespace(id=uid, name="Carol")
    ctx, cc_ops = _make_cron_ctx(mdb, orgs_by_id={oid: org}, users_by_id={uid: user})

    warn_mock = MagicMock()
    monkeypatch.setattr("btrixcloud.sd.worker_bg.logger.warning", warn_mock)

    await mdb["crawl_configs"].insert_many(
        [
            _workflow_doc(oid=oid, uid=uid, schedule="* * * * FUNDAY"),
            _workflow_doc(cid=cid_valid, oid=oid, uid=uid, schedule="@hourly"),
        ]
    )

    now = datetime(2026, 12, 20, 15, 0, 30, tzinfo=UTC)
    triggered = await run_docker_workflow_crons(ctx, now=now)
    assert triggered == 1
    assert cc_ops.add_new_crawl.await_count == 1
    assert await mdb[TASKS_COLLECTION].count_documents({}) == 1
    warn_mock.assert_any_call(
        "docker_cron_invalid_schedule",
        cid=str(
            (await mdb["crawl_configs"].find_one({"schedule": "* * * * FUNDAY"}))["_id"]
        ),
        schedule="* * * * FUNDAY",
    )


@pytest.mark.asyncio
async def test_run_docker_workflow_crons_skips_unwritable_profile_storage():
    mdb = FakeDatabase()
    oid, uid, pid = uuid4(), uuid4(), uuid4()
    org = SimpleNamespace(id=oid, readOnly=False)
    user = SimpleNamespace(id=uid, name="Dan")
    ctx, cc_ops = _make_cron_ctx(
        mdb,
        orgs_by_id={oid: org},
        users_by_id={uid: user},
        profile_info=("profiles/p1.tar.gz", "", "default"),
        profile_storage=SimpleNamespace(name="pool-readonly", custom=False),
        require_writable_err=StorageSelectionError("storage_readonly"),
    )

    await mdb["crawl_configs"].insert_one(
        _workflow_doc(oid=oid, uid=uid, schedule="0 * * * *", profileid=pid)
    )

    now = datetime(2026, 12, 20, 15, 0, 10, tzinfo=UTC)
    triggered = await run_docker_workflow_crons(ctx, now=now)
    assert triggered == 0
    cc_ops.add_new_crawl.assert_not_awaited()
    assert await mdb[TASKS_COLLECTION].count_documents({}) == 0
