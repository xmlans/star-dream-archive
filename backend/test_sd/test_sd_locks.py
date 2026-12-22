"""Offline lease deadline tests and MongoDB tests using the disposable mdb fixture."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo.errors import AutoReconnect, DuplicateKeyError, OperationFailure

from btrixcloud.sd.locks import LOCKS_COLLECTION, MongoLease


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def local_lease(monkeypatch):
    """Control the time spent awaiting Mongo without connecting to a server."""
    clock = Clock()
    lease = MongoLease(MagicMock(), "job", "a", ttl_seconds=60, monotonic=clock)
    write = AsyncMock(return_value=True)
    monkeypatch.setattr(lease, "_write", write)
    return lease, clock, write


@pytest.mark.parametrize("ttl", [0, -1, 0.0001, float("nan"), float("inf")])
def test_invalid_ttl(ttl):
    with pytest.raises(ValueError):
        MongoLease(MagicMock(), "job", "a", ttl_seconds=ttl)


@pytest.mark.asyncio
async def test_round_trip_time_comes_out_of_ttl(local_lease):
    lease, clock, write = local_lease

    async def delayed(*args, **kwargs):
        clock.now += 12
        return True

    write.side_effect = delayed
    assert await lease.acquire()
    assert lease.remaining_seconds() == 48
    clock.now += 8
    assert await lease.acquire()
    assert lease.remaining_seconds() == 48


@pytest.mark.asyncio
@pytest.mark.parametrize("renewing", [False, True])
async def test_late_success_does_not_authorize_work(local_lease, renewing):
    lease, clock, write = local_lease
    if renewing:
        assert await lease.acquire()
        clock.now += 55

    async def late(*args, **kwargs):
        clock.now += 5 if renewing else 61
        return True

    write.side_effect = late
    assert not await lease.acquire()
    assert lease.remaining_seconds() == 0


@pytest.mark.asyncio
async def test_pause_requires_loss_before_fresh_claim(local_lease):
    lease, clock, write = local_lease
    assert await lease.acquire()
    clock.now += 61
    assert lease.remaining_seconds() == 0
    assert not await lease.acquire()
    assert write.await_count == 1
    assert await lease.acquire()


@pytest.mark.asyncio
@pytest.mark.parametrize("renewing", [False, True])
async def test_database_failure_propagates_and_invalidates(local_lease, renewing):
    lease, _, write = local_lease
    if renewing:
        assert await lease.acquire()
    write.side_effect = AutoReconnect("unknown write outcome")
    with pytest.raises(AutoReconnect):
        await lease.acquire()
    assert lease.remaining_seconds() == 0


@pytest.mark.asyncio
async def test_renewal_is_bounded_by_remaining_time(local_lease):
    lease, clock, write = local_lease
    assert await lease.acquire()
    clock.now += 59.98

    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    write.side_effect = hang
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await lease.acquire()
    assert lease.remaining_seconds() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("renewing", [False, True])
async def test_cancel_pending_write(local_lease, renewing):
    lease, _, write = local_lease
    if renewing:
        assert await lease.acquire()
    entered = asyncio.Event()

    async def hang(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    write.side_effect = hang
    pending = asyncio.create_task(lease.acquire())
    await asyncio.wait_for(entered.wait(), 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert lease.remaining_seconds() == 0
    write.side_effect = None
    assert await lease.acquire()


@pytest.mark.asyncio
async def test_concurrent_claims_on_one_handle_are_rejected(local_lease):
    lease, _, write = local_lease
    entered, resume = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        entered.set()
        await resume.wait()
        return True

    write.side_effect = hold
    first = asyncio.create_task(lease.acquire())
    await asyncio.wait_for(entered.wait(), 1)
    try:
        with pytest.raises(RuntimeError, match="concurrent"):
            await lease.acquire()
    finally:
        resume.set()
    assert await first
    assert write.await_count == 1


@pytest.mark.asyncio
async def test_competing_initial_insert_is_not_a_database_outage():
    lease = MongoLease(MagicMock(), "job", "a")
    lease.coll.find_one_and_update = AsyncMock(side_effect=DuplicateKeyError("race"))
    assert not await lease.acquire()
    assert lease.remaining_seconds() == 0


async def expire(mdb):
    """Force server-side expiry, without sleeping or changing the server clock."""
    result = await mdb[LOCKS_COLLECTION].update_one(
        {"_id": "job"}, [{"$set": {"expiresAt": "$$NOW"}}]
    )
    assert result.matched_count == 1


@pytest.mark.asyncio
class TestMongoLease:
    """Requires only a disposable MongoDB 7 instance (test_sd.conftest.mdb)."""

    async def test_one_owner_at_a_time(self, mdb):
        clock = Clock()
        a = MongoLease(mdb, "job", "$a", monotonic=clock)
        b = MongoLease(mdb, "job", "b", monotonic=lambda: 10**10)
        assert await a.acquire()
        coll = mdb[LOCKS_COLLECTION]
        first = await coll.find_one({"_id": "job"})
        assert first["expiresAt"] - first["renewedAt"] == timedelta(seconds=60)
        assert not await b.acquire()
        assert await b.current_owner() == "$a"
        # A slow or fast client cannot dictate the document's wall-clock time.
        clock.now += 30
        await coll.update_one(
            {"_id": "job"},
            [{"$set": {"unrelated": 1, "expiresAt": {"$add": ["$$NOW", 30000]}}}],
        )
        shortened = await coll.find_one({"_id": "job"})
        assert await a.acquire()
        doc = await coll.find_one({"_id": "job"})
        assert doc["owner"] == "$a"
        assert doc["leaseId"] == first["leaseId"]
        assert doc["renewedAt"] >= first["renewedAt"]
        assert doc["expiresAt"] > shortened["expiresAt"]
        assert doc["expiresAt"] == doc["renewedAt"] + timedelta(seconds=60)
        assert doc["unrelated"] == 1
        assert await b.current_owner() == "$a"

    async def test_expired_lease_is_taken_over(self, mdb):
        a = MongoLease(mdb, "job", "a")
        b = MongoLease(mdb, "job", "b")
        assert await a.acquire()
        await expire(mdb)
        assert await a.current_owner() is None
        assert not await a.acquire()  # an expired renewal cannot become a new claim
        assert await b.acquire()
        assert not await a.acquire()
        assert await a.current_owner() == "b"

    async def test_server_expires_lease_even_when_client_clock_stops(self, mdb):
        frozen = Clock()
        a = MongoLease(mdb, "job", "a", ttl_seconds=1, monotonic=frozen)
        b = MongoLease(mdb, "job", "b")
        assert await a.acquire()
        await asyncio.sleep(1.1)
        # A local deadline alone is not proof of ownership.
        assert a.remaining_seconds() == 1
        assert await a.current_owner() is None
        assert not await a.acquire()
        assert await b.acquire()

    async def test_release_only_by_owner(self, mdb):
        a = MongoLease(mdb, "job", "a")
        b = MongoLease(mdb, "job", "b")
        assert await a.acquire()
        await b.release()
        assert await b.current_owner() == "a"
        await a.release()
        await a.release()
        assert a.remaining_seconds() == 0
        assert await b.acquire()

    @pytest.mark.parametrize("existing", [False, True])
    async def test_concurrent_acquire_has_one_winner(self, mdb, existing):
        old = MongoLease(mdb, "job", "old")
        if existing:
            assert await old.acquire()
            await expire(mdb)
        leases = [MongoLease(mdb, "job", f"o{i}") for i in range(10)]
        if existing:
            leases.append(old)
        results = await asyncio.gather(*(lease.acquire() for lease in leases))
        assert results.count(True) == 1
        if existing:
            assert not results[-1]
        assert await leases[0].current_owner() == leases[results.index(True)].owner

    @pytest.mark.parametrize("action", ["renew", "release"])
    async def test_same_owner_aba(self, mdb, action):
        old = MongoLease(mdb, "job", "same")
        other = MongoLease(mdb, "job", "other")
        new = MongoLease(mdb, "job", "same")
        coll = mdb[LOCKS_COLLECTION]
        assert await old.acquire()
        before = await coll.find_one({"_id": "job"})
        assert not await new.acquire()
        await expire(mdb)
        assert await other.acquire()
        await other.release()
        assert await new.acquire()
        after = await coll.find_one({"_id": "job"})
        assert before["leaseId"] != after["leaseId"]
        if action == "renew":
            assert not await old.acquire()
        else:
            await old.release()
        assert await coll.find_one({"_id": "job"}) == after
        assert await new.acquire()

    async def test_expired_release_does_not_delete(self, mdb):
        lease = MongoLease(mdb, "job", "a")
        assert await lease.acquire()
        await expire(mdb)
        await lease.release()
        assert await mdb[LOCKS_COLLECTION].find_one({"_id": "job"}) is not None

    @pytest.mark.parametrize("action", ["renew", "release"])
    async def test_changed_owner_blocks_old_handle(self, mdb, action):
        lease = MongoLease(mdb, "job", "a")
        assert await lease.acquire()
        await mdb[LOCKS_COLLECTION].update_one({"_id": "job"}, {"$set": {"owner": "b"}})
        if action == "renew":
            assert not await lease.acquire()
        else:
            await lease.release()
        assert lease.remaining_seconds() == 0
        assert await lease.current_owner() == "b"

    @pytest.mark.parametrize("renewing", [False, True])
    async def test_delayed_reply_after_takeover(self, mdb, monkeypatch, renewing):
        clock = Clock()
        a = MongoLease(mdb, "job", "a", monotonic=clock)
        b = MongoLease(mdb, "job", "b")
        if renewing:
            assert await a.acquire()
            clock.now += 55
        write = a._write

        async def delayed(*args, **kwargs):
            assert await write(*args, **kwargs)
            await expire(mdb)
            assert await b.acquire()
            clock.now += 6 if renewing else 61
            return True

        monkeypatch.setattr(a, "_write", delayed)
        assert not await a.acquire()
        await a.release()
        assert await b.current_owner() == "b"

    async def test_release_failure_forgets_local_authority(self, mdb, monkeypatch):
        lease = MongoLease(mdb, "job", "a")
        assert await lease.acquire()
        monkeypatch.setattr(
            lease.coll, "delete_one", AsyncMock(side_effect=OperationFailure("failed"))
        )
        with pytest.raises(OperationFailure):
            await lease.release()
        assert lease.remaining_seconds() == 0
        assert not await lease.acquire()

    @pytest.mark.parametrize("renewing", [False, True])
    async def test_cancel_after_server_write(self, mdb, monkeypatch, renewing):
        lease = MongoLease(mdb, "job", "a")
        if renewing:
            assert await lease.acquire()
        applied = asyncio.Event()
        write = lease._write

        async def hold_reply(*args, **kwargs):
            assert await write(*args, **kwargs)
            applied.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(lease, "_write", hold_reply)
            task = asyncio.create_task(lease.acquire())
            await asyncio.wait_for(applied.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert lease.remaining_seconds() == 0
        assert await lease.current_owner() == "a"
        assert not await lease.acquire()  # unknown outcome, even with the same name
        await expire(mdb)
        assert await lease.acquire()

    async def test_cancelled_release_arrives_after_reacquisition(
        self, mdb, monkeypatch
    ):
        lease = MongoLease(mdb, "job", "a")
        assert await lease.acquire()
        delete = lease.coll.delete_one
        sent = asyncio.Event()
        pending = None

        async def delay_delete(query):
            nonlocal pending
            pending = query
            sent.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(lease.coll, "delete_one", delay_delete)
            task = asyncio.create_task(lease.release())
            await asyncio.wait_for(sent.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert lease.remaining_seconds() == 0
        await expire(mdb)
        assert await lease.acquire()
        assert (await delete(pending)).deleted_count == 0
        assert await lease.acquire()
