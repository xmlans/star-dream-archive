"""sd_0002: the sd-worker takes over file replication (design 2.8, 12).

Deletes upstream's ``replicate-files-cron`` CronJob. Replicas that
upstream's rclone jobs made are not listed here: the worker's first
replication pass finds them (same name and size -> ``copied``) and hashes
them (-> ``verified``), so this migration stays quick however many files
exist. Once this version is recorded, upstream's copy and per-file replica
delete jobs are no longer created (``StorageOps.sd_replication_enabled``).

No btrixcloud.models import here (see the package docstring).
"""

from typing import Any

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

from . import SdMigration

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)


class Migration(SdMigration):  # pylint: disable=too-few-public-methods
    """Hand replication over to the sd-worker."""

    version = 2
    name = "replica_takeover"

    async def migrate_up(self, mdb: AsyncIOMotorDatabase, **ops: Any) -> None:
        crawl_manager = ops.get("crawl_manager")
        if crawl_manager is None:
            logger.info(
                "sd_replica_cron_skipped",
                unstructured_message="No crawl manager: no replication CronJob to remove",
            )
            return
        # False deletes the CronJob (a missing one is fine)
        await crawl_manager.ensure_file_replication_cron_job_exists(False)
        logger.info(
            "sd_replica_cron_removed",
            unstructured_message=(
                "Upstream replication CronJob removed; the sd-worker replicates files"
            ),
        )
