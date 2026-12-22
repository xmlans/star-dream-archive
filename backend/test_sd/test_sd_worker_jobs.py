import asyncio
from collections import Counter
from datetime import timedelta

import pytest

from btrixcloud.sd.locks import LOCKS_COLLECTION, MongoLease
from btrixcloud.sd.worker_jobs import (
    RUNS_COLLECTION,
    WORKER_LEASE,
    JobRunner,
    PeriodicJob,
    WorkerContext,
    load_state,
    run_as_leader,
    save_state,
)
from btrixcloud.utils import dt_now


def context(mdb):
    return WorkerContext(
        mdb=mdb, storage_ops=None, org_ops=None, coll_ops=None, crawl_ops=None
    )


async def noop(ctx):
    return None


async def run_for(coro, seconds):
    task = asyncio.create_task(coro)
    await asyncio.sleep(seconds)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class Clock:
    def __init__(self):
        self.now = dt_now()

    def __call__(self):
        return self.now


def test_contract_field_order():
    job = PeriodicJob("x", 5, noop)
    assert (job.name, job.interval_seconds, job.run) == ("x", 5, noop)
    assert job.jitter_seconds is None and job.timeout_seconds is None


def test_default_jitter():
    assert PeriodicJob("a", 3600, noop).max_jitter == 60
    assert PeriodicJob("b", 5, noop).max_jitter == 0.5
    assert PeriodicJob("c", 5, noop, jitter_seconds=0).max_jitter == 0


@pytest.mark.asyncio
async def test_failing_job_does_not_stop_others(mdb):
    calls = Counter()

    async def good(ctx):
        assert ctx.mdb is mdb
        calls["good"] += 1

    async def bad(ctx):
        calls["bad"] += 1
        raise RuntimeError("boom")

    runner = JobRunner(
        context(mdb),
        [
            PeriodicJob("good", 0.05, good, jitter_seconds=0),
            PeriodicJob("bad", 0.05, bad, jitter_seconds=0),
        ],
    )
    await run_for(runner.run_forever(), 0.6)

    assert calls["good"] >= 3 and calls["bad"] >= 3
    bad_run = await mdb[RUNS_COLLECTION].find_one({"_id": "bad"})
    assert bad_run["ok"] is False
    assert bad_run["error"].startswith("RuntimeError: boom")
    assert bad_run["failures"] == bad_run["runs"] >= 3
    good_run = await mdb[RUNS_COLLECTION].find_one({"_id": "good"})
    assert good_run["ok"] is True and good_run["failures"] == 0
    assert good_run["finishedAt"] >= good_run["startedAt"]


@pytest.mark.asyncio
async def test_restart_waits_for_the_rest_of_the_interval(mdb):
    clock = Clock()
    await mdb[RUNS_COLLECTION].insert_many(
        [
            {"_id": "recent", "finishedAt": clock.now - timedelta(seconds=30)},
            {"_id": "overdue", "finishedAt": clock.now - timedelta(seconds=500)},
        ]
    )
    recent = PeriodicJob("recent", 100, noop, jitter_seconds=0)
    overdue = PeriodicJob("overdue", 100, noop, jitter_seconds=0)
    fresh = PeriodicJob("fresh", 100, noop, jitter_seconds=5)
    runner = JobRunner(context(mdb), [recent, overdue, fresh], clock=clock)

    assert await runner.initial_delay(recent) == 70
    assert await runner.initial_delay(overdue) == 0
    assert 0 <= await runner.initial_delay(fresh) <= 5


@pytest.mark.asyncio
async def test_timeout_counts_as_failure(mdb):
    async def slow(ctx):
        await asyncio.sleep(5)

    job = PeriodicJob("slow", 60, slow, timeout_seconds=0.05)
    runner = JobRunner(context(mdb), [job])
    assert await runner.run_once(job) is False
    record = await mdb[RUNS_COLLECTION].find_one({"_id": "slow"})
    assert record["error"].startswith("TimeoutError")


@pytest.mark.asyncio
async def test_cancelled_job_propagates_without_record(mdb):
    started = asyncio.Event()

    async def blocked(_ctx):
        started.set()
        await asyncio.Event().wait()

    job = PeriodicJob("cancelled", 60, blocked)
    runner = JobRunner(context(mdb), [job])
    task = asyncio.create_task(runner.run_once(job))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await mdb[RUNS_COLLECTION].find_one({"_id": "cancelled"}) is None
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_duplicate_job_names_rejected(mdb):
    with pytest.raises(ValueError, match="duplicate"):
        JobRunner(context(mdb), [PeriodicJob("x", 1, noop), PeriodicJob("x", 2, noop)])


@pytest.mark.asyncio
async def test_state_roundtrip(mdb):
    assert await load_state(mdb, "k") == {}
    await save_state(mdb, "k", {"a": 1})
    await save_state(mdb, "k", {"b": None})
    assert await load_state(mdb, "k") == {"a": 1, "b": None}


def worker(started, owner):
    async def work():
        started[owner] += 1
        await asyncio.Event().wait()

    return work


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_only_the_leader_works_and_releases_on_stop(mdb):
    started = Counter()
    tasks = [
        asyncio.create_task(
            run_as_leader(
                MongoLease(mdb, WORKER_LEASE, owner),
                worker(started, owner),
                renew_seconds=0.02,
                standby_seconds=0.02,
            )
        )
        for owner in ("a", "b")
    ]
    await until(started.total)
    await asyncio.sleep(0.3)
    assert started.total() == 1  # one leader, started once

    for task in tasks:
        task.cancel()
    for task in tasks:
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await mdb[LOCKS_COLLECTION].find_one({"_id": WORKER_LEASE}) is None


@pytest.mark.asyncio
async def test_standby_takes_over_after_expiry(mdb):
    dead = MongoLease(mdb, WORKER_LEASE, "dead", ttl_seconds=60)
    assert await dead.acquire()  # its process died without releasing

    started = Counter()
    task = asyncio.create_task(
        run_as_leader(
            MongoLease(mdb, WORKER_LEASE, "b", ttl_seconds=60),
            worker(started, "b"),
            renew_seconds=0.02,
            standby_seconds=0.02,
        )
    )
    await asyncio.sleep(0.1)
    assert started["b"] == 0
    await mdb[LOCKS_COLLECTION].update_one(
        {"_id": WORKER_LEASE}, [{"$set": {"expiresAt": "$$NOW"}}]
    )
    await until(lambda: started["b"])
    assert started["b"] == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_work_is_cancelled_when_the_lease_is_lost(mdb):
    clock = Clock()
    lease = MongoLease(mdb, WORKER_LEASE, "a", ttl_seconds=60)
    cancelled = asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(
        run_as_leader(lease, work, renew_seconds=0.02, standby_seconds=0.02)
    )
    await asyncio.sleep(0.1)
    # another process took the lease over (e.g. this one was stalled too long)
    await mdb[LOCKS_COLLECTION].update_one(
        {"_id": WORKER_LEASE},
        {"$set": {"owner": "other", "expiresAt": clock.now + timedelta(hours=1)}},
    )
    await asyncio.wait_for(cancelled.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class ControlledLease:
    owner = "local"

    def __init__(self, outcome):
        self.outcome = outcome
        self.remaining = 0.08
        self.calls = 0
        self.released = False

    def remaining_seconds(self):
        return self.remaining

    async def acquire(self):
        self.calls += 1
        if self.calls == 1:
            return True
        if self.outcome == "hang":
            await asyncio.Event().wait()
        if self.outcome == "error":
            raise ConnectionError()
        if self.outcome == "late":
            self.remaining = 0
            return True
        return False

    async def release(self):
        self.released = True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["hang", "error", "late", "lost"])
async def test_renewal_cancels_and_drains_before_retry(outcome):
    lease = ControlledLease(outcome)
    draining, finish = asyncio.Event(), asyncio.Event()
    stopped = asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await finish.wait()
            stopped.set()

    task = asyncio.create_task(run_as_leader(lease, work, standby_seconds=10))
    try:
        await asyncio.wait_for(draining.wait(), 2)
        assert lease.calls == 2
        assert not lease.released
        finish.set()
        await asyncio.wait_for(stopped.wait(), 1)
    finally:
        finish.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert lease.released


@pytest.mark.asyncio
async def test_expired_context_blocks_new_side_effects():
    from btrixcloud.sd.worker_jobs import check_leadership

    lease = ControlledLease("lost")
    checked = asyncio.Event()

    async def work():
        check_leadership()
        lease.remaining = 0
        with pytest.raises(asyncio.CancelledError):
            await save_state(None, "cursor", {"after": 2})
        checked.set()

    task = asyncio.create_task(run_as_leader(lease, work))
    try:
        await asyncio.wait_for(checked.wait(), 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_pause_before_dispatch_does_not_start_work():
    lease = ControlledLease("lost")
    calls = Counter()
    sleeping = asyncio.Event()

    async def pause(_):
        lease.remaining = 0
        sleeping.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(run_as_leader(lease, worker(calls, "a"), sleep=pause))
    await asyncio.wait_for(sleeping.wait(), 1)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls["a"] == 0
