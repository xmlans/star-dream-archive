import base64
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pymongo
import pytest
import pytest_asyncio
from fastapi import HTTPException

from btrixcloud.main import startup_ready
from btrixcloud.models import CrawlFile, StorageRef
from btrixcloud.sd.secrets import SecretBox
from btrixcloud.sd.storage_models import StorageBackendIn, StorageBackendUpdate
from btrixcloud.sd.storage_registry import StorageRegistryError
from btrixcloud.storages import (
    REGISTRY_INIT_ATTEMPTS,
    REGISTRY_RETRY_SECONDS,
    StorageOps,
)
from test_sd.conftest import s3_client


def helm_storage(name, bucket, **extra):
    """One entry of STORAGES_JSON, as the Helm chart writes it."""
    return {
        "name": name,
        "type": "s3",
        "access_key": bucket.access_key,
        "secret_key": bucket.secret_key,
        "bucket_name": bucket.bucket,
        "endpoint_url": bucket.endpoint_url,
        **extra,
    }


@pytest_asyncio.fixture
async def make_ops(mdb, s3_bucket, tmp_path, monkeypatch):
    """Build StorageOps like a new process would (registry not refreshed).
    Several calls in one test share the database, like several processes."""
    monkeypatch.setenv("SD_SECRETS_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("DEPLOY_MODE", "docker")
    # upstream keeps these on the class; isolate tests from each other
    monkeypatch.setattr(StorageOps, "default_storages", {})
    monkeypatch.setattr(StorageOps, "default_replicas", [])
    org_ops = SimpleNamespace(set_default_primary_storage=lambda ref: None)

    def make(storages=None):
        path = tmp_path / f"storages-{uuid4().hex}.json"
        path.write_text(
            json.dumps(storages or [helm_storage("default", s3_bucket)]),
            encoding="utf-8",
        )
        monkeypatch.setenv("STORAGES_JSON", str(path))
        storage_ops = StorageOps(org_ops, None, mdb)
        storage_ops.registry.cache_ttl = 0
        storage_ops.sd_settings.ttl = 0
        return storage_ops

    return make


@pytest_asyncio.fixture
async def ops(make_ops):
    return make_ops()


@pytest_asyncio.fixture
async def org(mdb):
    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    return SimpleNamespace(
        id=oid,
        storage=StorageRef(name="default"),
        customStorages={},
        storageReplicas=[],
    )


async def register(ops, storage_id, bucket, **overrides):
    data = {
        "name": storage_id,
        "endpointUrl": bucket.endpoint_url,
        "bucket": bucket.bucket,
        "accessKey": bucket.access_key,
        "secretKey": bucket.secret_key,
    }
    data.update(overrides)
    return await ops.registry.create(StorageBackendIn(**data), storage_id=storage_id)


@pytest.mark.asyncio
async def test_falls_back_to_helm_until_registry_exists(ops, org, s3_bucket):
    await ops.registry.refresh()
    assert not ops.registry.is_loaded()
    s3 = ops.get_org_storage_by_ref(org, StorageRef(name="default"))
    assert s3.endpoint_url.endswith(f"/{s3_bucket.bucket}/")
    assert await ops.select_storage_ref(org, "upload") == org.storage
    assert await ops.select_crawl_storage_ref(org, StorageRef(name="x")) == org.storage
    assert await ops.select_profile_storage_ref(org, None) == org.storage


@pytest.mark.asyncio
async def test_lookups_use_registry(ops, org, s3_bucket, s3_bucket_factory):
    second = await s3_bucket_factory()
    await register(ops, "default", s3_bucket)
    await register(ops, "second", second)

    s3 = ops.get_org_storage_by_ref(org, StorageRef(name="second"))
    assert s3.endpoint_url.endswith(f"/{second.bucket}/")
    assert ops.get_default_s3_storage(StorageRef(name="second")) is s3
    assert {r.name for r in ops.get_available_storages(org)} == {"default", "second"}
    with pytest.raises(KeyError):
        ops.get_org_storage_by_ref(org, StorageRef(name="gone"))
    with pytest.raises(KeyError):
        ops.get_default_s3_storage(StorageRef(name="gone"))


@pytest.mark.asyncio
async def test_uploads_go_to_given_bucket_and_count(
    ops, org, s3_bucket, s3_bucket_factory
):
    second = await s3_bucket_factory()
    await register(ops, "default", s3_bucket)
    await register(ops, "second", second)
    ref = StorageRef(name="second")

    await ops.do_upload_single(
        org, f"{org.id}/uploads/a.txt", b"hello", storage_ref=ref
    )

    async def chunks():
        yield b"x" * 10
        yield b"y" * 5

    assert await ops.do_upload_multipart(
        org, f"{org.id}/uploads/b.txt", chunks(), 1024, storage_ref=ref
    )

    async with s3_client() as client:
        head = await client.head_object(
            Bucket=second.bucket, Key=f"{org.id}/uploads/b.txt"
        )
    assert head["ContentLength"] == 15

    backend = await ops.registry.get("second")
    assert (backend.usedBytes, backend.objectCount) == (20, 2)
    untouched = await ops.registry.get("default")
    assert (untouched.usedBytes, untouched.objectCount) == (0, 0)

    crawl_file = CrawlFile(
        filename=f"{org.id}/uploads/a.txt", hash="h", size=5, storage=ref
    )
    assert await ops.delete_file_object(org, crawl_file)
    backend = await ops.registry.get("second")
    assert (backend.usedBytes, backend.objectCount) == (15, 1)


@pytest.mark.asyncio
async def test_upload_without_ref_goes_to_org_storage(ops, org, s3_bucket):
    await register(ops, "default", s3_bucket)
    await ops.do_upload_single(org, f"{org.id}/c.txt", b"abc")
    async with s3_client() as client:
        head = await client.head_object(Bucket=s3_bucket.bucket, Key=f"{org.id}/c.txt")
    assert head["ContentLength"] == 3
    backend = await ops.registry.get("default")
    assert (backend.usedBytes, backend.objectCount) == (3, 1)


@pytest.mark.asyncio
async def test_failed_multipart_upload_is_not_counted(ops, org, s3_bucket):
    await register(ops, "default", s3_bucket)

    async def broken():
        yield b"x" * 10
        raise OSError("client went away")

    assert not await ops.do_upload_multipart(org, f"{org.id}/d.txt", broken(), 1024)
    backend = await ops.registry.get("default")
    assert (backend.usedBytes, backend.objectCount) == (0, 0)


@pytest.mark.asyncio
async def test_crawl_with_profile_must_use_profile_bucket(
    ops, org, s3_bucket, s3_bucket_factory
):
    second = await s3_bucket_factory()
    await register(ops, "default", s3_bucket)
    await register(ops, "second", second, priority=-1)

    assert await ops.select_crawl_storage_ref(
        org, StorageRef(name="second")
    ) == StorageRef(name="second")
    assert await ops.select_crawl_storage_ref(org, None) == StorageRef(name="default")

    await ops.registry.update("second", StorageBackendUpdate(status="readonly"))
    with pytest.raises(HTTPException) as info:
        await ops.select_crawl_storage_ref(org, StorageRef(name="second"))
    assert info.value.detail == "storage_unavailable"


@pytest.mark.asyncio
async def test_profile_browser_bucket_is_stable(ops, org, s3_bucket, s3_bucket_factory):
    second = await s3_bucket_factory()
    await register(ops, "default", s3_bucket)
    await register(ops, "second", second, priority=5)

    # new profile: the org's original storage while it is writable
    assert await ops.select_profile_storage_ref(org, None) == StorageRef(name="default")
    # based on an existing profile: that profile's bucket
    assert await ops.select_profile_storage_ref(
        org, StorageRef(name="second")
    ) == StorageRef(name="second")

    await ops.registry.update("default", StorageBackendUpdate(status="readonly"))
    assert await ops.select_profile_storage_ref(org, None) == StorageRef(name="second")
    with pytest.raises(HTTPException) as info:
        await ops.select_profile_storage_ref(org, StorageRef(name="default"))
    assert (info.value.status_code, info.value.detail) == (400, "storage_unavailable")


@pytest.mark.asyncio
async def test_no_writable_bucket(ops, org, s3_bucket):
    await register(ops, "default", s3_bucket, status="readonly")
    with pytest.raises(HTTPException) as info:
        await ops.select_storage_ref(org, "upload")
    assert info.value.status_code == 400 and info.value.detail == "storage_full"


@pytest.mark.asyncio
async def test_crawl_storage_recorded_once(ops, mdb):
    await mdb["crawls"].insert_one({"_id": "crawl-1"})
    await ops.record_crawl_storage("crawl-1", StorageRef(name="a"))
    await ops.record_crawl_storage("crawl-1", StorageRef(name="b"))
    assert await ops.get_recorded_crawl_storage("crawl-1") == StorageRef(name="a")
    assert await ops.get_recorded_crawl_storage("crawl-2") is None


# ---- before the first refresh of a process ------------------------------------


@pytest.mark.asyncio
async def test_selection_waits_for_first_refresh(make_ops, org, s3_bucket):
    writer = make_ops()
    # the initialised registry says the Helm default bucket is readonly
    await register(writer, "default", s3_bucket, status="readonly")

    fresh = make_ops()  # a new process: registry not refreshed yet
    assert not fresh.registry.has_refreshed()
    calls = [
        lambda: fresh.select_storage_ref(org, "upload"),
        lambda: fresh.select_crawl_storage_ref(org, None),
        lambda: fresh.select_crawl_storage_ref(org, StorageRef(name="default")),
        lambda: fresh.select_profile_storage_ref(org, None),
        lambda: fresh.select_profile_storage_ref(org, StorageRef(name="default")),
    ]
    for call in calls:
        with pytest.raises(HTTPException) as info:
            await call()
        assert (info.value.status_code, info.value.detail) == (
            503,
            "storage_registry_not_ready",
        )

    await fresh.registry.refresh()
    with pytest.raises(HTTPException) as info:
        await fresh.select_storage_ref(org, "upload")
    assert (info.value.status_code, info.value.detail) == (400, "storage_full")


@pytest.mark.asyncio
async def test_usage_counted_before_first_refresh(make_ops, org, s3_bucket):
    writer = make_ops()
    await register(writer, "default", s3_bucket)

    fresh = make_ops()
    assert not fresh.registry.has_refreshed()
    # lookups before the first refresh use the Helm storages (same bucket)
    await fresh.do_upload_single(org, f"{org.id}/a.txt", b"hello")

    async def chunks():
        yield b"z" * 7

    assert await fresh.do_upload_multipart(org, f"{org.id}/b.txt", chunks(), 1024)
    await fresh.inc_storage_usage(StorageRef(name="default"), 100, 1)
    backend = await writer.registry.get("default")
    assert (backend.usedBytes, backend.objectCount) == (112, 3)

    crawl_file = CrawlFile(
        filename=f"{org.id}/a.txt", hash="h", size=5, storage=StorageRef(name="default")
    )
    assert await fresh.delete_file_object(org, crawl_file)
    backend = await writer.registry.get("default")
    assert (backend.usedBytes, backend.objectCount) == (107, 2)
    assert not fresh.registry.has_refreshed()


@pytest.mark.asyncio
async def test_usage_skips_custom_and_unknown_storages(ops, s3_bucket):
    await register(ops, "default", s3_bucket)
    await ops.inc_storage_usage(StorageRef(name="default", custom=True), 50, 1)
    await ops.inc_storage_usage(StorageRef(name="unknown"), 50, 1)
    backend = await ops.registry.get("default")
    assert (backend.usedBytes, backend.objectCount) == (0, 0)
    assert await ops.registry.get_optional("unknown") is None


@pytest.mark.asyncio
async def test_usage_update_failure_does_not_fail_the_write(
    ops, org, s3_bucket, monkeypatch
):
    await register(ops, "default", s3_bucket)

    async def mongo_down(*args, **kwargs):
        raise pymongo.errors.ServerSelectionTimeoutError("mongo is down")

    monkeypatch.setattr(ops.registry, "inc_used", mongo_down)

    async def chunks():
        yield b"q" * 4

    # the object is stored, so the upload must still report success
    assert await ops.do_upload_multipart(org, f"{org.id}/e.txt", chunks(), 1024)
    await ops.do_upload_single(org, f"{org.id}/f.txt", b"abc")
    crawl_file = CrawlFile(
        filename=f"{org.id}/f.txt", hash="h", size=3, storage=StorageRef(name="default")
    )
    assert await ops.delete_file_object(org, crawl_file)


# ---- protected buckets, secrets, refresh loop ---------------------------------


@pytest.mark.asyncio
async def test_helm_defaults_are_protected(make_ops, s3_bucket):
    ops = make_ops(
        [
            helm_storage("main", s3_bucket, is_default_primary=True),
            helm_storage("backup", s3_bucket, is_default_replica=True),
            helm_storage("backup-2", s3_bucket, is_default_replica=True),
            helm_storage("old", s3_bucket),
        ]
    )
    assert ops.registry.protected_ids == {"main", "backup", "backup-2"}

    await register(ops, "backup", s3_bucket)
    await register(ops, "old", s3_bucket)
    with pytest.raises(StorageRegistryError) as info:
        await ops.registry.delete("backup")
    assert info.value.code == "storage_protected"
    await ops.registry.delete("old")


class FakeSecretSync:
    def __init__(self):
        self.ensure_all_calls = 0
        self.ensured = []

    async def ensure_all(self, registry):
        self.ensure_all_calls += 1
        return 0

    async def ensure(self, backend, s3):
        self.ensured.append((backend.id, s3.endpoint_url))
        return True


@pytest.mark.asyncio
async def test_secret_sync_only_once_registry_is_loaded(ops, s3_bucket):
    sync = FakeSecretSync()
    ops.secret_sync = sync

    await ops.init_registry(sync_secrets=True)  # uninitialised database
    assert sync.ensure_all_calls == 0
    await ops.ensure_storage_secret(StorageRef(name="default"))
    assert sync.ensured == []

    await register(ops, "default", s3_bucket)
    await ops.init_registry()
    assert sync.ensure_all_calls == 0
    await ops.init_registry(sync_secrets=True)
    assert sync.ensure_all_calls == 1

    await ops.ensure_storage_secret(StorageRef(name="default", custom=True))
    await ops.ensure_storage_secret(StorageRef(name="gone"))
    await ops.ensure_storage_secret(StorageRef(name="default"))
    assert sync.ensured == [("default", f"{s3_bucket.endpoint_url}{s3_bucket.bucket}/")]


class StopLoop(Exception):
    pass


@pytest.mark.asyncio
async def test_refresh_loop_retries_quickly_until_first_refresh(ops, monkeypatch):
    ops.registry.cache_ttl = 10
    real_refresh = ops.registry.refresh
    calls = 0

    async def flaky_refresh():
        nonlocal calls
        calls += 1
        if calls in (1, 2, 4):
            raise pymongo.errors.ServerSelectionTimeoutError("mongo is down")
        await real_refresh()

    monkeypatch.setattr(ops.registry, "refresh", flaky_refresh)
    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)
        if len(delays) == 5:
            raise StopLoop()

    with pytest.raises(StopLoop):
        await ops.run_registry_refresh_loop(sleep=fake_sleep)
    # failures before the first refresh retry fast; afterwards the cache ttl
    assert delays == [REGISTRY_RETRY_SECONDS] * 2 + [10] * 3
    assert REGISTRY_RETRY_SECONDS == 2
    assert calls == 5


@pytest.mark.asyncio
async def test_bg_job_registry_init_retries_then_succeeds(ops, monkeypatch):
    real_refresh = ops.registry.refresh
    calls = 0

    async def flaky_refresh():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise pymongo.errors.ServerSelectionTimeoutError("mongo is down")
        await real_refresh()

    monkeypatch.setattr(ops.registry, "refresh", flaky_refresh)
    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    await ops.init_registry_with_retry(sleep=fake_sleep)
    assert calls == 3
    assert delays == [REGISTRY_RETRY_SECONDS] * 2
    assert ops.registry.has_refreshed()


@pytest.mark.asyncio
async def test_bg_job_registry_init_gives_up_loudly(ops, monkeypatch):
    calls = 0

    async def down():
        nonlocal calls
        calls += 1
        raise pymongo.errors.ServerSelectionTimeoutError("mongo is down")

    monkeypatch.setattr(ops.registry, "refresh", down)
    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    with pytest.raises(pymongo.errors.ServerSelectionTimeoutError):
        await ops.init_registry_with_retry(attempts=4, sleep=fake_sleep)
    assert calls == 4
    assert delays == [REGISTRY_RETRY_SECONDS] * 3
    assert not ops.registry.has_refreshed()
    assert REGISTRY_INIT_ATTEMPTS == 30


@pytest.mark.asyncio
async def test_secret_sync_is_a_no_op_in_docker_mode(ops, s3_bucket):
    assert ops.secret_sync is None  # make_ops runs in DEPLOY_MODE=docker
    await register(ops, "default", s3_bucket)
    await ops.init_registry(sync_secrets=True)
    assert ops.registry.is_loaded()
    await ops.ensure_storage_secret(StorageRef(name="default"))

    async def stop(_seconds):
        raise StopLoop()

    with pytest.raises(StopLoop):
        await ops.run_registry_refresh_loop(sync_secrets=True, sleep=stop)


@pytest.mark.asyncio
async def test_healthz_startup_waits_for_db_and_first_registry_refresh(ops):
    assert not startup_ready({"inited": False}, ops)
    assert not startup_ready({"inited": True}, ops)
    await ops.registry.refresh()
    assert not startup_ready({"inited": False}, ops)
    assert startup_ready({"inited": True}, ops)


@pytest.mark.asyncio
async def test_healthz_startup_waits_for_first_secret_sync(ops, s3_bucket):
    sync = FakeSecretSync()
    ops.secret_sync = sync
    await register(ops, "default", s3_bucket)

    await ops.init_registry()  # refreshed, but no sync requested
    assert ops.registry.is_loaded()
    assert not startup_ready({"inited": True}, ops)

    class Failing(FakeSecretSync):
        async def ensure_all(self, registry):
            raise RuntimeError("k8s api down")

    ops.secret_sync = Failing()
    with pytest.raises(RuntimeError):
        await ops.init_registry(sync_secrets=True)
    assert not startup_ready({"inited": True}, ops)

    ops.secret_sync = sync
    await ops.init_registry(sync_secrets=True)
    assert startup_ready({"inited": True}, ops)
    assert not startup_ready({"inited": False}, ops)


@pytest.mark.asyncio
async def test_healthz_startup_does_not_wait_for_sync_when_nothing_to_sync(ops):
    # k8s mode, but the registry is not initialised (legacy Helm fallback)
    ops.secret_sync = FakeSecretSync()
    await ops.init_registry(sync_secrets=True)
    assert ops.registry.has_refreshed() and not ops.registry.is_loaded()
    assert startup_ready({"inited": True}, ops)


@pytest.mark.asyncio
async def test_bg_job_exits_with_error_when_registry_never_loads(monkeypatch):
    from structlog.testing import capture_logs

    from btrixcloud import main_bg

    async def down(*_args, **_kwargs):
        raise pymongo.errors.ServerSelectionTimeoutError("mongo://user:pw@host")

    storage_ops = SimpleNamespace(init_registry_with_retry=down)
    bg_job_ops = SimpleNamespace(storage_ops=storage_ops)
    tools = [None] * 18
    tools[9] = bg_job_ops
    monkeypatch.setattr(main_bg, "init_ops", lambda: tuple(tools))
    monkeypatch.setattr(main_bg, "init_logging", lambda: None)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")

    with capture_logs() as logs:
        code = await main_bg.main()
    assert code == main_bg.ExitCode.ERROR
    failed = [e for e in logs if e["event"] == "bg_job_failed"]
    assert len(failed) == 1
    assert failed[0]["error_type"] == "ServerSelectionTimeoutError"
    assert "pw" not in str(failed[0])


@pytest.mark.asyncio
async def test_secret_sync_refreshes_once_for_a_bucket_added_elsewhere(
    make_ops, s3_bucket, s3_bucket_factory
):
    first, second = make_ops(), make_ops()
    await register(first, "default", s3_bucket)
    await second.init_registry()  # a bg job: loads once
    sync = FakeSecretSync()
    second.secret_sync = sync

    extra = await s3_bucket_factory()
    await register(first, "extra", extra)
    await second.ensure_storage_secret(StorageRef(name="extra"))
    assert [name for name, _ in sync.ensured] == ["extra"]


@pytest.mark.asyncio
async def test_orphaned_file_deletion_uses_the_files_own_bucket(
    ops, org, s3_bucket, s3_bucket_factory
):
    second = await s3_bucket_factory()
    await register(ops, "default", s3_bucket)
    await register(ops, "second", second)
    ref = StorageRef(name="second")
    key = f"{org.id}/seed/a.txt"
    await ops.do_upload_single(org, key, b"hello", storage_ref=ref)

    assert await ops.delete_file_from_default_storage(key, ref, 5)

    async with s3_client() as client:
        listed = await client.list_objects_v2(Bucket=second.bucket, Prefix=key)
    assert listed.get("KeyCount", 0) == 0
    backend = await ops.registry.get("second")
    assert (backend.usedBytes, backend.objectCount) == (0, 0)

    # no recorded storage: the default primary, as before
    await ops.do_upload_single(org, key, b"hi")
    assert await ops.delete_file_from_default_storage(key)
    # custom storages are unreachable once the org is gone
    assert not await ops.delete_file_from_default_storage(
        key, StorageRef(name="x", custom=True)
    )


@pytest.mark.asyncio
async def test_not_ready_when_no_record_can_be_decrypted(
    make_ops, mdb, s3_bucket, s3_bucket_factory, monkeypatch
):
    from structlog.testing import capture_logs

    writer = make_ops()
    await register(writer, "default", s3_bucket)
    second = await s3_bucket_factory()
    await register(writer, "second", second)

    # another process with a different SD_SECRETS_KEY
    reader = make_ops()
    reader.registry.box = SecretBox(os.urandom(32))
    with capture_logs() as logs:
        await reader.init_registry()
    assert reader.registry.has_refreshed() and reader.registry.none_readable()
    assert not startup_ready({"inited": True}, reader)
    events = [e["event"] for e in logs]
    assert events.count("sd_storage_decrypt_failed") == 2
    assert "sd_storage_none_readable" in events
    assert "KEY" not in str(logs).replace("SD_SECRETS_KEY", "")

    # a key that opens some records: ready again; each failure is logged
    await writer.registry.coll.update_one(
        {"_id": "second"}, {"$set": {"secretKeyEnc": "garbage"}}
    )
    with capture_logs() as logs:
        await writer.init_registry()
    assert startup_ready({"inited": True}, writer)
    assert [e["event"] for e in logs].count("sd_storage_decrypt_failed") == 1
