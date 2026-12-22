"""Unit tests for ``btrixcloud.main_bg`` and ``btrixcloud.sd.worker_bg``."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from btrixcloud import main_bg
from btrixcloud.models import BgJobExitCode, BgJobType, S3Storage, StorageRef
from btrixcloud.sd import worker_bg
from btrixcloud.sd.docker_crawl_manager import (
    WORKER_JOBS_COLLECTION,
    WORKER_SCHEDULES_COLLECTION,
)
from btrixcloud.sd.worker_jobs import WorkerContext
from test_sd._fake_mongo import FakeDatabase


def _make_ops_tuple(
    mdb,
    *,
    org=None,
    init_registry_err=None,
    has_refreshed=True,
    should_update_stats_seq=None,
):
    org_ops = SimpleNamespace(
        get_org_by_id=AsyncMock(return_value=org),
        delete_org_and_data=AsyncMock(),
        recalculate_and_update_storage=AsyncMock(),
    )
    crawl_config_ops = SimpleNamespace()
    base_crawl_ops = SimpleNamespace()
    crawl_ops = SimpleNamespace()
    upload_ops = SimpleNamespace(
        retry_stuck_uploads=AsyncMock(),
        post_process_upload=AsyncMock(),
    )
    page_ops = SimpleNamespace(
        optimize_crawl_pages=AsyncMock(),
        re_add_all_crawl_pages=AsyncMock(),
        re_add_crawl_pages=AsyncMock(),
    )
    coll_ops = SimpleNamespace(
        recalculate_org_collection_stats=AsyncMock(),
        should_update_stats=AsyncMock(
            side_effect=should_update_stats_seq or [True, False]
        ),
        update_collection_stats=AsyncMock(),
    )
    profile_ops = SimpleNamespace()
    storage_ops = SimpleNamespace(
        registry=SimpleNamespace(has_refreshed=MagicMock(return_value=has_refreshed)),
        init_registry_with_retry=AsyncMock(side_effect=init_registry_err),
    )
    bg_job_ops = SimpleNamespace(
        storage_ops=storage_ops,
        create_copy_replicas_jobs=AsyncMock(),
        job_finished=AsyncMock(),
    )
    event_webhook_ops = SimpleNamespace()
    user_manager = SimpleNamespace()
    invite_ops = SimpleNamespace()
    file_ops = SimpleNamespace(cleanup_unused_seed_files=AsyncMock())
    crawl_log_ops = SimpleNamespace()
    crawl_manager = SimpleNamespace()
    dbclient = SimpleNamespace()

    ops = (
        org_ops,
        crawl_config_ops,
        base_crawl_ops,
        crawl_ops,
        upload_ops,
        page_ops,
        coll_ops,
        profile_ops,
        storage_ops,
        bg_job_ops,
        event_webhook_ops,
        user_manager,
        invite_ops,
        file_ops,
        crawl_log_ops,
        crawl_manager,
        dbclient,
        mdb,
    )
    return ops


def _ctx_from_ops(ops, mdb):
    return WorkerContext(
        mdb=mdb,
        storage_ops=ops[8],
        org_ops=ops[0],
        coll_ops=ops[6],
        crawl_ops=ops[3],
        page_ops=ops[5],
        base_crawl_ops=ops[2],
        background_job_ops=ops[9],
        user_manager=ops[11],
        crawl_manager=ops[15],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_type, op_index, method_name",
    [
        (BgJobType.OPTIMIZE_PAGES.value, 5, "optimize_crawl_pages"),
        (BgJobType.CLEANUP_SEED_FILES.value, 13, "cleanup_unused_seed_files"),
        (BgJobType.RETRY_STUCK_UPLOADS.value, 4, "retry_stuck_uploads"),
        (BgJobType.REPLICATE_FILES_CRON.value, 9, "create_copy_replicas_jobs"),
    ],
)
async def test_run_bg_job_generic_dispatch_and_error(job_type, op_index, method_name):
    mdb = FakeDatabase()
    ops = _make_ops_tuple(mdb)
    code = await main_bg.run_bg_job(job_type, ops=ops)
    assert code == int(BgJobExitCode.SUCCESS)
    getattr(ops[op_index], method_name).assert_awaited_once()

    ops_err = _make_ops_tuple(mdb)
    getattr(ops_err[op_index], method_name).side_effect = RuntimeError("boom")
    code_err = await main_bg.run_bg_job(job_type, ops=ops_err)
    assert code_err == int(BgJobExitCode.ERROR)


@pytest.mark.asyncio
async def test_run_bg_job_registry_init_failure_returns_error():
    mdb = FakeDatabase()
    ops = _make_ops_tuple(
        mdb,
        has_refreshed=False,
        init_registry_err=RuntimeError("registry unavailable"),
    )
    code = await main_bg.run_bg_job(BgJobType.OPTIMIZE_PAGES.value, ops=ops)
    assert code == int(BgJobExitCode.ERROR)
    ops[5].optimize_crawl_pages.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_bg_job_org_specific_dispatch():
    mdb = FakeDatabase()
    oid = uuid4()
    coll_id = uuid4()
    org = SimpleNamespace(id=oid)

    # Missing oid / missing org -> FATAL_DONT_RETRY
    ops_no_org = _make_ops_tuple(mdb, org=None)
    assert await main_bg.run_bg_job(BgJobType.DELETE_ORG.value, ops=ops_no_org) == int(
        BgJobExitCode.FATAL_DONT_RETRY
    )
    assert await main_bg.run_bg_job(
        BgJobType.DELETE_ORG.value, ops=ops_no_org, oid=str(oid)
    ) == int(BgJobExitCode.FATAL_DONT_RETRY)

    # DELETE_ORG
    ops = _make_ops_tuple(mdb, org=org)
    assert await main_bg.run_bg_job(
        BgJobType.DELETE_ORG.value, ops=ops, oid=str(oid)
    ) == int(BgJobExitCode.SUCCESS)
    ops[0].delete_org_and_data.assert_awaited_once_with(org, ops[11])

    # RECALCULATE_ORG_STATS
    assert await main_bg.run_bg_job(
        BgJobType.RECALCULATE_ORG_STATS.value, ops=ops, oid=str(oid)
    ) == int(BgJobExitCode.SUCCESS)
    ops[0].recalculate_and_update_storage.assert_awaited_once_with(org)

    # READD_ORG_PAGES (all crawls vs single crawl_id)
    assert await main_bg.run_bg_job(
        BgJobType.READD_ORG_PAGES.value, ops=ops, oid=str(oid), crawl_type="crawl"
    ) == int(BgJobExitCode.SUCCESS)
    ops[5].re_add_all_crawl_pages.assert_awaited_once_with(org, crawl_type="crawl")
    assert await main_bg.run_bg_job(
        BgJobType.READD_ORG_PAGES.value, ops=ops, oid=str(oid), crawl_id="crawl-1"
    ) == int(BgJobExitCode.SUCCESS)
    ops[5].re_add_crawl_pages.assert_awaited_once_with(crawl_id="crawl-1", oid=oid)
    assert ops[6].recalculate_org_collection_stats.await_count == 2

    # UPDATE_COLL_STATS loops while should_update_stats is True
    ops_coll = _make_ops_tuple(
        mdb, org=org, should_update_stats_seq=[True, True, False]
    )
    assert await main_bg.run_bg_job(
        BgJobType.UPDATE_COLL_STATS.value,
        ops=ops_coll,
        oid=str(oid),
        coll_id=str(coll_id),
    ) == int(BgJobExitCode.SUCCESS)
    assert ops_coll[6].update_collection_stats.await_count == 2

    # POSTPROCESS_UPLOAD requires crawl_id
    assert await main_bg.run_bg_job(
        BgJobType.POSTPROCESS_UPLOAD.value, ops=ops, oid=str(oid)
    ) == int(BgJobExitCode.FATAL_DONT_RETRY)
    assert await main_bg.run_bg_job(
        BgJobType.POSTPROCESS_UPLOAD.value,
        ops=ops,
        oid=str(oid),
        crawl_id="upload-1",
    ) == int(BgJobExitCode.SUCCESS)
    ops[4].post_process_upload.assert_awaited_once_with("upload-1", org)

    # Unsupported job type
    assert await main_bg.run_bg_job("unknown-job", ops=ops, oid=str(oid)) == int(
        BgJobExitCode.ERROR
    )


@pytest.mark.asyncio
async def test_process_worker_jobs_claims_executes_and_ignores_future():
    mdb = FakeDatabase()
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    oid = uuid4()
    ops = _make_ops_tuple(mdb, org=SimpleNamespace(id=oid))
    ops[0].file_ops = ops[13]
    ops[3].crawl_configs = SimpleNamespace(user_manager=ops[11], file_ops=ops[13])
    ctx = _ctx_from_ops(ops, mdb)

    await mdb[WORKER_JOBS_COLLECTION].insert_many(
        [
            {
                "_id": "due-job",
                "bgJobId": "bg-due-1",
                "jobType": BgJobType.OPTIMIZE_PAGES.value,
                "state": "pending",
                "attempts": 0,
                "runAt": now - timedelta(seconds=5),
                "oid": str(oid),
            },
            {
                "_id": "future-job",
                "bgJobId": "bg-future-1",
                "jobType": BgJobType.CLEANUP_SEED_FILES.value,
                "state": "pending",
                "attempts": 0,
                "runAt": now + timedelta(minutes=5),
            },
        ]
    )

    processed = await worker_bg.process_worker_jobs(ctx, now=now)
    assert processed == 1
    ops[5].optimize_crawl_pages.assert_awaited_once_with(version=2)
    ops[13].cleanup_unused_seed_files.assert_not_awaited()

    due_doc = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": "due-job"})
    assert due_doc["state"] == "done"
    assert due_doc["attempts"] == 1
    assert due_doc["error"] is None
    assert due_doc["finishedAt"] == now
    ops[9].job_finished.assert_awaited_once_with(
        "bg-due-1",
        BgJobType.OPTIMIZE_PAGES.value,
        success=True,
        finished=now,
        started=now,
        oid=oid,
    )

    future_doc = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": "future-job"})
    assert future_doc["state"] == "pending"


@pytest.mark.asyncio
async def test_process_worker_jobs_retries_with_backoff_then_fails():
    mdb = FakeDatabase()
    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    ops = _make_ops_tuple(mdb)
    ctx = _ctx_from_ops(ops, mdb)

    await mdb[WORKER_JOBS_COLLECTION].insert_one(
        {
            "_id": "flaky-1",
            "bgJobId": "flaky-1",
            "jobType": BgJobType.OPTIMIZE_PAGES.value,
            "state": "pending",
            "attempts": 0,
            "runAt": t0,
        }
    )

    runner = AsyncMock(
        side_effect=[
            int(BgJobExitCode.ERROR),
            RuntimeError("crash"),
            int(BgJobExitCode.ERROR),
        ]
    )

    # Attempt 1 fails -> pending with 30s backoff
    assert await worker_bg.process_worker_jobs(ctx, bg_runner=runner, now=t0) == 1
    doc1 = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": "flaky-1"})
    assert doc1["state"] == "pending"
    assert doc1["attempts"] == 1
    assert doc1["runAt"] == t0 + timedelta(seconds=30)
    assert doc1["startedAt"] is None
    assert doc1["error"] == "exit_code:1"
    ops[9].job_finished.assert_not_awaited()

    # Attempt 2 raises -> pending with 60s backoff
    t1 = t0 + timedelta(seconds=30)
    assert await worker_bg.process_worker_jobs(ctx, bg_runner=runner, now=t1) == 1
    doc2 = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": "flaky-1"})
    assert doc2["state"] == "pending"
    assert doc2["attempts"] == 2
    assert doc2["runAt"] == t1 + timedelta(seconds=60)
    assert "RuntimeError: crash" in doc2["error"]

    # Attempt 3 (MAX_JOB_ATTEMPTS == 3) -> marked failed and finalized
    t2 = t1 + timedelta(seconds=60)
    assert await worker_bg.process_worker_jobs(ctx, bg_runner=runner, now=t2) == 1
    doc3 = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": "flaky-1"})
    assert doc3["state"] == "failed"
    assert doc3["attempts"] == 3
    assert doc3["finishedAt"] == t2
    ops[9].job_finished.assert_awaited_once_with(
        "flaky-1",
        BgJobType.OPTIMIZE_PAGES.value,
        success=False,
        finished=t2,
        started=t2,
        oid=None,
    )


@pytest.mark.asyncio
async def test_interrupted_job_is_retried_then_failed():
    mdb = FakeDatabase()
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    ops = _make_ops_tuple(mdb)
    ctx = _ctx_from_ops(ops, mdb)
    jobs = mdb[WORKER_JOBS_COLLECTION]
    await jobs.insert_one(
        {
            "_id": "job-1",
            "bgJobId": "job-1",
            "jobType": BgJobType.OPTIMIZE_PAGES.value,
            "state": "pending",
            "attempts": 0,
            "runAt": now,
        }
    )

    # the worker is stopped during the first two attempts
    stopped = AsyncMock(side_effect=asyncio.CancelledError)
    for attempt in (1, 2):
        with pytest.raises(asyncio.CancelledError):
            await worker_bg.process_worker_jobs(ctx, bg_runner=stopped, now=now)
        doc = await jobs.find_one({"_id": "job-1"})
        assert (doc["state"], doc["attempts"]) == ("running", attempt)

    # the last attempt is allowed to finish
    done = AsyncMock(return_value=int(BgJobExitCode.SUCCESS))
    assert await worker_bg.process_worker_jobs(ctx, bg_runner=done, now=now) == 1
    assert (await jobs.find_one({"_id": "job-1"}))["state"] == "done"
    ops[9].job_finished.reset_mock()

    # interrupted again with no attempts left: failed without another run
    await jobs.update_one({"_id": "job-1"}, {"$set": {"state": "running"}})
    done.reset_mock()
    assert await worker_bg.process_worker_jobs(ctx, bg_runner=done, now=now) == 0
    done.assert_not_awaited()
    doc = await jobs.find_one({"_id": "job-1"})
    assert (doc["state"], doc["error"]) == ("failed", "interrupted")
    ops[9].job_finished.assert_awaited_once()
    assert ops[9].job_finished.await_args.kwargs["success"] is False


@pytest.mark.asyncio
async def test_process_worker_jobs_fatal_or_unknown_type_no_retry():
    mdb = FakeDatabase()
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    ops = _make_ops_tuple(mdb)
    ctx = _ctx_from_ops(ops, mdb)

    await mdb[WORKER_JOBS_COLLECTION].insert_many(
        [
            {
                "_id": "fatal-job",
                "bgJobId": "fatal-job",
                "jobType": BgJobType.POSTPROCESS_UPLOAD.value,
                "state": "pending",
                "attempts": 0,
                "runAt": now,
            },
            {
                "_id": "bogus-job",
                "bgJobId": "bogus-job",
                "jobType": "not-a-job-type",
                "state": "pending",
                "attempts": 0,
                "runAt": now,
            },
        ]
    )

    fatal_runner = AsyncMock(return_value=int(BgJobExitCode.FATAL_DONT_RETRY))
    processed = await worker_bg.process_worker_jobs(
        ctx, bg_runner=fatal_runner, now=now
    )
    assert processed == 2

    d1 = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": "fatal-job"})
    d2 = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": "bogus-job"})
    assert d1["state"] == "failed" and d1["attempts"] == 1
    assert (
        d2["state"] == "failed" and d2["error"] == "unsupported_job_type:not-a-job-type"
    )


@pytest.mark.asyncio
async def test_process_worker_jobs_delete_replica_and_delete_org_files(monkeypatch):
    mdb = FakeDatabase()
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    oid = uuid4()

    # Path 1: storage_ops exposes delete_object / delete_prefix
    ops1 = _make_ops_tuple(mdb)
    ops1[8].delete_object = AsyncMock()
    ops1[8].delete_prefix = AsyncMock()
    ctx1 = _ctx_from_ops(ops1, mdb)

    await mdb[WORKER_JOBS_COLLECTION].insert_many(
        [
            {
                "_id": "del-rep-1",
                "bgJobId": "del-rep-1",
                "jobType": BgJobType.DELETE_REPLICA.value,
                "state": "pending",
                "attempts": 0,
                "runAt": now,
                "oid": str(oid),
                "params": {
                    "replica_storage_name": "replica-a",
                    "replica_storage_custom": False,
                    "replica_file_path": f"bucket/{oid}/crawl.wacz",
                },
            },
            {
                "_id": "del-org-1",
                "bgJobId": "del-org-1",
                "jobType": BgJobType.DELETE_ORG_FILES.value,
                "state": "pending",
                "attempts": 0,
                "runAt": now,
                "oid": str(oid),
                "params": {
                    "storage_ref_name": "default",
                    "storage_ref_custom": False,
                    "org_files_prefix": f"bucket/{oid}/",
                },
            },
        ]
    )

    assert await worker_bg.process_worker_jobs(ctx1, now=now) == 2
    ops1[8].delete_object.assert_awaited_once_with(
        StorageRef(name="replica-a", custom=False), f"bucket/{oid}/crawl.wacz"
    )
    ops1[8].delete_prefix.assert_awaited_once_with(
        StorageRef(name="default", custom=False), f"bucket/{oid}/"
    )

    # Path 2: fallback via _resolve_s3_storage + worker_bg.delete_object/delete_prefix
    s3 = S3Storage(
        access_key="ak",
        secret_key="sk",
        region="us-east-1",
        endpoint_url="http://minio:9000/my-bucket/",
        endpoint_no_bucket_url="http://minio:9000/",
        access_endpoint_url="http://minio:9000/my-bucket/",
        access_addressing_style="path",
    )
    mdb2 = FakeDatabase()
    ops2 = _make_ops_tuple(mdb2)
    ops2[8].get_default_s3_storage = MagicMock(return_value=s3)
    ctx2 = _ctx_from_ops(ops2, mdb2)

    del_obj = AsyncMock()
    del_pref = AsyncMock()
    monkeypatch.setattr(worker_bg, "delete_object", del_obj)
    monkeypatch.setattr(worker_bg, "delete_prefix", del_pref)

    await mdb2[WORKER_JOBS_COLLECTION].insert_many(
        [
            {
                "_id": "del-rep-2",
                "bgJobId": "del-rep-2",
                "jobType": BgJobType.DELETE_REPLICA.value,
                "state": "pending",
                "attempts": 0,
                "runAt": now,
                "oid": str(oid),
                "params": {
                    "replica_storage": "replica-a",
                    "replica_file_path": f"my-bucket/{oid}/crawl.wacz",
                },
            },
            {
                "_id": "del-org-2",
                "bgJobId": "del-org-2",
                "jobType": BgJobType.DELETE_ORG_FILES.value,
                "state": "pending",
                "attempts": 0,
                "runAt": now,
                "oid": str(oid),
                "params": {
                    "storage_ref": "default",
                    "org_files_prefix": f"my-bucket/{oid}",
                },
            },
        ]
    )

    assert await worker_bg.process_worker_jobs(ctx2, now=now) == 2
    del_obj.assert_awaited_once_with(s3, f"{oid}/crawl.wacz")
    del_pref.assert_awaited_once_with(s3, f"{oid}/")


@pytest.mark.asyncio
async def test_evaluate_worker_schedules_atomic_claim_and_edge_cases():
    mdb = FakeDatabase()
    now = datetime(2026, 12, 20, 14, 15, 0, tzinfo=UTC)
    ops = _make_ops_tuple(mdb)
    ctx = _ctx_from_ops(ops, mdb)

    await mdb[WORKER_SCHEDULES_COLLECTION].insert_many(
        [
            {
                "_id": "hourly-retry",
                "jobType": BgJobType.RETRY_STUCK_UPLOADS.value,
                "cronExpr": "0 * * * *",
                "lastFireAt": None,
            },
            {
                "_id": "already-fired",
                "jobType": BgJobType.CLEANUP_SEED_FILES.value,
                "cronExpr": "0 * * * *",
                "lastFireAt": datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC),
            },
            {
                "_id": "stale-catchup-expired",
                "jobType": BgJobType.REPLICATE_FILES_CRON.value,
                "cronExpr": "0 0 * * *",
                "lastFireAt": datetime(2026, 12, 19, 0, 0, 0, tzinfo=UTC),
            },
            {
                "_id": "bad-cron",
                "jobType": BgJobType.CLEANUP_SEED_FILES.value,
                "cronExpr": "* * * * FUNDAY",
                "lastFireAt": None,
            },
        ]
    )

    # Concurrent evaluations only claim and enqueue once
    counts = await asyncio.gather(
        worker_bg.evaluate_worker_schedules(ctx, now=now),
        worker_bg.evaluate_worker_schedules(ctx, now=now),
    )
    assert sum(counts) == 1

    expected_job_id = "hourly-retry-20261220T1400Z"
    assert await mdb[WORKER_JOBS_COLLECTION].count_documents({}) == 1
    job = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": expected_job_id})
    assert job is not None
    assert job["jobType"] == BgJobType.RETRY_STUCK_UPLOADS.value
    assert job["state"] == "pending"

    sched = await mdb[WORKER_SCHEDULES_COLLECTION].find_one({"_id": "hourly-retry"})
    assert sched["lastFireAt"] == datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC)
