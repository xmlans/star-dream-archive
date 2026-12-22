"""Bucket choice and task enqueue/dispatch across write paths.

Covers M2's CronJobOperator -> sd_crawl_tasks enqueue + K8sExecutor dispatch,
plus profile usage, profile lookup, and multiwacz split bucket retention.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from btrixcloud.models import ProfileFile, StorageRef
from btrixcloud.operator.cronjobs import CronJobOperator
from btrixcloud.operator.models import CJS, JOB, MCDecoratorSyncData
from btrixcloud.profiles import ProfileOps, profile_usage_deltas
from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.executors.k8s import K8sExecutor
from btrixcloud.sd.storage_select import StorageSelectionError
from btrixcloud.sd.task_queue import TaskQueue
from test_sd._fake_mongo import FakeDatabase

CRAWL_ID = "sched-crawl-1"


def make_cron_operator(
    *,
    mdb=None,
    profile_id=None,
    profile_storage=None,
    require_writable_exc=None,
    actual_state=None,
    finished=None,
):
    """CronJobOperator whose collaborators are lightweight mocks/fakes."""
    fake_mdb = mdb or FakeDatabase()
    org = SimpleNamespace(
        id=uuid4(), slug="org-slug", readOnly=False, storage=StorageRef("default")
    )
    user = SimpleNamespace(id=uuid4())
    crawlconfig = SimpleNamespace(
        id=uuid4(),
        oid=org.id,
        modifiedBy=user.id,
        lastStartedBy=user.id,
        createdBy=user.id,
        proxyId=None,
        profileid=profile_id,
        crawlerChannel="default",
        browserWindows=1,
        crawlTimeout=0,
        maxCrawlSize=0,
        dedupeCollId=None,
        crawlFilenameTemplate="@ts-@hostsuffix.wacz",
        config=SimpleNamespace(seedFileId=None),
    )
    registry = SimpleNamespace(
        mdb=fake_mdb,
        audit=AuditLog(fake_mdb),
        is_loaded=MagicMock(return_value=True),
        require_writable=AsyncMock(side_effect=require_writable_exc),
    )
    storage_ops = SimpleNamespace(
        registry=registry,
        record_crawl_storage=AsyncMock(),
        ensure_storage_secret=AsyncMock(),
    )
    crawl_config_ops = SimpleNamespace(
        user_manager=SimpleNamespace(get_by_id=AsyncMock(return_value=user)),
        get_crawl_config=AsyncMock(return_value=crawlconfig),
        get_warc_prefix=MagicMock(return_value="prefix"),
        get_crawler_proxy=MagicMock(return_value=None),
        add_new_crawl=AsyncMock(),
        storage_ops=storage_ops,
        profiles=SimpleNamespace(
            get_profile_storage=AsyncMock(return_value=profile_storage),
            get_profile_filename_proxy_channel=AsyncMock(
                return_value=("oid/profiles/p.tar.gz", None, None)
            ),
        ),
        default_filename_template="@ts-@hostsuffix.wacz",
        is_single_page=MagicMock(return_value=False),
    )
    k8s = SimpleNamespace(
        new_crawl_job_yaml=MagicMock(return_value=(CRAWL_ID, "kind: CrawlJob\n")),
        unsuspend_k8s_job_if_exists=AsyncMock(),
        delete_job=AsyncMock(),
    )
    org_ops = SimpleNamespace(get_org_by_id=AsyncMock(return_value=org))
    user_ops = SimpleNamespace(get_by_id=AsyncMock(return_value=user))
    crawl_ops = SimpleNamespace(
        get_crawl_state=AsyncMock(return_value=(actual_state, finished)),
        get_crawl_raw=AsyncMock(return_value={"userid": str(user.id), "manual": False}),
    )
    operator = CronJobOperator(
        k8s,
        crawl_config_ops,
        crawl_ops,
        org_ops,
        user_ops,
        storage_ops,
        None,
        None,
        None,
        None,
        None,
    )
    return operator, crawlconfig, org, fake_mdb


async def run_sync(operator, crawlconfig, owner_uid=None):
    sync_data = MCDecoratorSyncData(
        object={
            "metadata": {
                "name": CRAWL_ID,
                "creationTimestamp": "2026-12-18T00:00:00Z",
                "ownerReferences": [{"kind": "CronJob"}],
                "labels": {
                    "btrix.crawlconfig": str(crawlconfig.id),
                    "btrix.org": str(crawlconfig.oid),
                    "btrix.userid": str(owner_uid or crawlconfig.modifiedBy),
                },
                "annotations": {},
            },
            "status": {},
        },
        controller={},
        attachments={CJS: {}},
        related={JOB: {}, CJS: {}},
    )
    return await operator.sync_cronjob_crawl(sync_data)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["storage_full", "storage_unavailable"])
async def test_scheduled_crawl_skipped_without_writable_profile_storage(code):
    profile_id = uuid4()
    profile_ref = StorageRef("profiles-bucket")
    operator, crawlconfig, _, mdb = make_cron_operator(
        profile_id=profile_id,
        profile_storage=profile_ref,
        require_writable_exc=StorageSelectionError(code),
    )
    resp = await run_sync(operator, crawlconfig)

    # finished response: job marked complete so the CronJob cleans it up
    assert resp.attachments == []
    assert resp.status and resp.status["succeeded"] == 1
    assert resp.resyncAfterSeconds is None
    operator.crawl_config_ops.add_new_crawl.assert_not_awaited()
    assert await mdb["sd_crawl_tasks"].count_documents({}) == 0
    operator.k8s.new_crawl_job_yaml.assert_not_called()


@pytest.mark.asyncio
async def test_new_scheduled_crawl_enqueues_task_without_selecting_bucket():
    operator, crawlconfig, org, mdb = make_cron_operator()
    resp = await run_sync(operator, crawlconfig)

    ops = operator.crawl_config_ops
    ops.add_new_crawl.assert_awaited_once()
    assert ops.add_new_crawl.call_args.kwargs["manual"] is False
    ops.storage_ops.record_crawl_storage.assert_not_awaited()
    ops.storage_ops.ensure_storage_secret.assert_not_awaited()
    operator.k8s.new_crawl_job_yaml.assert_not_called()
    assert resp.attachments == []
    assert resp.annotations == {"btrix.crawlState": "queued"}

    task = await TaskQueue(mdb).get_by_crawl_id(CRAWL_ID)
    assert task is not None
    assert task.state == "queued"
    assert task.oid == org.id
    assert task.cid == crawlconfig.id
    assert task.storageId is None
    assert task.executor is None


@pytest.mark.asyncio
@pytest.mark.parametrize("actual_state", ["starting", "waiting_capacity", "running"])
async def test_existing_scheduled_crawl_does_not_reenqueue_or_touch_storage(
    actual_state,
):
    # CronJob sync ticks after enqueue/agent-dispatch have no CrawlJob attachment;
    # DB actual_state must prevent duplicate enqueues or CrawlJob creation.
    operator, crawlconfig, _, mdb = make_cron_operator(actual_state=actual_state)
    resp = await run_sync(operator, crawlconfig)

    ops = operator.crawl_config_ops
    ops.add_new_crawl.assert_not_awaited()
    ops.storage_ops.record_crawl_storage.assert_not_awaited()
    assert await mdb["sd_crawl_tasks"].count_documents({}) == 0
    assert resp.attachments == []
    assert resp.annotations == {"btrix.crawlState": actual_state}


@pytest.mark.asyncio
async def test_k8s_executor_dispatch_records_bucket_and_ensures_secret():
    operator, crawlconfig, org, mdb = make_cron_operator()
    await run_sync(operator, crawlconfig)
    task = await TaskQueue(mdb).get_by_crawl_id(CRAWL_ID)
    assert task is not None

    crawl_manager = SimpleNamespace(
        has_storage_secret=AsyncMock(),
        new_crawl_job=AsyncMock(return_value=CRAWL_ID),
    )
    job_name = await K8sExecutor().dispatch(
        task,
        "pool-b",
        storage_ops=operator.storage_ops,
        crawl_manager=crawl_manager,
        crawl_config_ops=operator.crawl_config_ops,
        org_ops=operator.org_ops,
        crawl_ops=operator.crawl_ops,
    )

    assert job_name == CRAWL_ID
    operator.storage_ops.ensure_storage_secret.assert_awaited_once_with(
        StorageRef("pool-b")
    )
    operator.storage_ops.record_crawl_storage.assert_awaited_once_with(
        CRAWL_ID, StorageRef("pool-b")
    )
    crawl_manager.has_storage_secret.assert_awaited_once_with(
        StorageRef("pool-b").get_storage_secret_name(str(org.id))
    )
    crawl_manager.new_crawl_job.assert_awaited_once()
    assert crawl_manager.new_crawl_job.call_args.kwargs["storage"] == "pool-b"
    assert crawl_manager.new_crawl_job.call_args.kwargs["crawl_id"] == CRAWL_ID
    assert crawl_manager.new_crawl_job.call_args.kwargs["manual"] is False


def profile_file(storage, size):
    return ProfileFile(
        hash="h", size=size, filename="oid/profiles/p.tar.gz", storage=storage
    )


def test_profile_usage_new_profile():
    ref = StorageRef("a")
    assert profile_usage_deltas(ref, 100, None) == [(ref, 100, 1)]


def test_profile_usage_overwrite_in_same_bucket():
    ref = StorageRef("a")
    prev = profile_file(StorageRef("a"), 70)
    assert profile_usage_deltas(ref, 100, prev) == [(ref, 30, 0)]


def test_profile_usage_commit_into_another_bucket():
    new_ref, old_ref = StorageRef("b"), StorageRef("a")
    prev = profile_file(old_ref, 70)
    assert profile_usage_deltas(new_ref, 100, prev) == [
        (new_ref, 100, 1),
        (old_ref, -70, -1),
    ]


@pytest.mark.asyncio
async def test_get_profile_storage(mdb):
    profile_ops = ProfileOps(mdb, None, None, None, None)
    oid, other_oid = uuid4(), uuid4()
    with_file, without_file = uuid4(), uuid4()
    await mdb["profiles"].insert_many(
        [
            {
                "_id": with_file,
                "oid": oid,
                "resource": profile_file(StorageRef("bucket-x"), 5).model_dump(),
            },
            {"_id": without_file, "oid": oid, "resource": None},
        ]
    )
    org = SimpleNamespace(id=oid)

    assert await profile_ops.get_profile_storage(with_file, org) == StorageRef(
        "bucket-x"
    )
    assert await profile_ops.get_profile_storage(without_file, org) is None
    assert await profile_ops.get_profile_storage(uuid4(), org) is None
    assert await profile_ops.get_profile_storage(None, org) is None
    assert (
        await profile_ops.get_profile_storage(with_file, SimpleNamespace(id=other_oid))
        is None
    )


@pytest.mark.asyncio
async def test_multiwacz_split_stays_in_the_originals_bucket():
    from zipfile import ZipInfo

    from btrixcloud.models import CrawlFile
    from btrixcloud.uploads import UploadOps

    select = AsyncMock(side_effect=AssertionError("must not select a bucket"))
    ops = object.__new__(UploadOps)
    ops.storage_ops = SimpleNamespace(select_storage_ref=select)
    org = SimpleNamespace(
        id=uuid4(), quotas=SimpleNamespace(storageQuota=0), bytesStored=0
    )
    original = CrawlFile(
        filename="x/uploads/a.wacz", hash="h", size=1, storage=StorageRef("pool-b")
    )
    child = ZipInfo("child.wacz")
    child.file_size = 1 << 60  # too large: the split stops right after setup

    with pytest.raises(HTTPException) as info:
        await ops._split_multiwacz(  # pylint: disable=protected-access
            "crawl-1", org, "https://x/", [child], original
        )
    assert info.value.status_code == 400
    select.assert_not_called()
