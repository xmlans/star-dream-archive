"""Non-Docker unit tests for ``sd/crawl_lifecycle.py`` and ``operator/crawls.py`` equivalence."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from btrixcloud.models import CrawlFile, CrawlStats, Organization, OrgQuotas, StorageRef
from btrixcloud.operator.crawls import CrawlOperator
from btrixcloud.operator.models import CrawlSpec, CrawlStatus, OpCrawlStats
from btrixcloud.sd import crawl_lifecycle
from btrixcloud.utils import date_to_str


def _make_org(*, read_only: bool = False, storage_quota: int = 0) -> Organization:
    return Organization(
        id=uuid4(),
        name="Test Org",
        slug="test-org",
        storage=StorageRef("default"),
        readOnly=read_only,
        quotas=OrgQuotas(storageQuota=storage_quota),
    )


def _make_ops(
    *,
    storage_quota_reached: bool = False,
    exec_mins_reached: bool = False,
    pending_size: int = 0,
    update_allowed_result: bool = True,
):
    crawl_ops = SimpleNamespace(
        add_crawl_file=AsyncMock(return_value=True),
        get_active_crawls_pending_size=AsyncMock(return_value=pending_size),
        inc_crawl_exec_time=AsyncMock(return_value=True),
        update_crawl_state_if_allowed=AsyncMock(return_value=update_allowed_result),
        get_crawl_state=AsyncMock(return_value=("complete", None)),
        get_crawl_raw=AsyncMock(return_value={"_id": "crawl-1"}),
        delete_failed_crawl_files=AsyncMock(),
        link_required_crawls=AsyncMock(),
        pause_crawl=AsyncMock(),
        shutdown_crawl=AsyncMock(),
    )
    storage_ops = SimpleNamespace(
        get_org_relative_path=MagicMock(
            side_effect=lambda org, _st, fn: f"{org.id}/{fn}"
        ),
        inc_storage_usage=AsyncMock(),
        registry=None,
    )
    org_ops = SimpleNamespace(
        inc_org_bytes_stored=AsyncMock(),
        storage_quota_reached=MagicMock(return_value=storage_quota_reached),
        exec_mins_quota_reached=MagicMock(return_value=exec_mins_reached),
        inc_org_time_stats=AsyncMock(),
        set_last_crawl_finished=AsyncMock(),
        update_org_bytes_stored_finished_crawl=AsyncMock(),
    )
    crawl_config_ops = SimpleNamespace(
        user_manager=SimpleNamespace(),
        stats_recompute_last=AsyncMock(),
        profiles=SimpleNamespace(update_profile_from_crawl_upload=AsyncMock()),
    )
    page_ops = SimpleNamespace(
        set_archived_item_page_counts=AsyncMock(),
        delete_crawl_pages=AsyncMock(),
        delete_qa_run_from_pages=AsyncMock(),
    )
    coll_ops = SimpleNamespace(add_successful_crawl_to_collections=AsyncMock())
    event_webhook_ops = SimpleNamespace(
        create_crawl_started_notification=AsyncMock(),
        create_qa_analysis_started_notification=AsyncMock(),
        create_crawl_finished_notification=AsyncMock(),
    )
    return (
        crawl_ops,
        storage_ops,
        org_ops,
        crawl_config_ops,
        page_ops,
        coll_ops,
        event_webhook_ops,
    )


def _make_operator(
    *,
    storage_quota_reached: bool = False,
    exec_mins_reached: bool = False,
    pending_size: int = 0,
    update_allowed_result: bool = True,
    rate_limit_minutes: int = 0,
    monkeypatch=None,
):
    if monkeypatch is not None:
        monkeypatch.setenv("RATE_LIMIT_DURATION_MINUTES", str(rate_limit_minutes))
    (
        crawl_ops,
        storage_ops,
        org_ops,
        crawl_config_ops,
        page_ops,
        coll_ops,
        event_webhook_ops,
    ) = _make_ops(
        storage_quota_reached=storage_quota_reached,
        exec_mins_reached=exec_mins_reached,
        pending_size=pending_size,
        update_allowed_result=update_allowed_result,
    )
    k8s = SimpleNamespace(delete_crawl_job=AsyncMock())
    op = CrawlOperator(
        k8s,
        crawl_config_ops,
        crawl_ops,
        org_ops,
        coll_ops,
        storage_ops,
        event_webhook_ops,
        None,
        page_ops,
        None,
        None,
    )
    return op, crawl_ops, storage_ops, org_ops, crawl_config_ops, page_ops, coll_ops


@pytest.mark.asyncio
@pytest.mark.parametrize("is_qa", [False, True])
async def test_add_file_to_crawl_equivalence(is_qa):
    org = _make_org()
    storage = StorageRef("pool-a")
    payload = {
        "id": "qa-1" if is_qa else "crawl-1",
        "user": str(uuid4()),
        "filename": "archive.wacz",
        "size": 2048,
        "hash": "a" * 64,
    }

    # Direct helper
    c1, s1, o1, *_ = _make_ops()
    size1 = await crawl_lifecycle.add_crawl_complete_in_to_crawl(
        c1,
        s1,
        o1,
        db_crawl_id="crawl-1",
        is_qa=is_qa,
        org=org,
        oid=org.id,
        storage=storage,
        cc_data=payload,
    )
    assert size1 == 2048
    expected_file = CrawlFile(
        filename=f"{org.id}/archive.wacz", size=2048, hash="a" * 64, storage=storage
    )
    c1.add_crawl_file.assert_awaited_once_with("crawl-1", is_qa, expected_file, 2048)
    s1.inc_storage_usage.assert_awaited_once_with(storage, 2048, 1)
    if is_qa:
        o1.inc_org_bytes_stored.assert_not_awaited()
    else:
        o1.inc_org_bytes_stored.assert_awaited_once_with(
            org.id, 2048, "crawl", active_crawl=True
        )

    # CrawlOperator delegation
    op, c2, s2, o2, *_ = _make_operator()
    spec = CrawlSpec(
        id="qa-1" if is_qa else "crawl-1",
        cid=uuid4(),
        oid=org.id,
        org=org,
        storage=storage,
        started="2026-12-20T12:00:00Z",
        crawler_channel="default",
        qa_source_crawl_id="crawl-1" if is_qa else "",
    )
    redis = SimpleNamespace(incr=AsyncMock())
    size2 = await op.add_file_to_crawl(payload, spec, redis)
    assert size2 == size1
    assert c2.add_crawl_file.await_args == c1.add_crawl_file.await_args
    assert s2.inc_storage_usage.await_args == s1.inc_storage_usage.await_args
    assert o2.inc_org_bytes_stored.await_count == o1.inc_org_bytes_stored.await_count
    redis.incr.assert_any_await("filesAddedSize", 2048)
    redis.incr.assert_any_await("filesAdded")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_kwargs, expected_reason, expected_pause_req",
    [
        ({"stopping": True}, "stopped_by_user", None),
        (
            {
                "timeout": 100,
                "elapsed_crawl_time": 101,
            },
            "time-limit",
            None,
        ),
        (
            {
                "max_crawl_size": 500,
                "current_size": 501,
            },
            "size-limit",
            None,
        ),
        (
            {"read_only": True, "paused": False},
            None,
            "paused_org_readonly",
        ),
        (
            {"read_only": True, "paused": True},
            "paused_org_readonly",
            None,
        ),
        (
            {"storage_quota": 1000, "quota_reached": True, "paused": False},
            None,
            "paused_storage_quota_reached",
        ),
        (
            {"storage_quota": 1000, "quota_reached": True, "paused": True},
            "paused_storage_quota_reached",
            None,
        ),
        (
            {"exec_reached": True, "paused": False},
            None,
            "paused_time_quota_reached",
        ),
        (
            {"exec_reached": True, "paused": True},
            "paused_time_quota_reached",
            None,
        ),
        (
            {"rate_limited": True, "rate_limit_expired": True},
            "paused_rate_limit_time_reached",
            None,
        ),
        (
            {"paused": True, "stop_reason": None},
            "paused",
            None,
        ),
    ],
)
async def test_is_crawl_stopping_equivalence(
    case_kwargs, expected_reason, expected_pause_req, monkeypatch
):
    now = datetime(2026, 12, 20, 12, 10, 0, tzinfo=UTC)
    org = _make_org(
        read_only=case_kwargs.get("read_only", False),
        storage_quota=case_kwargs.get("storage_quota", 0),
    )
    paused_at = now - timedelta(seconds=30) if case_kwargs.get("paused") else None
    rate_limited_at = (
        now - timedelta(minutes=15) if case_kwargs.get("rate_limit_expired") else None
    )
    rate_delta = timedelta(minutes=5) if case_kwargs.get("rate_limit_expired") else None

    c1, _, o1, *_ = _make_ops(
        storage_quota_reached=case_kwargs.get("quota_reached", False),
        exec_mins_reached=case_kwargs.get("exec_reached", False),
    )
    pause_calls = []
    direct = await crawl_lifecycle.is_crawl_stopping(
        c1,
        o1,
        org=org,
        oid=org.id,
        stopping=case_kwargs.get("stopping", False),
        timeout=case_kwargs.get("timeout", 0),
        max_crawl_size=case_kwargs.get("max_crawl_size", 0),
        paused_at=paused_at,
        elapsed_crawl_time=case_kwargs.get("elapsed_crawl_time", 0),
        current_size=case_kwargs.get("current_size", 0),
        stop_reason=case_kwargs.get("stop_reason"),
        rate_limited=case_kwargs.get("rate_limited", False),
        rate_limited_at=rate_limited_at,
        rate_limit_duration_delta=rate_delta,
        on_request_pause=pause_calls.append,
        now=now,
    )
    assert direct == expected_reason
    assert pause_calls == ([expected_pause_req] if expected_pause_req else [])

    # Operator equivalence
    op, c2, _, *_ = _make_operator(
        storage_quota_reached=case_kwargs.get("quota_reached", False),
        exec_mins_reached=case_kwargs.get("exec_reached", False),
        rate_limit_minutes=5 if case_kwargs.get("rate_limit_expired") else 0,
        monkeypatch=monkeypatch,
    )
    spec = CrawlSpec(
        id="crawl-stop",
        cid=uuid4(),
        oid=org.id,
        org=org,
        storage=StorageRef("default"),
        started=date_to_str(now - timedelta(minutes=20)),
        crawler_channel="default",
        stopping=case_kwargs.get("stopping", False),
        timeout=case_kwargs.get("timeout", 0),
        max_crawl_size=case_kwargs.get("max_crawl_size", 0),
        paused_at=paused_at,
    )
    status = CrawlStatus(
        elapsedCrawlTime=case_kwargs.get("elapsed_crawl_time", 0),
        size=case_kwargs.get("current_size", 0),
        stopReason=case_kwargs.get("stop_reason"),
        rateLimitedAtTime=date_to_str(rate_limited_at) if rate_limited_at else None,
    )
    stats = OpCrawlStats(rate_limited=case_kwargs.get("rate_limited", False))

    op_res = await op.is_crawl_stopping(spec, status, stats)
    await asyncio.sleep(0)
    assert op_res == direct
    if expected_pause_req:
        c2.pause_crawl.assert_awaited_once_with("crawl-stop", org, pause=True)
    else:
        c2.pause_crawl.assert_not_awaited()


@pytest.mark.asyncio
async def test_mark_finished_and_fail_crawl_equivalence():
    org = _make_org()
    started = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    finished = started + timedelta(seconds=120)
    stats = CrawlStats(found=10, done=10, size=4096)

    # 1. mark_finished on success increments complete stats
    c1, _, o1, *_ = _make_ops(update_allowed_result=True)
    ok1, fin1 = await crawl_lifecycle.mark_finished(
        c1,
        o1,
        crawl_id="c-1",
        db_crawl_id="c-1",
        is_qa=False,
        oid=org.id,
        state="complete",
        started=started,
        stats=stats,
        finished=finished,
    )
    assert ok1 is True and fin1 == finished
    o1.inc_org_time_stats.assert_awaited_once_with(org.id, 120, False, False)

    op, c2, _, o2, *_ = _make_operator(update_allowed_result=True)
    op.do_crawl_finished_tasks = AsyncMock()
    spec = CrawlSpec(
        id="c-1",
        cid=uuid4(),
        oid=org.id,
        org=org,
        storage=StorageRef("default"),
        started=date_to_str(started),
        crawler_channel="default",
    )
    status = CrawlStatus(state="running")
    ok2 = await op.mark_finished(
        spec, status, "complete", OpCrawlStats(found=10, done=10, size=4096)
    )
    await asyncio.sleep(0)
    assert ok2 is True
    assert status.state == "complete"
    assert o2.inc_org_time_stats.await_count == 1
    assert o2.inc_org_time_stats.await_args.args[0] == org.id
    assert o2.inc_org_time_stats.await_args.args[2:] == (False, False)

    # 2. fail_crawl maps not_logged_in -> failed_not_logged_in
    c3, _, o3, *_ = _make_ops(update_allowed_result=True)
    ok3, failed_state3, _ = await crawl_lifecycle.fail_crawl(
        c3,
        o3,
        crawl_id="c-2",
        db_crawl_id="c-2",
        is_qa=False,
        oid=org.id,
        started=started,
        stats=stats,
        fail_reason="not_logged_in",
        finished=finished,
    )
    assert ok3 is True and failed_state3 == "failed_not_logged_in"
    o3.inc_org_time_stats.assert_not_awaited()

    op_fail, _, _, o4, *_ = _make_operator(update_allowed_result=True)
    op_fail.do_crawl_finished_tasks = AsyncMock()
    status_fail = CrawlStatus(state="running")
    redis = SimpleNamespace(get=AsyncMock(return_value="not_logged_in"))
    ok4 = await op_fail.fail_crawl(
        spec,
        status_fail,
        {},
        OpCrawlStats(found=1, done=0, size=0),
        redis,
    )
    await asyncio.sleep(0)
    assert ok4 is True
    assert status_fail.state == "failed_not_logged_in"
    o4.inc_org_time_stats.assert_not_awaited()


@pytest.mark.asyncio
async def test_do_crawl_finished_tasks_success_failure_and_deleted():
    cid, oid, pid = uuid4(), uuid4(), uuid4()
    dedupe_calls = []
    cleanup_calls = []

    async def on_dedupe(ok: bool):
        dedupe_calls.append(ok)

    async def on_cleanup():
        cleanup_calls.append(True)

    # Success path
    c1, _, o1, cc1, p1, col1, wh1 = _make_ops()
    await crawl_lifecycle.do_crawl_finished_tasks(
        c1,
        cc1,
        p1,
        o1,
        col1,
        wh1,
        crawl_id="c-ok",
        db_crawl_id="c-ok",
        cid=cid,
        oid=oid,
        state="complete",
        files_added_size=500,
        profileid=pid,
        profile_update="updated",
        req_crawls=["c-prev"],
        dedupe_coll_id=uuid4(),
        on_dedupe_finish=on_dedupe,
        on_cleanup=on_cleanup,
    )
    cc1.stats_recompute_last.assert_awaited_once_with(cid, 500, 1, 1)
    p1.set_archived_item_page_counts.assert_awaited_once_with("c-ok")
    col1.add_successful_crawl_to_collections.assert_awaited_once_with("c-ok", cid, oid)
    cc1.profiles.update_profile_from_crawl_upload.assert_awaited_once()
    c1.link_required_crawls.assert_awaited_once_with(oid, "c-ok", ["c-prev"])
    wh1.create_crawl_finished_notification.assert_awaited_once_with(
        "c-ok", oid, "complete"
    )
    assert dedupe_calls == [True]
    assert cleanup_calls == [True]

    # Failure path
    c2, _, o2, cc2, p2, col2, wh2 = _make_ops()
    await crawl_lifecycle.do_crawl_finished_tasks(
        c2,
        cc2,
        p2,
        o2,
        col2,
        wh2,
        crawl_id="c-err",
        db_crawl_id="c-err",
        cid=cid,
        oid=oid,
        state="failed",
        dedupe_coll_id=uuid4(),
        on_dedupe_finish=on_dedupe,
        on_cleanup=on_cleanup,
    )
    cc2.stats_recompute_last.assert_awaited_once_with(cid, 0, 1, 0)
    c2.delete_failed_crawl_files.assert_awaited_once_with("c-err", oid)
    p2.delete_crawl_pages.assert_awaited_once_with("c-err", oid)
    assert dedupe_calls == [True, False]
    assert cleanup_calls == [True, True]

    # Deleted crawl short-circuits before stats/webhooks, still runs cleanup
    c3, _, o3, cc3, p3, col3, wh3 = _make_ops()
    c3.get_crawl_raw.side_effect = HTTPException(status_code=404, detail="not_found")
    await crawl_lifecycle.do_crawl_finished_tasks(
        c3,
        cc3,
        p3,
        o3,
        col3,
        wh3,
        crawl_id="c-del",
        db_crawl_id="c-del",
        cid=cid,
        oid=oid,
        state="canceled",
        on_cleanup=on_cleanup,
    )
    cc3.stats_recompute_last.assert_not_awaited()
    wh3.create_crawl_finished_notification.assert_not_awaited()
    assert cleanup_calls == [True, True, True]

    # QA cleanup removes failed pages
    await crawl_lifecycle.do_qa_run_finished_tasks(
        p3, db_crawl_id="c-src", qa_run_id="qa-1", state="failed", on_cleanup=on_cleanup
    )
    p3.delete_qa_run_from_pages.assert_awaited_once_with("c-src", "qa-1")
    assert cleanup_calls == [True, True, True, True]
