"""Star Dream periodic worker entry point for Kubernetes."""

import asyncio
import os
import secrets
import socket
import sys
import time
from pathlib import Path

import structlog

from .logger import init_logging
from .db import await_db_and_migrations
from .ops import init_ops
from .sd.agent_finish import recover_agent_finishes
from .sd.dedupe import run_dedupe_queue
from .sd.locks import MongoLease
from .sd.media_storage import MediaStorage
from .sd.media_uploads import MediaUploads
from .sd.portal import refresh_portal
from .sd.runtime import DeployMode, get_deploy_mode
from .sd.scheduler import run_scheduler_tick
from .sd.storage_jobs import reencrypt_secrets, storage_jobs
from .sd.upload_sessions import UploadSessionStore
from .sd.worker_bg import docker_worker_jobs
from .sd.worker_jobs import (
    WORKER_LEASE,
    JobRunner,
    PeriodicJob,
    WorkerContext,
    check_leadership,
    run_as_leader,
)
from .utils import register_exit_handler

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)
HEARTBEAT_PATH = "/tmp/sd-worker-heartbeat"
HEARTBEAT_SECONDS = 30.0
LEASE_TTL_SECONDS = 60.0


def worker_owner() -> str:
    """Human-readable process label. The lease carries a separate random ID."""
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"


async def cleanup_agent_uploads(ctx: WorkerContext) -> None:
    """Clean expired sessions independently of scheduling and dispatch."""
    ops = ctx.storage_ops
    await ops.registry.refresh()
    check_leadership()
    await UploadSessionStore(
        ctx.mdb, ops.sd_settings, storage_ops=ops
    ).cleanup_expired_sessions()
    check_leadership()
    await MediaUploads(ctx.mdb, MediaStorage(ctx.mdb, ops)).cleanup()


def build_jobs(deploy_mode: DeployMode | None = None) -> list[PeriodicJob]:
    """Register periodic jobs here as more phases are added."""
    mode = get_deploy_mode() if deploy_mode is None else deploy_mode
    jobs = [
        *storage_jobs(),
        PeriodicJob("portal-refresh", 10, refresh_portal),
        PeriodicJob("agent-upload-cleanup", 3600, cleanup_agent_uploads),
        PeriodicJob("agent-finish-recovery", 15, recover_agent_finishes),
        PeriodicJob("scheduler", 3, run_scheduler_tick, jitter_seconds=0),
    ]
    if mode == DeployMode.DOCKER:
        jobs.extend(docker_worker_jobs())
        jobs.append(PeriodicJob("dedupe-index", 10, run_dedupe_queue, jitter_seconds=0))
    return jobs


async def write_heartbeats(
    path: str,
    *,
    interval: float = HEARTBEAT_SECONDS,
    sleep=asyncio.sleep,
    clock=time.time,
) -> None:
    """Publish liveness, including while this worker is on standby."""
    tmp = Path(path + ".tmp")
    while True:
        try:
            tmp.write_text(str(int(clock())), encoding="ascii")
            os.replace(tmp, path)
        except OSError:
            logger.warning("sd_worker_heartbeat_failed")
        await sleep(interval)


async def leader_work(ctx: WorkerContext, jobs: list[PeriodicJob]) -> None:
    """Try rotation immediately on takeover, then run all periodic loops."""
    check_leadership()
    try:
        await reencrypt_secrets(ctx)
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("sd_worker_initial_reencrypt_failed")
    check_leadership()
    await JobRunner(ctx, jobs).run_forever()


async def main() -> int:
    """Wait for both migration sets before participating in leader election."""
    init_logging()
    deploy_mode = get_deploy_mode()
    if deploy_mode != DeployMode.DOCKER and not os.environ.get(
        "KUBERNETES_SERVICE_HOST"
    ):
        logger.critical(
            "kubernetes_not_detected", unstructured_message="Worker requires Kubernetes"
        )
        return 1
    register_exit_handler()
    ops = init_ops()
    ctx = WorkerContext(
        org_ops=ops[0],
        base_crawl_ops=ops[2],
        crawl_ops=ops[3],
        page_ops=ops[5],
        coll_ops=ops[6],
        storage_ops=ops[8],
        background_job_ops=ops[9],
        user_manager=ops[11],
        crawl_manager=ops[15],
        mdb=ops[17],
    )
    try:
        await await_db_and_migrations(ctx.mdb, {"inited": False})
        try:
            await ctx.storage_ops.init_registry_with_retry()
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("sd_worker_registry_init_failed")
            return 1
        if ctx.storage_ops.registry.none_readable():
            logger.critical("sd_storage_registry_unreadable")
            return 1
        lease = MongoLease(
            ctx.mdb, WORKER_LEASE, worker_owner(), ttl_seconds=LEASE_TTL_SECONDS
        )
        async with asyncio.TaskGroup() as group:
            group.create_task(
                ctx.storage_ops.run_registry_refresh_loop(sync_secrets=False)
            )
            group.create_task(
                write_heartbeats(os.environ.get("SD_WORKER_HEARTBEAT", HEARTBEAT_PATH))
            )
            group.create_task(
                run_as_leader(lease, lambda: leader_work(ctx, build_jobs(deploy_mode)))
            )
    finally:
        ops[16].close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
