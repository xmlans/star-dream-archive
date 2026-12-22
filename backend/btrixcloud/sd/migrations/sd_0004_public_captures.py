"""Schedule a full portal backfill. Indexes are created on each startup."""

from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase

from . import SdMigration


class Migration(SdMigration):
    version = 4
    name = "public_captures"

    async def migrate_up(self, mdb: AsyncIOMotorDatabase, **ops: Any) -> None:
        await mdb["sd_worker_state"].update_one(
            {"_id": "portal-reconcile"}, {"$set": {"day": ""}}, upsert=True
        )
