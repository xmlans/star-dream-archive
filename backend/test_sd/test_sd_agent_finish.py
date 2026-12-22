"""Interrupt and replay Agent completion with real MongoDB and no HTTP delivery."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio

from btrixcloud.crawlconfigs import CrawlConfigOps
from btrixcloud.crawls import CrawlOps
from btrixcloud.models import CrawlStats
from btrixcloud.orgs import OrgOps
from btrixcloud.sd.agent_finish import AgentFinalizer, Finish, recover_agent_finishes
from btrixcloud.sd.executors.agent import AgentExecutor
from btrixcloud.sd.nodes import NodeDoc
from btrixcloud.sd.storage_cleanup import PendingDeletes
from btrixcloud.sd.task_queue import TaskQueue, TaskQueueError
from btrixcloud.webhooks import EventWebhookOps
from test_sd.conftest import get_bytes, put_bytes

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def run(mdb):
    # Simulate recovery in a different month.
    now = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
    oid, cid, collection = uuid4(), uuid4(), uuid4()
    await mdb.organizations.insert_one({"_id": oid, "bytesStoredActiveCrawls": 42})
    await mdb.crawl_configs.insert_one({"_id": cid, "oid": oid})
    await mdb.crawls.insert_one(
        {
            "_id": "c1",
            "type": "crawl",
            "oid": oid,
            "cid": cid,
            "state": "running",
            "fileSize": 42,
            "started": now - timedelta(seconds=30),
        }
    )
    queue = TaskQueue(mdb, clock=lambda: now)
    task = await queue.enqueue(crawl_id="c1", oid=oid, cid=cid)
    executor = AgentExecutor(mdb, queue, clock=lambda: now)
    node = NodeDoc(id="n1", name="n1", created=now)
    task = await executor.dispatch(task, node, "default")
    await queue.coll.update_one(
        {"_id": task.id}, {"$set": {"state": "running", "startedAt": now, "lastSeq": 1}}
    )
    task = await queue.get_task(task.id)
    finish = Finish(
        leaseId=task.lease.id,
        state="complete",
        at=now,
        stats=CrawlStats(done=9, size=42),
    )

    orgs = OrgOps.__new__(OrgOps)
    orgs.orgs = mdb.organizations
    orgs.base_crawl_ops = SimpleNamespace(
        get_base_crawl=AsyncMock(return_value=SimpleNamespace(fileSize=42)),
        get_org_last_crawl_finished=AsyncMock(return_value=now),
    )
    orgs.get_org_by_id = AsyncMock(
        return_value=SimpleNamespace(
            id=oid,
            origin=None,
            webhookUrls=SimpleNamespace(crawlFinished=True, addedToCollection=True),
        )
    )
    workflows = CrawlConfigOps.__new__(CrawlConfigOps)
    workflows.crawl_configs = mdb.crawl_configs
    workflows.crawls = mdb.crawls
    workflows.get_running_crawl = AsyncMock(return_value=None)
    crawls = CrawlOps.__new__(CrawlOps)
    crawls.crawls = mdb.crawls
    crawls.crawl_configs = workflows
    crawls.get_crawl_out = AsyncMock(
        return_value=SimpleNamespace(resources=[], collectionIds=[collection])
    )
    hooks = EventWebhookOps(mdb, orgs)
    hooks.set_crawl_ops(crawls)
    hooks.send_notification = AsyncMock()
    crawls.event_webhook_ops = hooks
    pages, colls = AsyncMock(), AsyncMock()
    ctx = SimpleNamespace(
        mdb=mdb, crawl_ops=crawls, org_ops=orgs, page_ops=pages, coll_ops=colls
    )
    worker = AgentFinalizer(queue, crawls, orgs, workflows, pages, colls, hooks)
    return SimpleNamespace(
        ctx=ctx,
        task=task,
        finish=finish,
        worker=worker,
        queue=queue,
        hooks=hooks,
        orgs=orgs,
        mdb=mdb,
        workflows=workflows,
    )


async def assert_completed_once(r):
    task = await r.queue.get_task(r.task.id)
    assert (
        task.state == "done" and task.finishedAt == r.finish.at and task.lease is None
    )
    assert [entry.state for entry in task.history].count("done") == 1
    assert not (await r.queue.coll.find_one({"_id": task.id})).get("finish")
    crawl = await r.mdb.crawls.find_one({"_id": "c1"})
    assert crawl["state"] == "complete" and crawl["finished"] == r.finish.at
    assert crawl["stats"]["done"] == 9
    org = await r.mdb.organizations.find_one({"_id": task.oid})
    assert org["usage"] == {"2026-11": 30}
    assert (
        org["bytesStoredActiveCrawls"] == 0 and org["bytesStoredFinishedCrawls"] == 42
    )
    workflow = await r.mdb.crawl_configs.find_one({"_id": task.cid})
    assert workflow["crawlCount"] == workflow["crawlSuccessfulCount"] == 1
    assert workflow["totalSize"] == 42
    assert not org.get("sdAgentFinish") and not workflow.get("sdAgentFinish")
    assert await r.mdb.webhooks.count_documents({}) == 2
    assert r.hooks.send_notification.await_count == 2


async def test_concurrent_claim_and_recovery(run):
    r = run
    first, second = await asyncio.gather(
        *(r.worker.stage(r.task, r.finish, seq=2) for _ in range(2))
    )
    assert first != second
    task = await r.queue.get_task(r.task.id)
    assert task.state == "finishing" and task.lastSeq == 2 and task.lease is None
    assert not await r.queue.mark_task_terminal("c1", "failed")
    with pytest.raises(TaskQueueError):
        await r.queue.cancel_task(task.id)
    assert not await r.worker.resume(task.id, uuid4())
    await asyncio.gather(*(recover_agent_finishes(r.ctx) for _ in range(3)))
    await assert_completed_once(r)


@pytest.mark.parametrize(
    "step", ["crawl", "usage", "workflow", "bytes", "notification", "cleanup"]
)
async def test_interrupted_postprocessing_recovered_by_fresh_worker(
    run, step, monkeypatch
):
    r = run
    assert await r.worker.stage(r.task, r.finish, seq=2)
    obj, name = {
        "crawl": (r.worker, "_counters"),
        "usage": (r.orgs, "inc_org_time_stats"),
        "workflow": (r.workflows, "stats_recompute_last"),
        "bytes": (r.orgs, "update_org_bytes_stored_finished_crawl"),
        "notification": (r.hooks, "create_crawl_finished_notification"),
        "cleanup": (r.worker, "_counters"),
    }[step]
    original = getattr(obj, name)

    async def interrupt(*args, **kwargs):
        if step == "crawl":
            raise asyncio.CancelledError()
        value = await original(*args, **kwargs)
        if step != "cleanup" or not kwargs["reserve"]:
            raise asyncio.CancelledError()
        return value

    with monkeypatch.context() as mp:
        mp.setattr(obj, name, interrupt)
        with pytest.raises(asyncio.CancelledError):
            await r.worker.resume(r.task.id, r.finish.id)
    assert (await r.queue.get_task(r.task.id)).state == "finishing"
    await recover_agent_finishes(r.ctx)
    await recover_agent_finishes(r.ctx)
    await assert_completed_once(r)
    # A delayed writer cannot re-apply increments after marker cleanup.
    await r.orgs.inc_org_time_stats(r.task.oid, 30, completion_id=r.finish.id)
    await r.workflows.stats_recompute_last(r.task.cid, 42, completion_id=r.finish.id)
    await assert_completed_once(r)


async def test_renewal_wins_before_expired_sweep_stages_failure(run):
    r = run
    await r.queue.coll.update_one({"_id": r.task.id}, {"$inc": {"lastSeq": 1}})
    assert not await r.worker.stage(r.task, r.finish, seq=2)
    assert not await r.worker.stage(r.task, r.finish)
    assert (await r.queue.get_task(r.task.id)).state == "running"
    assert await r.mdb.webhooks.count_documents({}) == 0


@pytest.mark.parametrize("interruption", ["before_claim", "unknown_delivery"])
async def test_webhook_recovery_only_retries_unclaimed_notifications(
    run, interruption, monkeypatch
):
    r = run
    assert await r.worker.stage(r.task, r.finish, seq=2)
    with monkeypatch.context() as mp:
        if interruption == "before_claim":
            update = r.hooks.webhooks.update_one

            async def interrupt_after_insert(*args, **kwargs):
                await update(*args, **kwargs)
                raise asyncio.CancelledError()

            mp.setattr(r.hooks.webhooks, "update_one", interrupt_after_insert)
        else:
            mp.setattr(
                r.hooks.send_notification, "side_effect", asyncio.CancelledError()
            )
        with pytest.raises(asyncio.CancelledError):
            await r.worker.resume(r.task.id, r.finish.id)
    record = await r.mdb.webhooks.find_one({"_id": r.finish.id})
    assert bool(record.get("sdPending")) == (interruption == "before_claim")
    await recover_agent_finishes(r.ctx)
    await assert_completed_once(r)
    assert [
        call.args[1].id for call in r.hooks.send_notification.await_args_list
    ].count(r.finish.id) == 1


@pytest.mark.parametrize("state", ["failed", "canceled"])
async def test_failed_file_cleanup_survives_interrupted_accounting(
    run, sd_ops, s3_bucket, monkeypatch, state
):
    r = run
    await sd_ops.registry.refresh()
    name = f"{r.task.oid}/partial.wacz"
    await put_bytes(s3_bucket, name, b"x" * 42)
    await sd_ops.registry.inc_used("default", 42, 1)
    await r.mdb.organizations.update_one(
        {"_id": r.task.oid}, {"$set": {"bytesStored": 42, "bytesStoredCrawls": 42}}
    )
    file = {"storage": {"name": "default"}, "filename": name, "size": 42}
    await r.mdb.crawls.update_one(
        {"_id": "c1"}, {"$set": {"files": [file], "fileCount": 1}}
    )
    r.finish.state = state
    assert await r.worker.stage(r.task, r.finish, seq=2)
    original = r.worker._failed_files

    async def interrupt(*args):
        await original(*args)
        raise asyncio.CancelledError()

    with monkeypatch.context() as mp:
        mp.setattr(r.worker, "_failed_files", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await r.worker.resume(r.task.id, r.finish.id)
    assert (await r.mdb.crawls.find_one({"_id": "c1"}))["sdFailedFiles"] == [file]
    # A cleanup retry may already own this key. Replaying the completion must
    # not shorten its grace period or reset its revision and attempt counter.
    await r.mdb.sd_pending_deletes.update_one(
        {"filename": name},
        {"$set": {"notBefore": r.finish.at + timedelta(minutes=45), "attempts": 1}},
    )
    before_retry = await r.mdb.sd_pending_deletes.find_one({"filename": name})
    await recover_agent_finishes(r.ctx)
    assert await r.mdb.sd_pending_deletes.find_one({"filename": name}) == before_retry
    doc = await r.mdb.crawls.find_one({"_id": "c1"})
    assert (
        doc["state"] == state and not doc.get("files") and not doc.get("sdFailedFiles")
    )
    assert (await r.queue.get_task(r.task.id)).state == state
    org = await r.mdb.organizations.find_one({"_id": r.task.oid})
    assert (
        org["bytesStored"]
        == org["bytesStoredActiveCrawls"]
        == org["bytesStoredCrawls"]
        == 0
    )
    assert not org.get("usage")
    assert await r.mdb.sd_pending_deletes.count_documents({"filename": name}) == 1
    bucket = await sd_ops.registry.coll.find_one({"_id": "default"})
    assert bucket["usedBytes"] == bucket["objectCount"] == 0
    pending = PendingDeletes(r.mdb, clock=lambda: r.finish.at)
    assert (await pending.process_due(sd_ops.registry)).deleted == 0
    assert await get_bytes(s3_bucket, name) == b"x" * 42
    pending.clock = lambda: r.finish.at + timedelta(hours=1)
    assert (await pending.process_due(sd_ops.registry)).deleted == 1
    assert await get_bytes(s3_bucket, name) is None


async def test_other_generation_never_mutated(run):
    r = run
    assert await r.worker.stage(r.task, r.finish, seq=2)
    await r.mdb.crawls.update_one({"_id": "c1"}, {"$set": {"sdLeaseId": uuid4()}})
    with pytest.raises(RuntimeError, match="no longer belongs"):
        await r.worker.resume(r.task.id, r.finish.id)
    assert (await r.mdb.crawls.find_one({"_id": "c1"}))["state"] == "running"
    assert not (await r.mdb.organizations.find_one({})).get("usage")
    assert await r.mdb.webhooks.count_documents({}) == 0
