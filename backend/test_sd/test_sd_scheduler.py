"""Non-Docker unit tests for ``sd/scheduler.py`` and ``sd/executors/k8s.py``."""

import asyncio
from datetime import UTC, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from btrixcloud.models import StorageRef
from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.executors.k8s import K8sExecutor
from btrixcloud.sd.runtime import DeployMode
from btrixcloud.sd.scheduler import Scheduler, update_scheduler_settings
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.storage_select import StorageSelectionError
from btrixcloud.sd.task_queue import TaskQueue, TaskRequirements
from btrixcloud.sd.worker_jobs import run_as_leader
from test_sd._fake_mongo import FakeDatabase


def _make_scheduler(
    *,
    max_org_concurrent: int = 0,
    select_result: str | Exception = "pool-a",
    has_refreshed: bool = True,
    deploy_mode: DeployMode = DeployMode.K8S,
    agent_executor=None,
):
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    mdb = FakeDatabase()
    audit = AuditLog(mdb)
    queue = TaskQueue(mdb, audit, clock=lambda: now)
    settings_store = SettingsStore(mdb, ttl=0)

    oid = uuid4()
    cid = uuid4()
    uid = uuid4()
    org = SimpleNamespace(
        id=oid,
        slug="org-slug",
        storage=StorageRef("default"),
        quotas=SimpleNamespace(maxConcurrentCrawls=max_org_concurrent),
    )
    crawlconfig = SimpleNamespace(
        id=cid,
        oid=oid,
        lastStartedBy=uid,
        modifiedBy=uid,
        createdBy=uid,
        profileid=None,
        proxyId=None,
        dedupeCollId=None,
        crawlerChannel="default",
        browserWindows=2,
        crawlTimeout=0,
        maxCrawlSize=0,
        crawlFilenameTemplate=None,
        config=SimpleNamespace(seedFileId=None),
    )

    registry = SimpleNamespace(
        has_refreshed=MagicMock(return_value=has_refreshed),
        is_loaded=MagicMock(return_value=has_refreshed),
        select_primary=AsyncMock(
            side_effect=select_result if isinstance(select_result, Exception) else None,
            return_value=None
            if isinstance(select_result, Exception)
            else select_result,
        ),
        require_writable=AsyncMock(),
    )
    storage_ops = SimpleNamespace(
        registry=registry,
        ensure_storage_secret=AsyncMock(),
        record_crawl_storage=AsyncMock(),
        get_recorded_crawl_storage=AsyncMock(return_value=None),
    )
    org_ops = SimpleNamespace(get_org_by_id=AsyncMock(return_value=org))
    crawl_ops = SimpleNamespace(
        get_crawl_raw=AsyncMock(return_value={"userid": str(uid), "manual": True}),
        get_crawl=AsyncMock(
            return_value=SimpleNamespace(
                cid=cid,
                userid=uid,
                crawlerChannel="default",
                qa=SimpleNamespace(userid=uid),
            )
        ),
    )
    crawl_config_ops = SimpleNamespace(
        get_crawl_config=AsyncMock(return_value=crawlconfig),
        get_warc_prefix=MagicMock(return_value="org-slug-crawl"),
        default_filename_template="@ts-@hostsuffix.wacz",
        is_single_page=MagicMock(return_value=False),
        profiles=SimpleNamespace(
            get_profile_storage=AsyncMock(return_value=None),
            get_profile_filename_proxy_channel=AsyncMock(
                return_value=("oid/profiles/p.tar.gz", None, None)
            ),
        ),
    )
    crawl_manager = SimpleNamespace(
        has_storage_secret=AsyncMock(),
        new_crawl_job=AsyncMock(return_value="job-1"),
    )
    scheduler = Scheduler(
        mdb,
        queue,
        settings_store,
        storage_ops,
        org_ops,
        crawl_ops,
        crawl_config_ops,
        crawl_manager,
        agent_executor=agent_executor,
        deploy_mode=deploy_mode,
        clock=lambda: now,
    )
    return (
        scheduler,
        mdb,
        queue,
        settings_store,
        storage_ops,
        crawl_manager,
        oid,
        cid,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["selection", "claim", "preparation"])
async def test_expiry_before_submission_prevents_dispatch(stage):
    sched, _, queue, _, storage, manager, oid, cid = _make_scheduler()
    queued = await queue.enqueue(crawl_id="delayed", oid=oid, cid=cid)
    lease = MagicMock(
        owner="worker", acquire=AsyncMock(return_value=True), release=AsyncMock()
    )
    lease.remaining_seconds.return_value = 60
    finished = asyncio.Event()

    claim = queue.claim_next_for_k8s

    async def delayed_selection(*_args):
        lease.remaining_seconds.return_value = 0
        return "pool-a"

    async def delayed_claim(*args, **kwargs):
        result = await claim(*args, **kwargs)
        lease.remaining_seconds.return_value = 0
        return result

    async def work():
        try:
            await sched.tick()
        finally:
            finished.set()

    if stage == "selection":
        storage.registry.select_primary.side_effect = delayed_selection
    elif stage == "claim":
        queue.claim_next_for_k8s = delayed_claim
    else:
        storage.record_crawl_storage.side_effect = delayed_selection
    task = asyncio.create_task(run_as_leader(lease, work))
    try:
        await asyncio.wait_for(finished.wait(), 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    manager.new_crawl_job.assert_not_awaited()
    assert (await queue.get_task(queued.id)).state == "queued"
    if stage == "preparation":
        storage.record_crawl_storage.side_effect = None
        storage.get_recorded_crawl_storage.return_value = StorageRef("pool-a")
        storage.registry.select_primary.return_value = "pool-b"
        assert (await sched.tick()).dispatched == 1
        assert manager.new_crawl_job.await_args.kwargs["storage"] == "pool-a"


@pytest.mark.asyncio
async def test_old_claim_cannot_requeue_new_dispatch():
    _, _, queue, _, _, _, oid, cid = _make_scheduler()
    task = await queue.enqueue(crawl_id="new-term", oid=oid, cid=cid)
    old = await queue.claim_next_for_k8s(task.id, storage_id="pool-a")
    await queue.release_unsubmitted(old)
    new = await queue.claim_next_for_k8s(task.id, storage_id="pool-a")
    await queue.release_unsubmitted(old)
    assert (await queue.get_task(task.id)) == new


@pytest.mark.asyncio
async def test_cancellation_during_submission_does_not_requeue_unknown_outcome():
    sched, _, queue, _, _, manager, oid, cid = _make_scheduler()
    task = await queue.enqueue(crawl_id="submitted", oid=oid, cid=cid)
    manager.new_crawl_job.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await sched.tick()
    assert (await queue.get_task(task.id)).state == "running"
    assert (await sched.tick()).dispatched == 0
    manager.new_crawl_job.assert_awaited_once()


@pytest.mark.asyncio
async def test_late_dispatch_error_cannot_fail_new_attempt():
    sched, _, queue, _, _, manager, oid, cid = _make_scheduler()
    task = await queue.enqueue(crawl_id="retried", oid=oid, cid=cid)

    async def late_failure(**_kwargs):
        await queue.mark_task_terminal(task.crawlId, "failed")
        await queue.requeue_failed(task.id)
        await queue.claim_next_for_k8s(task.id, storage_id="pool-a")
        raise RuntimeError("late error")

    manager.new_crawl_job.side_effect = late_failure
    await sched.tick()
    current = await queue.get_task(task.id)
    assert (current.state, current.attempt) == ("running", 2)


@pytest.mark.asyncio
async def test_dispatch_paused_holds_all_queued_tasks():
    sched, _, queue, settings_store, _, crawl_manager, oid, cid = _make_scheduler()
    await update_scheduler_settings(settings_store, {"dispatchPaused": True})
    task = await queue.enqueue(crawl_id="c-paused", oid=oid, cid=cid)

    stats = await sched.tick()
    assert (stats.dispatched, stats.waiting) == (0, 1)

    stored = await queue.get_task(task.id)
    assert stored is not None
    assert stored.state == "queued"
    assert stored.waitReason == "dispatch_paused"
    crawl_manager.new_crawl_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_global_max_concurrent_limit():
    sched, _, queue, settings_store, _, crawl_manager, oid, cid = _make_scheduler()
    await update_scheduler_settings(settings_store, {"globalMaxConcurrent": 1})

    running = await queue.enqueue(crawl_id="c-active", oid=oid, cid=cid)
    await queue.claim_next_for_k8s(running.id, storage_id="pool-a")
    waiting = await queue.enqueue(crawl_id="c-next", oid=oid, cid=cid)

    stats = await sched.tick()
    assert (stats.dispatched, stats.waiting) == (0, 1)

    stored = await queue.get_task(waiting.id)
    assert stored is not None
    assert stored.state == "queued"
    assert stored.waitReason == "global_limit"
    crawl_manager.new_crawl_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_org_concurrency_limit():
    sched, mdb, queue, _, _, crawl_manager, oid, cid = _make_scheduler(
        max_org_concurrent=1
    )
    active = await queue.enqueue(crawl_id="c-org-1", oid=oid, cid=cid)
    await queue.claim_next_for_k8s(active.id, storage_id="pool-a")

    await mdb["crawls"].insert_one(
        {"_id": "c-org-2", "type": "crawl", "oid": oid, "state": "starting"}
    )
    second = await queue.enqueue(crawl_id="c-org-2", oid=oid, cid=cid)

    stats = await sched.tick()
    assert (stats.dispatched, stats.waiting) == (0, 1)

    stored = await queue.get_task(second.id)
    assert stored is not None
    assert stored.state == "queued"
    assert stored.waitReason == "org_limit"
    assert (await mdb["crawls"].find_one({"_id": "c-org-2"}))["state"] == (
        "waiting_org_limit"
    )
    crawl_manager.new_crawl_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_storage_capacity_keeps_task_queued():
    sched, mdb, queue, _, _, crawl_manager, oid, cid = _make_scheduler(
        select_result=StorageSelectionError("storage_full")
    )
    await mdb["crawls"].insert_one(
        {"_id": "c-full", "type": "crawl", "oid": oid, "state": "starting"}
    )
    task = await queue.enqueue(crawl_id="c-full", oid=oid, cid=cid)

    stats = await sched.tick()
    assert (stats.dispatched, stats.waiting) == (0, 1)

    stored = await queue.get_task(task.id)
    assert stored is not None
    assert stored.state == "queued"
    assert stored.waitReason == "no_storage_capacity"
    assert (await mdb["crawls"].find_one({"_id": "c-full"}))["state"] == (
        "waiting_capacity"
    )
    crawl_manager.new_crawl_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "req_kwargs, deploy_mode, sched_patch",
    [
        ({"qa": True}, DeployMode.DOCKER, {}),
        ({"proxy": True}, DeployMode.DOCKER, {}),
        ({"dedupe": True}, DeployMode.K8S, {"k8sExecutorEnabled": False}),
        ({"qa": True}, DeployMode.K8S, {"executorPreference": "nodes_only"}),
        ({"proxy": True}, DeployMode.K8S, {"executorPreference": "nodes_only"}),
        ({"nodeId": "node-1"}, DeployMode.K8S, {"executorPreference": "k8s_only"}),
    ],
)
async def test_k8s_only_requirements_unmet(req_kwargs, deploy_mode, sched_patch):
    sched, _, queue, settings_store, _, crawl_manager, oid, cid = _make_scheduler(
        deploy_mode=deploy_mode
    )
    if sched_patch:
        await update_scheduler_settings(settings_store, sched_patch)

    task_type = "qa" if req_kwargs.get("qa") else "crawl"
    task = await queue.enqueue(
        crawl_id="c-req",
        oid=oid,
        cid=cid,
        task_type=task_type,
        qa_source_crawl_id="src-1" if task_type == "qa" else None,
        requirements=TaskRequirements(**req_kwargs),
    )

    stats = await sched.tick()
    assert (stats.dispatched, stats.waiting) == (0, 1)

    stored = await queue.get_task(task.id)
    assert stored is not None
    assert stored.state == "queued"
    assert stored.waitReason == "requirements_unmet"
    crawl_manager.new_crawl_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "deploy_mode, offered", [(DeployMode.DOCKER, True), (DeployMode.K8S, False)]
)
async def test_nodes_run_dedupe_crawls_only_in_docker_mode(deploy_mode, offered):
    sched, _, queue, _, _, _, oid, cid = _make_scheduler(deploy_mode=deploy_mode)
    sched.agent_executor = SimpleNamespace(
        sweep_leases=AsyncMock(), select_node=AsyncMock(return_value=None)
    )
    await queue.enqueue(
        crawl_id="c-dedupe",
        oid=oid,
        cid=cid,
        requirements=TaskRequirements(dedupe=True),
    )
    await sched.tick()
    assert sched.agent_executor.select_node.await_count == offered


@pytest.mark.asyncio
async def test_scheduler_skips_when_registry_not_refreshed():
    sched, _, queue, _, _, crawl_manager, oid, cid = _make_scheduler(
        has_refreshed=False
    )
    task = await queue.enqueue(crawl_id="c-unready", oid=oid, cid=cid)

    stats = await sched.tick()
    assert (stats.dispatched, stats.skipped) == (0, 1)
    stored = await queue.get_task(task.id)
    assert stored is not None
    assert stored.state == "queued"
    assert stored.waitReason is None
    crawl_manager.new_crawl_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_k8s_executor_dispatch_for_crawl_and_qa():
    sched, _, queue, _, storage_ops, crawl_manager, oid, cid = _make_scheduler()

    crawl_task = await queue.enqueue(
        crawl_id="c-k8s-run",
        oid=oid,
        cid=cid,
        priority=10,
        requirements=TaskRequirements(browserWindows=2, dedupe=True),
    )
    qa_task = await queue.enqueue(
        crawl_id="qa-k8s-run",
        oid=oid,
        cid=cid,
        task_type="qa",
        qa_source_crawl_id="c-source",
        priority=5,
        requirements=TaskRequirements(browserWindows=1, qa=True),
    )

    stats = await sched.tick()
    assert stats.dispatched == 2

    t_crawl = await queue.get_task(crawl_task.id)
    t_qa = await queue.get_task(qa_task.id)
    assert t_crawl is not None and t_crawl.state == "running"
    assert t_crawl.executor == "k8s" and t_crawl.storageId == "pool-a"
    assert t_qa is not None and t_qa.state == "running"
    assert t_qa.executor == "k8s" and t_qa.storageId == "pool-a"

    assert storage_ops.ensure_storage_secret.await_count == 2
    storage_ops.ensure_storage_secret.assert_any_await(StorageRef("pool-a"))
    # QA tasks do not record storage on the source crawl
    storage_ops.record_crawl_storage.assert_awaited_once_with(
        "c-k8s-run", StorageRef("pool-a")
    )

    assert crawl_manager.new_crawl_job.await_count == 2
    first_call_kwargs = crawl_manager.new_crawl_job.call_args_list[0].kwargs
    second_call_kwargs = crawl_manager.new_crawl_job.call_args_list[1].kwargs
    assert first_call_kwargs["crawl_id"] == "c-k8s-run"
    assert first_call_kwargs["storage"] == "pool-a"
    assert "ownerReferences" not in first_call_kwargs
    assert second_call_kwargs["crawl_id"] == "qa-k8s-run"
    assert second_call_kwargs["qa_source"] == "c-source"
    assert second_call_kwargs["warc_prefix"] == "qa"


@pytest.mark.asyncio
async def test_k8s_dispatch_error_marks_task_failed():
    sched, _, queue, _, _, crawl_manager, oid, cid = _make_scheduler()
    crawl_manager.new_crawl_job.side_effect = RuntimeError("k8s down")
    task = await queue.enqueue(crawl_id="c-boom", oid=oid, cid=cid)

    stats = await sched.tick()
    assert (stats.dispatched, stats.skipped) == (0, 1)

    stored = await queue.get_task(task.id)
    assert stored is not None
    assert stored.state == "failed"
    assert stored.history[-1].reason == "dispatch_error"


def test_k8s_executor_can_accept_checks():
    task = SimpleNamespace(requirements=TaskRequirements(nodeId="node-9"))
    settings = SimpleNamespace(k8sExecutorEnabled=True, k8sMaxConcurrent=2)
    assert (
        K8sExecutor.can_accept(
            task,
            deploy_mode=DeployMode.K8S,
            settings=settings,
            running_k8s_count=0,
        )
        is False
    )

    unpinned = SimpleNamespace(requirements=TaskRequirements())
    assert (
        K8sExecutor.can_accept(
            unpinned,
            deploy_mode=DeployMode.K8S,
            settings=settings,
            running_k8s_count=2,
        )
        is False
    )
    assert (
        K8sExecutor.can_accept(
            unpinned,
            deploy_mode=DeployMode.K8S,
            settings=settings,
            running_k8s_count=1,
        )
        is True
    )
