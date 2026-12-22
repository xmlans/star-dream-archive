"""Periodic jobs of the Star Dream worker (design 1.2).

Contract other phases build on (do not rename):

- ``PeriodicJob(name, interval_seconds, run)``: ``run(ctx)`` does one round
  of work; the worker calls it again ``interval_seconds`` (plus a little
  jitter) after the previous round finished.
- ``WorkerContext`` carries the database and the ops objects.
- ``main_worker.build_jobs`` returns the list of jobs. A phase adds its job
  by appending one ``PeriodicJob`` there.

A failing round is logged and recorded and never stops the other jobs. The
last round of every job is kept in ``sd_worker_job_runs``, so after a restart
a job waits for the rest of its interval instead of running at once.
Leadership is advisory. Cancellation cannot undo an in-flight external write.
"""

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..utils import dt_now
from .locks import MongoLease

if TYPE_CHECKING:
    from ..colls import CollectionOps
    from ..crawls import CrawlOps
    from ..orgs import OrgOps
    from ..storages import StorageOps

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

RUNS_COLLECTION = "sd_worker_job_runs"
STATE_COLLECTION = "sd_worker_state"
WORKER_LEASE = "sd-worker"
MAX_DEFAULT_JITTER_SECONDS = 60.0
ERROR_TEXT_LIMIT = 500


@dataclass
class WorkerContext:  # pylint: disable=too-many-instance-attributes
    """What a job gets: the database and the ops objects of the worker."""

    mdb: AsyncIOMotorDatabase
    storage_ops: "StorageOps"
    org_ops: "OrgOps"
    coll_ops: "CollectionOps"
    crawl_ops: "CrawlOps"
    page_ops: Any = None
    base_crawl_ops: Any = None
    background_job_ops: Any = None
    user_manager: Any = None
    crawl_manager: Any = None


@dataclass
class PeriodicJob:
    """One periodic job. Keep ``run`` idempotent: a round can be cut short
    by a restart or a lost lease and simply runs again later."""

    name: str
    interval_seconds: float
    run: Callable[[WorkerContext], Awaitable[None]]
    jitter_seconds: float | None = None
    timeout_seconds: float | None = None

    @property
    def max_jitter(self) -> float:
        """Upper bound of the random delay added to each wait."""
        if self.jitter_seconds is not None:
            return max(self.jitter_seconds, 0.0)
        return min(self.interval_seconds * 0.1, MAX_DEFAULT_JITTER_SECONDS)


async def load_state(mdb: AsyncIOMotorDatabase, key: str) -> dict[str, Any]:
    """A job's own saved progress (empty if none)."""
    doc = await mdb[STATE_COLLECTION].find_one({"_id": key}) or {}
    doc.pop("_id", None)
    return doc


async def save_state(
    mdb: AsyncIOMotorDatabase, key: str, values: dict[str, Any]
) -> None:
    """Merge ``values`` into a job's saved progress."""
    check_leadership()
    await mdb[STATE_COLLECTION].update_one({"_id": key}, {"$set": values}, upsert=True)


class JobRunner:
    """Runs every job in its own loop until cancelled."""

    # pylint: disable=too-many-arguments
    def __init__(
        self,
        ctx: WorkerContext,
        jobs: list[PeriodicJob],
        *,
        clock: Callable[[], datetime] = dt_now,
        rng: random.Random | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ):
        names = [job.name for job in jobs]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate worker job names: {names}")
        self.ctx = ctx
        self.jobs = list(jobs)
        self.clock = clock
        self.rng = rng or random.Random()
        self.sleep = sleep
        self.runs = ctx.mdb[RUNS_COLLECTION]

    def jitter(self, job: PeriodicJob) -> float:
        """Random extra wait, so jobs and workers do not run in lockstep."""
        return self.rng.uniform(0, job.max_jitter)

    async def initial_delay(self, job: PeriodicJob) -> float:
        """Wait before the first round: the rest of the interval since the
        last recorded round, plus jitter."""
        try:
            last = await self.runs.find_one({"_id": job.name}, {"finishedAt": 1})
        # pylint: disable=broad-exception-caught
        except Exception:
            logger.exception("sd_worker_job_runs_unreadable", job=job.name)
            last = None
        jitter = self.jitter(job)
        if not last or not last.get("finishedAt"):
            return jitter
        elapsed = (self.clock() - last["finishedAt"]).total_seconds()
        return max(job.interval_seconds - elapsed, 0.0) + jitter

    async def run_once(self, job: PeriodicJob) -> bool:
        """One round; never raises (except cancellation). True if it worked."""
        check_leadership()
        started = self.clock()
        start = time.monotonic()
        ok, error = True, None
        try:
            if job.timeout_seconds:
                await asyncio.wait_for(job.run(self.ctx), job.timeout_seconds)
            else:
                await job.run(self.ctx)
        # pylint: disable=broad-exception-caught
        except Exception as exc:
            ok = False
            error = f"{type(exc).__name__}: {exc}"[:ERROR_TEXT_LIMIT]
            logger.exception(
                "sd_worker_job_failed",
                job=job.name,
                unstructured_message=f"Worker job {job.name} failed",
            )
        try:
            check_leadership()
            await self.runs.update_one(
                {"_id": job.name},
                {
                    "$set": {
                        "startedAt": started,
                        "finishedAt": self.clock(),
                        "ok": ok,
                        "error": error,
                        "durationMs": int((time.monotonic() - start) * 1000),
                    },
                    "$inc": {"runs": 1, "failures": 0 if ok else 1},
                },
                upsert=True,
            )
        # pylint: disable=broad-exception-caught
        except Exception:
            logger.exception("sd_worker_job_record_failed", job=job.name)
        return ok

    async def _loop(self, job: PeriodicJob) -> None:
        delay = await self.initial_delay(job)
        while True:
            await self.sleep(delay)
            await self.run_once(job)
            delay = job.interval_seconds + self.jitter(job)

    async def run_forever(self) -> None:
        """Run all jobs until cancelled."""
        tasks = [
            asyncio.create_task(self._loop(job), name=f"sd-job-{job.name}")
            for job in self.jobs
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@dataclass
class _Term:
    lease: MongoLease
    active: bool = True


_term: ContextVar[_Term | None] = ContextVar("sd_worker_term", default=None)


def check_leadership() -> None:
    """Cooperative checkpoint before worker mutations, also in child tasks.

    Outside a leader loop this is a no-op. A pause after this check can
    still race a takeover. Use conditional updates and idempotent effects.
    """
    term = _term.get()
    if term and (not term.active or term.lease.remaining_seconds() <= 0):
        raise asyncio.CancelledError("worker lease expired")


async def _run_work(term: _Term, work: Callable[[], Coroutine[Any, Any, None]]) -> None:
    token = _term.set(term)
    try:
        check_leadership()
        await work()
    finally:
        _term.reset(token)


async def _acquire(lease: MongoLease, renewing: bool) -> bool:
    try:
        if renewing:
            remaining = lease.remaining_seconds()
            if remaining <= 0:
                return False
            async with asyncio.timeout(remaining):
                held = await lease.acquire()
        else:
            held = await lease.acquire()
        return held and lease.remaining_seconds() > 0
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("sd_worker_lease_error", owner=lease.owner)
        return False


async def _drain(task: asyncio.Task, lease: MongoLease) -> None:
    """Finish local cleanup before giving up a lease we may still own."""
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error(
            "sd_worker_jobs_crashed", owner=lease.owner, error=type(error).__name__
        )
    with suppress(Exception):
        async with asyncio.timeout(5):
            await lease.release()


async def run_as_leader(
    lease: MongoLease,
    work: Callable[[], Coroutine[Any, Any, None]],
    *,
    renew_seconds: float = 20.0,
    standby_seconds: float = 10.0,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """Run work under an advisory lease. Drain old work before competing again.

    Request latency consumes the grant. Renew by halfway through the remaining
    budget, including after delayed replies. A stalled event loop cannot cancel
    tasks during the stall. Each downstream operation still needs replay safety.
    """
    standby = False
    while True:
        if not await _acquire(lease, False):
            if not standby:
                logger.info("sd_worker_standby", owner=lease.owner)
                standby = True
            await sleep(standby_seconds)
            continue

        standby = False
        term = _Term(lease)
        logger.info("sd_worker_leader", owner=lease.owner)
        task = asyncio.create_task(_run_work(term, work), name="sd-leader-work")
        try:
            while True:
                await sleep(min(renew_seconds, lease.remaining_seconds() / 2))
                if task.done() or not await _acquire(lease, True):
                    break
        finally:
            term.active = False
            cleanup = asyncio.create_task(_drain(task, lease))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
        logger.warning("sd_worker_lease_lost", owner=lease.owner)
        await sleep(standby_seconds)
