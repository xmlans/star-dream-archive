"""Star Dream Archive database migrations.

Kept apart from upstream migrations (``btrixcloud/migrations``) so the two
numbering schemes never collide when upstream releases are merged. The current
version lives in its own collection, ``sd_version``: upstream reads
``version`` with an unfiltered ``find_one()``, so no other document may be
added there.

Migrations are listed explicitly in ``ALL_MIGRATIONS`` in ascending order.
A failing migration stops the run and is re-raised; the recorded version stays
at the last migration that finished.
"""

from collections.abc import Sequence
from typing import Any

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

VERSION_COLLECTION = "sd_version"
VERSION_DOC_ID = "stardream"


class SdMigration:  # pylint: disable=too-few-public-methods
    """One Star Dream migration. Subclasses set ``version`` and ``name``."""

    version: int = 0
    name: str = ""

    async def migrate_up(self, mdb: AsyncIOMotorDatabase, **ops: Any) -> None:
        """Apply the migration. Must be safe to re-run."""
        raise NotImplementedError


async def get_sd_version(mdb: AsyncIOMotorDatabase) -> int:
    """Return the last applied Star Dream migration version (0 if none)."""
    doc = await mdb[VERSION_COLLECTION].find_one({"_id": VERSION_DOC_ID})
    return int(doc["version"]) if doc else 0


async def set_sd_version(mdb: AsyncIOMotorDatabase, version: int) -> None:
    """Record ``version`` as the last applied migration.

    ``$max`` keeps the stored version from going down when two migration
    runners overlap and the slower one finishes an older migration last.
    """
    await mdb[VERSION_COLLECTION].update_one(
        {"_id": VERSION_DOC_ID}, {"$max": {"version": version}}, upsert=True
    )


def _validate(migrations: Sequence[SdMigration]) -> None:
    versions = [m.version for m in migrations]
    if any(v <= 0 for v in versions):
        raise ValueError(f"Star Dream migration versions must be > 0: {versions}")
    if versions != sorted(versions) or len(set(versions)) != len(versions):
        raise ValueError(
            f"Star Dream migration versions must be unique and ascending: {versions}"
        )


def latest_sd_version(migrations: Sequence[SdMigration] | None = None) -> int:
    """Highest version in ``migrations`` (defaults to ``ALL_MIGRATIONS``)."""
    migrations = ALL_MIGRATIONS if migrations is None else migrations
    return migrations[-1].version if migrations else 0


async def sd_migrations_pending(
    mdb: AsyncIOMotorDatabase, migrations: Sequence[SdMigration] | None = None
) -> bool:
    """True if the database is behind the latest known migration."""
    return await get_sd_version(mdb) < latest_sd_version(migrations)


async def run_sd_migrations(
    mdb: AsyncIOMotorDatabase,
    migrations: Sequence[SdMigration] | None = None,
    **ops: Any,
) -> list[int]:
    """Apply every migration newer than the recorded version, in order.

    ``ops`` are passed through to each migration (storage_ops, org_ops, ...).
    Returns the versions that were applied.
    """
    migrations = ALL_MIGRATIONS if migrations is None else migrations
    _validate(migrations)

    current = await get_sd_version(mdb)
    applied: list[int] = []

    for migration in migrations:
        if migration.version <= current:
            continue

        logger.info(
            "sd_migration_running",
            version=migration.version,
            migration_name=migration.name,
            unstructured_message=(
                f"Running Star Dream migration {migration.version} {migration.name}"
            ),
        )
        await migration.migrate_up(mdb, **ops)
        await set_sd_version(mdb, migration.version)
        applied.append(migration.version)

    if applied:
        logger.info("sd_migrations_done", applied=applied)

    return applied


# Imported here, after SdMigration is defined, because each migration module
# imports SdMigration from this package. Keep ascending.
# pylint: disable=wrong-import-position,cyclic-import
from .sd_0001_storage_registry import Migration as Sd0001  # noqa: E402
from .sd_0002_replica_takeover import Migration as Sd0002  # noqa: E402
from .sd_0003_crawl_tasks import Migration as Sd0003  # noqa: E402
from .sd_0004_public_captures import Migration as Sd0004  # noqa: E402

ALL_MIGRATIONS: list[SdMigration] = [Sd0001(), Sd0002(), Sd0003(), Sd0004()]
