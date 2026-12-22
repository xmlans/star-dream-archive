"""Periodic storage work for the Star Dream worker."""

from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime
from uuid import UUID

import structlog

from ..utils import dt_now
from .cron import CronError, last_fire
from .storage_admin import StorageAdmin
from .storage_health import health_due
from .storage_ops_runner import StorageOpsRunner
from .storage_ops_service import StorageOpsService
from .storage_registry import ReencryptResult, StorageRegistryError
from .storage_replicas import ReplicaStore
from .storage_replication import Replicator
from .storage_verify import FileChecks
from .worker_jobs import (
    STATE_COLLECTION,
    PeriodicJob,
    WorkerContext,
    check_leadership,
    load_state,
)

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

QUICK_CHECK_STATE = "quickCheck"
HEALTH_JOB_TIMEOUT = 300.0


async def check_storage_health(
    ctx: WorkerContext,
    *,
    admin: StorageAdmin | None = None,
    now: datetime | None = None,
) -> int:
    """Probe due buckets, including those missing from the decrypted cache."""
    registry = ctx.storage_ops.registry
    settings = ctx.storage_ops.sd_settings
    interval = (await settings.get_system()).storage.healthIntervalMinutes
    admin = admin or StorageAdmin(registry, settings)
    now = now or dt_now()
    checked = 0
    for backend in sorted(await registry.list(), key=lambda b: b.id):
        if not health_due(backend, interval, now):
            continue
        check_leadership()
        try:
            await admin.check_health(backend.id)
        except StorageRegistryError as exc:
            if exc.code not in ("storage_not_found", "storage_disabled"):
                raise
            continue
        checked += 1
    return checked


async def recount_storage_usage(ctx: WorkerContext) -> None:
    """Recompute primary usage and replica byte counters."""
    registry = ctx.storage_ops.registry
    check_leadership()
    await registry.recount_usage()
    check_leadership()
    await ReplicaStore(ctx.mdb).recount_bytes(registry.coll)


async def replicate_files(ctx: WorkerContext) -> None:
    """Copy and reconcile replicas within one worker slice."""
    ops = ctx.storage_ops
    check_leadership()
    stats = await Replicator(ctx.mdb, ops.registry, ops.sd_settings).run_slice()
    counts = asdict(stats)
    if any(counts.values()):
        logger.info("sd_replication_round", **counts)


async def run_storage_ops(ctx: WorkerContext) -> None:
    """Progress queued migrations and integrity checks."""
    ops = ctx.storage_ops
    check_leadership()
    await StorageOpsRunner(ctx.mdb, ops.registry, ops.sd_settings).run_slice()


async def schedule_quick_checks(
    ctx: WorkerContext, *, now: datetime | None = None
) -> list[UUID]:
    """Queue only the latest UTC occurrence. The first poll sets a baseline."""
    cron = (await ctx.storage_ops.sd_settings.get_system()).storage.quickCheckCron
    now = now or dt_now()
    if now.utcoffset() is None:
        raise ValueError("the worker clock must be timezone-aware")
    try:
        fire = last_fire(cron, now.astimezone(UTC))
    except CronError:
        logger.warning("sd_quick_check_cron_invalid", cron=cron)
        return []
    previous = (await load_state(ctx.mdb, QUICK_CHECK_STATE)).get("lastFire")
    if previous is not None and fire <= previous:
        return []

    created: list[UUID] = []
    if previous is not None:
        check_leadership()
        # The service derives a stable ID per bucket and occurrence, so a
        # crash before advancing the cursor can safely replay this batch.
        service = StorageOpsService(ctx.mdb, ctx.storage_ops.registry)
        created = await service.schedule_quick_checks(fire=fire)

    # A delayed response from an older round must not rewind lastFire.
    check_leadership()
    await ctx.mdb[STATE_COLLECTION].update_one(
        {"_id": QUICK_CHECK_STATE}, {"$max": {"lastFire": fire}}, upsert=True
    )
    if previous is not None:
        await FileChecks(ctx.mdb).prune_stale()
    return created


async def run_pending_deletes(ctx: WorkerContext) -> None:
    """Clean up delayed file deletes and deleted organizations' prefixes."""
    ops = ctx.storage_ops
    await ops.registry.refresh()
    check_leadership()
    await ops.pending_deletes.process_due(ops.registry)
    check_leadership()
    await ops.org_cleanups.run_due(ops.registry)


async def reencrypt_secrets(ctx: WorkerContext) -> ReencryptResult | None:
    """Rotate secrets while a previous key remains configured."""
    registry = ctx.storage_ops.registry
    if not registry.box.has_previous:
        return None
    check_leadership()
    result = await registry.reencrypt_all()
    logger.info("sd_secrets_reencrypt_done", **asdict(result))
    return result


def _discard_result(
    action: Callable[[WorkerContext], Awaitable[object]],
) -> Callable[[WorkerContext], Awaitable[None]]:
    """Adapt a result-returning operation to PeriodicJob.run."""

    async def run(ctx: WorkerContext) -> None:
        await action(ctx)

    return run


def storage_jobs() -> list[PeriodicJob]:
    """Storage schedules in seconds, measured from the end of each round."""
    return [
        PeriodicJob(
            "storage-health",
            60,
            _discard_result(check_storage_health),
            timeout_seconds=HEALTH_JOB_TIMEOUT,
        ),
        PeriodicJob("storage-usage-recount", 86400, recount_storage_usage),
        PeriodicJob("storage-replication", 60, replicate_files),
        PeriodicJob("storage-ops", 5, run_storage_ops, jitter_seconds=1),
        PeriodicJob(
            "storage-quick-check-schedule", 300, _discard_result(schedule_quick_checks)
        ),
        PeriodicJob("storage-pending-deletes", 600, run_pending_deletes),
        PeriodicJob("secrets-reencrypt", 21600, _discard_result(reencrypt_secrets)),
    ]
