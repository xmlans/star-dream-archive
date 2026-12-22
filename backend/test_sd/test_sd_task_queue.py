"""Non-Docker unit tests for ``sd/task_queue.py``."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.task_queue import (
    TaskLease,
    TaskQueue,
    TaskQueueError,
    TaskRequirements,
)
from test_sd._fake_mongo import FakeDatabase


def _make_queue(start: datetime | None = None):
    now = [start or datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)]
    mdb = FakeDatabase()
    audit = AuditLog(mdb)
    queue = TaskQueue(mdb, audit, clock=lambda: now[0])
    return queue, mdb, now


@pytest.mark.asyncio
async def test_enqueue_idempotent_on_crawl_id():
    queue, mdb, _ = _make_queue()
    oid, cid = uuid4(), uuid4()

    first = await queue.enqueue(
        crawl_id="crawl-1",
        oid=oid,
        cid=cid,
        priority=5,
        requirements=TaskRequirements(browserWindows=2, dedupe=True),
    )
    second = await queue.enqueue(
        crawl_id="crawl-1",
        oid=oid,
        cid=cid,
        priority=99,
    )

    assert second.id == first.id
    assert second.priority == 5
    assert second.requirements.dedupe is True
    assert await mdb["sd_crawl_tasks"].count_documents({}) == 1

    qa_task = await queue.enqueue(
        crawl_id="qa-1",
        oid=oid,
        cid=cid,
        task_type="qa",
        qa_source_crawl_id="crawl-1",
    )
    assert qa_task.type == "qa"
    assert qa_task.qaSourceCrawlId == "crawl-1"
    assert qa_task.requirements.qa is True


@pytest.mark.asyncio
async def test_priority_desc_then_queued_at_asc_and_due_filtering():
    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    queue, mdb, clock = _make_queue(t0)
    oid = uuid4()

    await queue.enqueue(crawl_id="low-old", oid=oid, priority=0)
    clock[0] = t0 + timedelta(seconds=5)
    await queue.enqueue(crawl_id="high-newer", oid=oid, priority=10)
    clock[0] = t0 + timedelta(seconds=2)
    await queue.enqueue(crawl_id="high-older", oid=oid, priority=10)
    clock[0] = t0 + timedelta(seconds=10)
    future_task = await queue.enqueue(crawl_id="future", oid=oid, priority=50)
    await mdb["sd_crawl_tasks"].update_one(
        {"_id": future_task.id},
        {"$set": {"nextAttemptAt": t0 + timedelta(seconds=120)}},
    )

    due = await queue.list_queued_due(now=t0 + timedelta(seconds=20))
    assert [t.crawlId for t in due] == ["high-older", "high-newer", "low-old"]

    page, total = await queue.list_tasks(state="queued")
    assert total == 4
    assert [t.crawlId for t in page] == [
        "future",
        "high-older",
        "high-newer",
        "low-old",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("executor", ["k8s", "agent"])
async def test_claim_rechecks_deadline_and_attempt_after_requeue(executor):
    queue, mdb, clock = _make_queue()
    stale = await queue.enqueue(crawl_id="backoff", oid=uuid4())
    due = clock[0] + timedelta(seconds=60)
    await mdb["sd_crawl_tasks"].update_one(
        {"_id": stale.id}, {"$set": {"attempt": 1, "nextAttemptAt": due}}
    )

    async def claim(attempt):
        return await queue.claim_for_dispatch(
            stale.id, executor=executor, storage_id="default", expected_attempt=attempt
        )

    clock[0] = due - timedelta(seconds=1)
    assert await claim(1) is None
    clock[0] = due
    assert await claim(stale.attempt) is None
    winner = await claim(1)
    assert winner and winner.attempt == 2


@pytest.mark.asyncio
async def test_concurrent_claim_has_single_winner():
    queue, _, _ = _make_queue()
    oid = uuid4()
    task = await queue.enqueue(crawl_id="race-1", oid=oid)

    res_a, res_b = await asyncio.gather(
        queue.claim_next_for_k8s(task.id, storage_id="pool-a"),
        queue.claim_next_for_k8s(task.id, storage_id="pool-b"),
    )

    winners = [r for r in (res_a, res_b) if r is not None]
    assert len(winners) == 1
    assert winners[0].state == "running"
    assert winners[0].executor == "k8s"
    assert winners[0].attempt == 1
    assert winners[0].storageId in ("pool-a", "pool-b")

    # Agent claim on the same already-running task also fails cleanly
    lease = TaskLease(
        id=uuid4(),
        nodeId="node-1",
        expiresAt=datetime(2026, 12, 20, 13, 0, 0, tzinfo=UTC),
        ackDeadline=datetime(2026, 12, 20, 12, 1, 0, tzinfo=UTC),
    )
    assert (
        await queue.claim_for_dispatch(
            task.id,
            executor="agent",
            storage_id="pool-a",
            node_id="node-1",
            lease=lease,
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task_type, wait_reason, expected_crawl_state",
    [
        ("crawl", "org_limit", "waiting_org_limit"),
        ("crawl", "no_storage_capacity", "waiting_capacity"),
        ("crawl", "dispatch_paused", "waiting_capacity"),
        ("qa", "org_limit", "waiting_org_limit"),
        ("qa", "no_storage_capacity", "waiting_capacity"),
    ],
)
async def test_wait_reason_propagation_for_crawl_and_qa(
    task_type, wait_reason, expected_crawl_state
):
    queue, mdb, _ = _make_queue()
    oid = uuid4()

    if task_type == "crawl":
        await mdb["crawls"].insert_one(
            {"_id": "c-wait", "type": "crawl", "oid": oid, "state": "starting"}
        )
        task = await queue.enqueue(crawl_id="c-wait", oid=oid, task_type="crawl")
    else:
        await mdb["crawls"].insert_one(
            {
                "_id": "c-src",
                "type": "crawl",
                "oid": oid,
                "state": "complete",
                "qa": {"id": "qa-wait", "state": "starting"},
            }
        )
        task = await queue.enqueue(
            crawl_id="qa-wait",
            oid=oid,
            task_type="qa",
            qa_source_crawl_id="c-src",
        )

    updated = await queue.set_wait_reason(task.id, wait_reason)
    assert updated is not None
    assert updated.waitReason == wait_reason

    if task_type == "crawl":
        doc = await mdb["crawls"].find_one({"_id": "c-wait"})
        assert doc["state"] == expected_crawl_state
    else:
        doc = await mdb["crawls"].find_one({"_id": "c-src"})
        assert doc["state"] == "complete"
        assert doc["qa"]["state"] == expected_crawl_state


@pytest.mark.asyncio
async def test_requeue_failed_and_audit():
    queue, mdb, clock = _make_queue()
    oid = uuid4()
    actor = SimpleNamespace(id=uuid4(), email="admin@example.com")

    await mdb["crawls"].insert_one(
        {
            "_id": "c-fail",
            "type": "crawl",
            "oid": oid,
            "state": "failed",
            "finished": clock[0],
        }
    )
    task = await queue.enqueue(crawl_id="c-fail", oid=oid)

    with pytest.raises(TaskQueueError) as bad:
        await queue.requeue_failed(task.id, actor=actor)
    assert bad.value.code == "task_bad_state"
    assert bad.value.status == 400

    await queue.mark_task_terminal("c-fail", "failed", reason="crash")
    clock[0] = clock[0] + timedelta(seconds=30)
    requeued = await queue.requeue_failed(task.id, actor=actor)

    assert requeued.state == "queued"
    assert requeued.executor is None
    assert requeued.finishedAt is None
    assert requeued.nextAttemptAt == clock[0]

    crawl_doc = await mdb["crawls"].find_one({"_id": "c-fail"})
    assert crawl_doc["state"] == "starting"
    assert crawl_doc["finished"] is None

    audit_doc = await mdb["sd_audit_log"].find_one({"action": "task.requeue"})
    assert audit_doc is not None
    assert audit_doc["target"] == str(task.id)
    assert audit_doc["actorEmail"] == "admin@example.com"

    with pytest.raises(TaskQueueError) as missing:
        await queue.requeue_failed(uuid4(), actor=actor)
    assert missing.value.code == "task_not_found"
    assert missing.value.status == 404


@pytest.mark.asyncio
async def test_cancel_task_queued_k8s_agent_and_terminal():
    queue, mdb, _ = _make_queue()
    oid = uuid4()
    actor = SimpleNamespace(id=uuid4(), email="ops@example.com")

    # 1. Queued QA task
    await mdb["crawls"].insert_one(
        {
            "_id": "src-1",
            "type": "crawl",
            "oid": oid,
            "state": "complete",
            "qa": {"id": "qa-q", "state": "starting"},
        }
    )
    t_queued = await queue.enqueue(
        crawl_id="qa-q", oid=oid, task_type="qa", qa_source_crawl_id="src-1"
    )
    canceled_q = await queue.cancel_task(t_queued.id, actor=actor)
    assert canceled_q.state == "canceled"
    src_doc = await mdb["crawls"].find_one({"_id": "src-1"})
    assert src_doc["qa"]["state"] == "canceled"

    # Terminal task cannot be canceled again
    with pytest.raises(TaskQueueError) as term_err:
        await queue.cancel_task(t_queued.id, actor=actor)
    assert term_err.value.code == "task_bad_state"

    # 2. Active k8s task delegates to crawl_ops.shutdown_crawl
    t_k8s = await queue.enqueue(crawl_id="c-k8s", oid=oid)
    await queue.claim_next_for_k8s(t_k8s.id, storage_id="default")
    org = SimpleNamespace(id=oid)
    crawl_ops = SimpleNamespace(
        shutdown_crawl=AsyncMock(),
        stop_crawl_qa_run=AsyncMock(),
    )
    org_ops = SimpleNamespace(get_org_by_id=AsyncMock(return_value=org))
    canceled_k8s = await queue.cancel_task(
        t_k8s.id, crawl_ops=crawl_ops, org_ops=org_ops, actor=actor
    )
    assert canceled_k8s.state == "canceled"
    crawl_ops.shutdown_crawl.assert_awaited_once_with("c-k8s", org, graceful=False)

    # 3. Active agent task sets state=stopping and desired.cancel=True
    t_agent = await queue.enqueue(crawl_id="c-agent", oid=oid)
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    await queue.claim_for_dispatch(
        t_agent.id,
        executor="agent",
        storage_id="default",
        node_id="node-1",
        lease=TaskLease(
            id=uuid4(),
            nodeId="node-1",
            expiresAt=now + timedelta(seconds=60),
            ackDeadline=now + timedelta(seconds=30),
        ),
    )
    canceled_agent = await queue.cancel_task(t_agent.id, actor=actor)
    assert canceled_agent.state == "stopping"
    assert canceled_agent.desired.cancel is True

    assert await mdb["sd_audit_log"].count_documents({"action": "task.cancel"}) == 3


@pytest.mark.asyncio
async def test_update_priority_and_audit():
    queue, mdb, _ = _make_queue()
    actor = SimpleNamespace(id=uuid4(), email="admin@example.com")
    task = await queue.enqueue(crawl_id="c-pri", oid=uuid4(), priority=0)

    updated = await queue.update_priority(task.id, 42, actor=actor)
    assert updated.priority == 42

    audit_doc = await mdb["sd_audit_log"].find_one({"action": "task.priority"})
    assert audit_doc is not None
    assert audit_doc["details"] == {"crawlId": "c-pri", "priority": 42}

    with pytest.raises(TaskQueueError) as err:
        await queue.update_priority(uuid4(), 10, actor=actor)
    assert err.value.code == "task_not_found"
    assert err.value.status == 404
