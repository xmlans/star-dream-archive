from types import SimpleNamespace

import pytest

from btrixcloud.background_jobs import BackgroundJobOps
from btrixcloud.models import BaseFile, StorageRef
from btrixcloud.sd.migrations import (
    ALL_MIGRATIONS,
    get_sd_version,
    run_sd_migrations,
    set_sd_version,
)
from btrixcloud.sd.migrations.sd_0001_storage_registry import Migration as Sd0001
from btrixcloud.sd.migrations.sd_0002_replica_takeover import Migration


class FakeCrawlManager:
    def __init__(self):
        self.cron_calls = []

    async def ensure_file_replication_cron_job_exists(self, replicas_configured=False):
        self.cron_calls.append(replicas_configured)

    async def ensure_cleanup_seed_file_cron_job_exists(self):
        return None

    async def ensure_retry_stuck_uploads_cron_job_exists(self):
        return None


def test_registered_after_0001():
    versions = [m.version for m in ALL_MIGRATIONS]
    assert versions == sorted(versions)
    assert isinstance(ALL_MIGRATIONS[0], Sd0001)
    assert any(isinstance(m, Migration) for m in ALL_MIGRATIONS)
    assert Migration.version > Sd0001.version


@pytest.mark.asyncio
async def test_removes_the_upstream_cron(mdb):
    manager = FakeCrawlManager()
    await Migration().migrate_up(mdb, crawl_manager=manager)
    assert manager.cron_calls == [False]
    await Migration().migrate_up(mdb)  # no k8s: nothing to remove


@pytest.mark.asyncio
async def test_runs_after_0001(mdb):
    await set_sd_version(mdb, Sd0001.version)
    manager = FakeCrawlManager()
    applied = await run_sd_migrations(
        mdb, migrations=[Sd0001(), Migration()], crawl_manager=manager
    )
    assert applied == [Migration.version]
    assert await get_sd_version(mdb) == Migration.version


@pytest.mark.asyncio
async def test_upstream_replica_jobs_stop_after_takeover(sd_ops, sd_org):
    manager = FakeCrawlManager()
    jobs = SimpleNamespace(
        storage_ops=sd_ops,
        crawl_manager=manager,
        create_delete_replica_job=None,  # calling it would fail the test
        create_copy_replicas_job=None,
    )
    sd_ops.default_replicas.append(StorageRef(name="backup"))
    sd_org.storageReplicas = [StorageRef(name="backup")]
    file = BaseFile(
        filename="o/a.wacz", hash="h", size=1, storage=StorageRef(name="default")
    )

    assert not await sd_ops.sd_replication_enabled()
    await BackgroundJobOps.ensure_cron_jobs_exist(jobs)
    assert manager.cron_calls == [True]  # before sd_0002: upstream as before

    await set_sd_version(sd_ops.registry.mdb, Migration.version)
    assert await sd_ops.sd_replication_enabled()
    await BackgroundJobOps.ensure_cron_jobs_exist(jobs)
    assert manager.cron_calls == [True, False]
    assert await BackgroundJobOps.create_delete_replica_jobs(
        jobs, sd_org, file, "c1", "crawl"
    ) == {"added": True, "ids": []}
    assert await BackgroundJobOps.create_copy_replicas_jobs(jobs) is None
