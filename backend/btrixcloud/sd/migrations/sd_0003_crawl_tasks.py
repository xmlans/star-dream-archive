"""sd_0003: backfill ``sd_crawl_tasks`` for active crawls in k8s mode (design 3).

No btrixcloud.models import here (see the package docstring).
"""

import os
from typing import Any
from uuid import uuid4

import structlog
import pymongo.errors
from motor.motor_asyncio import AsyncIOMotorDatabase

from ...utils import dt_now
from . import SdMigration

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

# Matches btrixcloud.models.RUNNING_AND_WAITING_STATES without importing models.
RUNNING_AND_WAITING_STATES = (
    "paused",
    "paused_storage_quota_reached",
    "paused_time_quota_reached",
    "paused_org_readonly",
    "paused_rate_limit_time_reached",
    "starting",
    "waiting_capacity",
    "waiting_org_limit",
    "waiting_dedupe_index",
    "running",
    "pending-wait",
    "generate-wacz",
    "uploading-wacz",
    "rate-limited",
)


class Migration(SdMigration):  # pylint: disable=too-few-public-methods
    """Backfill active crawls into ``sd_crawl_tasks`` on k8s deployments."""

    version = 3
    name = "crawl_tasks"

    # pylint: disable=too-many-locals
    async def migrate_up(self, mdb: AsyncIOMotorDatabase, **ops: Any) -> None:
        if os.environ.get("DEPLOY_MODE", "k8s").strip().lower() != "k8s":
            logger.info(
                "sd_0003_skipped_non_k8s",
                unstructured_message="Skipping sd_crawl_tasks backfill outside k8s mode",
            )
            return

        crawls = mdb["crawls"]
        tasks = mdb["sd_crawl_tasks"]
        now = dt_now()
        inserted = 0

        cursor = crawls.find(
            {
                "type": {"$in": ["crawl", None]},
                "state": {"$in": list(RUNNING_AND_WAITING_STATES)},
            }
        )
        async for doc in cursor:
            crawl_id = doc["_id"]
            if await tasks.find_one({"crawlId": crawl_id}, {"_id": 1}):
                continue
            started = doc.get("started") or now
            task_doc = {
                "_id": uuid4(),
                "crawlId": crawl_id,
                "qaSourceCrawlId": None,
                "oid": doc["oid"],
                "cid": doc.get("cid"),
                "type": "crawl",
                "priority": 0,
                "state": "running",
                "waitReason": None,
                "requirements": {
                    "browserWindows": int(doc.get("browserWindows") or 1),
                    "needsProfile": bool(doc.get("profileid")),
                    "dedupe": bool(doc.get("dedupeCollId")),
                    "qa": False,
                    "proxy": bool(doc.get("proxyId")),
                    "regions": [],
                    "nodeId": None,
                },
                "executor": "k8s",
                "nodeId": None,
                "storageId": doc.get("sdStorage"),
                "lease": None,
                "attempt": 1,
                "maxAttempts": 3,
                "lastSeq": 0,
                "desired": {"pause": False, "stop": False, "cancel": False},
                "queuedAt": started,
                "assignedAt": started,
                "startedAt": started,
                "finishedAt": None,
                "lastProgressAt": None,
                "nextAttemptAt": None,
                "history": [
                    {"at": now, "state": "running", "reason": "sd_0003_backfill"}
                ],
            }
            try:
                await tasks.insert_one(task_doc)
                inserted += 1
            except pymongo.errors.DuplicateKeyError:
                continue

        qa_cursor = crawls.find(
            {
                "type": {"$in": ["crawl", None]},
                "qa.state": {"$in": list(RUNNING_AND_WAITING_STATES)},
            }
        )
        async for doc in qa_cursor:
            qa = doc.get("qa") or {}
            qa_id = qa.get("id")
            if not qa_id:
                continue
            if await tasks.find_one({"crawlId": qa_id}, {"_id": 1}):
                continue
            started = qa.get("started") or now
            qa_doc = {
                "_id": uuid4(),
                "crawlId": qa_id,
                "qaSourceCrawlId": doc["_id"],
                "oid": doc["oid"],
                "cid": doc.get("cid"),
                "type": "qa",
                "priority": 0,
                "state": "running",
                "waitReason": None,
                "requirements": {
                    "browserWindows": 1,
                    "needsProfile": False,
                    "dedupe": False,
                    "qa": True,
                    "proxy": False,
                    "regions": [],
                    "nodeId": None,
                },
                "executor": "k8s",
                "nodeId": None,
                "storageId": None,
                "lease": None,
                "attempt": 1,
                "maxAttempts": 3,
                "lastSeq": 0,
                "desired": {"pause": False, "stop": False, "cancel": False},
                "queuedAt": started,
                "assignedAt": started,
                "startedAt": started,
                "finishedAt": None,
                "lastProgressAt": None,
                "nextAttemptAt": None,
                "history": [
                    {"at": now, "state": "running", "reason": "sd_0003_backfill"}
                ],
            }
            try:
                await tasks.insert_one(qa_doc)
                inserted += 1
            except pymongo.errors.DuplicateKeyError:
                continue

        logger.info("sd_0003_backfill_done", inserted=inserted)
