"""Tests for the Star Dream migration runner."""

import pytest

from btrixcloud.sd.migrations import (
    VERSION_COLLECTION,
    SdMigration,
    get_sd_version,
    latest_sd_version,
    run_sd_migrations,
    sd_migrations_pending,
    set_sd_version,
)


class RecordingMigration(SdMigration):
    """Appends its version to a shared list when run."""

    def __init__(self, version: int, log: list, fail: bool = False):
        self.version = version
        self.name = f"m{version}"
        self.log = log
        self.fail = fail

    async def migrate_up(self, mdb, **ops):
        if self.fail:
            raise RuntimeError(f"boom {self.version}")
        self.log.append((self.version, ops.get("marker")))


@pytest.mark.asyncio
async def test_fresh_db_version_is_zero(mdb):
    assert await get_sd_version(mdb) == 0


@pytest.mark.asyncio
async def test_runs_all_in_order_and_records_version(mdb):
    log: list = []
    migrations = [RecordingMigration(1, log), RecordingMigration(2, log)]

    applied = await run_sd_migrations(mdb, migrations, marker="x")

    assert applied == [1, 2]
    assert log == [(1, "x"), (2, "x")]
    assert await get_sd_version(mdb) == 2


@pytest.mark.asyncio
async def test_second_run_skips_applied(mdb):
    log: list = []
    migrations = [RecordingMigration(1, log), RecordingMigration(2, log)]
    await run_sd_migrations(mdb, migrations)
    log.clear()

    applied = await run_sd_migrations(mdb, migrations + [RecordingMigration(3, log)])

    assert applied == [3]
    assert log == [(3, None)]
    assert await get_sd_version(mdb) == 3


@pytest.mark.asyncio
async def test_failure_stops_and_keeps_last_good_version(mdb):
    log: list = []
    migrations = [
        RecordingMigration(1, log),
        RecordingMigration(2, log, fail=True),
        RecordingMigration(3, log),
    ]

    with pytest.raises(RuntimeError, match="boom 2"):
        await run_sd_migrations(mdb, migrations)

    assert log == [(1, None)]
    assert await get_sd_version(mdb) == 1


@pytest.mark.asyncio
async def test_version_stored_outside_upstream_version_collection(mdb):
    await mdb["version"].insert_one({"version": "0060"})
    await run_sd_migrations(mdb, [RecordingMigration(1, [])])

    assert await mdb["version"].count_documents({}) == 1
    assert VERSION_COLLECTION == "sd_version"
    assert await mdb[VERSION_COLLECTION].count_documents({}) == 1


@pytest.mark.asyncio
async def test_rejects_unsorted_or_duplicate_versions(mdb):
    with pytest.raises(ValueError):
        await run_sd_migrations(
            mdb, [RecordingMigration(2, []), RecordingMigration(1, [])]
        )
    with pytest.raises(ValueError):
        await run_sd_migrations(
            mdb, [RecordingMigration(1, []), RecordingMigration(1, [])]
        )
    with pytest.raises(ValueError):
        await run_sd_migrations(mdb, [RecordingMigration(0, [])])


@pytest.mark.asyncio
async def test_pending(mdb):
    migrations = [RecordingMigration(1, []), RecordingMigration(2, [])]
    assert latest_sd_version(migrations) == 2
    assert latest_sd_version([]) == 0
    assert await sd_migrations_pending(mdb, migrations) is True
    await run_sd_migrations(mdb, migrations)
    assert await sd_migrations_pending(mdb, migrations) is False


@pytest.mark.asyncio
async def test_recorded_version_never_goes_down(mdb):
    # A slow concurrent runner finishing an older migration must not lower
    # the version a faster runner already recorded.
    await set_sd_version(mdb, 2)
    await set_sd_version(mdb, 1)
    assert await get_sd_version(mdb) == 2
