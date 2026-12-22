import base64
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from structlog.testing import capture_logs

from btrixcloud.models import S3Storage, StorageRef
from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.migrations import ALL_MIGRATIONS, get_sd_version, run_sd_migrations
from btrixcloud.sd.migrations.sd_0001_storage_registry import Migration
from btrixcloud.sd.secrets import SecretBox
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.storage_k8s import StorageSecretSync
from btrixcloud.sd.storage_registry import StorageRegistry, StorageRegistryError
from btrixcloud.storages import StorageOps

ACCESS_KEY = "ADMIN"
SECRET_KEY = "PASSW0RD"


def legacy(
    endpoint, access_endpoint=None, style="virtual", key=ACCESS_KEY, secret=SECRET_KEY
):
    return S3Storage(
        endpoint_url=endpoint,
        endpoint_no_bucket_url=endpoint,
        access_key=key,
        secret_key=secret,
        access_endpoint_url=access_endpoint or endpoint,
        access_addressing_style=style,
        region="",
    )


def fake_storage_ops(mdb, replicas=("backup",), providers=None):
    settings = SettingsStore(mdb, ttl=0)
    registry = StorageRegistry(
        mdb,
        SecretBox(os.urandom(32)),
        settings,
        AuditLog(mdb),
        local_minio_access_path="/data/",
    )
    storages = {
        "default": legacy("http://local-minio:9000/btrix-data/", "/data/", "path"),
        "backup": legacy("https://acct.r2.cloudflarestorage.com/backup/sub/"),
        "old": legacy("https://s3.amazonaws.com/old-bucket/"),
    }
    return SimpleNamespace(
        registry=registry,
        sd_settings=settings,
        default_storages=storages,
        default_primary=StorageRef(name="default"),
        default_replicas=[StorageRef(name=name) for name in replicas],
        helm_s3_providers=providers or {},
    )


def test_registered():
    assert ALL_MIGRATIONS[0].version == 1
    assert isinstance(ALL_MIGRATIONS[0], Migration)


@pytest.mark.asyncio
async def test_imports_roles_and_round_trips(mdb):
    ops = fake_storage_ops(mdb, providers={"backup": "Cloudflare"})
    await mdb["crawls"].insert_one(
        {
            "_id": "c1",
            "files": [
                {
                    "filename": "o/a.wacz",
                    "size": 100,
                    "storage": {"name": "default", "custom": False},
                }
            ],
        }
    )
    await Migration().migrate_up(mdb, storage_ops=ops)

    registry = ops.registry
    default, backup, old = [await registry.get(n) for n in ("default", "backup", "old")]
    assert (default.role, default.status) == ("pool", "active")
    assert (backup.role, backup.status) == ("replica", "active")
    assert (old.role, old.status) == ("pool", "readonly")
    assert backup.prefix == "sub/" and backup.provider == "r2"
    # no s3_provider in Helm: the crawler Secret said "Other", so it still does
    assert default.provider == "other" and default.accessEndpointUrl == "/data/"
    assert (default.usedBytes, default.objectCount) == (100, 1)

    for name, original in ops.default_storages.items():
        rebuilt = registry.get_s3_storage(name)
        assert rebuilt.endpoint_url == original.endpoint_url
        assert rebuilt.access_endpoint_url == original.access_endpoint_url
        assert rebuilt.access_addressing_style == original.access_addressing_style
        assert (rebuilt.access_key, rebuilt.secret_key) == (
            original.access_key,
            original.secret_key,
        )

    system = await ops.sd_settings.get_system()
    assert system.storage.replicaCount == "all"
    assert {"local-minio", "acct.r2.cloudflarestorage.com", "s3.amazonaws.com"} <= set(
        system.security.storageEndpointAllowlist
    )
    # webhooks share privateEndpointAllowlist: storage hosts stay out of it
    assert system.security.privateEndpointAllowlist == []
    assert await mdb["sd_audit_log"].count_documents({"action": "storage.import"}) == 3


@pytest.mark.asyncio
async def test_rerun_keeps_admin_changes(mdb):
    ops = fake_storage_ops(mdb)
    await Migration().migrate_up(mdb, storage_ops=ops)
    await mdb["sd_storage_backends"].update_one(
        {"_id": "old"}, {"$set": {"status": "active", "name": "Renamed"}}
    )
    await Migration().migrate_up(mdb, storage_ops=ops)
    old = await ops.registry.get("old")
    assert (old.status, old.name) == ("active", "Renamed")
    assert await mdb["sd_storage_backends"].count_documents({}) == 3


@pytest.mark.asyncio
async def test_rerun_imports_what_is_missing(mdb):
    ops = fake_storage_ops(mdb)
    await Migration().migrate_up(mdb, storage_ops=ops)
    await mdb["sd_storage_backends"].delete_one({"_id": "old"})
    await mdb["sd_storage_backends"].update_one(
        {"_id": "backup"}, {"$set": {"name": 5}}
    )  # invalid record
    await Migration().migrate_up(mdb, storage_ops=ops)
    assert (await ops.registry.get("old")).status == "readonly"
    assert await mdb["sd_storage_backends"].count_documents({}) == 3


@pytest.mark.asyncio
async def test_no_replicas_means_replica_count_zero(mdb):
    ops = fake_storage_ops(mdb, replicas=())
    await Migration().migrate_up(mdb, storage_ops=ops)
    assert (await ops.sd_settings.get_system()).storage.replicaCount == 0


@pytest.mark.asyncio
async def test_primary_listed_as_replica_stays_writable(mdb):
    ops = fake_storage_ops(mdb, replicas=("default", "backup"))
    await Migration().migrate_up(mdb, storage_ops=ops)
    default = await ops.registry.get("default")
    assert (default.role, default.status) == ("pool", "active")
    assert (await ops.registry.get("backup")).role == "replica"


async def assert_import_refused(mdb, ops, name, *must_say):
    with pytest.raises(RuntimeError) as info:
        await Migration().migrate_up(mdb, storage_ops=ops)
    message = str(info.value)
    assert repr(name) in message
    for text in must_say:
        assert text in message
    # never keys, never the URL from the Helm values (nor a chained error
    # whose message has them)
    for secret in (
        ACCESS_KEY,
        SECRET_KEY,
        "s3cret",
        ops.default_storages[name].endpoint_url,
    ):
        assert secret not in message
    assert info.value.__cause__ is None
    assert info.value.__context__ is None or info.value.__suppress_context__
    # every storage is checked before anything is written
    assert await mdb["sd_storage_backends"].count_documents({}) == 0
    assert await mdb["sd_settings"].count_documents({}) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["key", "secret"])
async def test_empty_keys_stop_the_migration(mdb, field):
    ops = fake_storage_ops(mdb)
    ops.default_storages["old"] = legacy(
        "https://s3.amazonaws.com/old-bucket/", **{field: ""}
    )
    await assert_import_refused(mdb, ops, "old", "access_key or secret_key")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint, reason",
    [
        ("not-a-url", "endpoint_url"),
        ("ftp://host.example/bucket/", "endpoint_url"),
        ("http://local-minio:9000/", "endpoint_url"),
        ("http://local-minio:9000/ab/", "bucket"),
        ("http://user:s3cret@local-minio:9000/btrix-data/", "credentials"),
        ("http://local-minio:9000/btrix-data/bad%20prefix/", "prefix"),
    ],
)
async def test_bad_endpoint_stops_the_migration(mdb, endpoint, reason):
    ops = fake_storage_ops(mdb)
    ops.default_storages["old"] = legacy(endpoint)
    await assert_import_refused(mdb, ops, "old", reason)


@pytest.mark.asyncio
async def test_long_key_error_does_not_show_the_key(mdb):
    ops = fake_storage_ops(mdb)
    long_secret = "S" * 300
    ops.default_storages["old"] = legacy(
        "https://s3.amazonaws.com/old-bucket/", secret=long_secret
    )
    with pytest.raises(RuntimeError, match="secret_key") as info:
        await Migration().migrate_up(mdb, storage_ops=ops)
    assert long_secret not in str(info.value)
    assert await mdb["sd_storage_backends"].count_documents({}) == 0


@pytest.mark.asyncio
async def test_unusable_storage_name_stops_the_migration(mdb):
    ops = fake_storage_ops(mdb)
    ops.default_storages["cs-old"] = ops.default_storages.pop("old")
    with pytest.raises(RuntimeError, match="'cs-old'.*name"):
        await Migration().migrate_up(mdb, storage_ops=ops)
    assert await mdb["sd_storage_backends"].count_documents({}) == 0


@pytest.mark.asyncio
async def test_storage_the_registry_would_serve_differently_stops_the_migration(mdb):
    # "/data" is not the local MinIO path "/data/", so upstream kept "virtual";
    # the registry would store "/data/" and switch to "path"
    ops = fake_storage_ops(mdb)
    ops.default_storages["old"] = legacy(
        "http://local-minio:9000/btrix-data/", "/data", "virtual"
    )
    with pytest.raises(RuntimeError, match="'old'.*access_addressing_style"):
        await Migration().migrate_up(mdb, storage_ops=ops)
    assert await mdb["sd_storage_backends"].count_documents({}) == 0


@pytest.mark.asyncio
async def test_missing_trailing_slash_is_accepted(mdb):
    # upstream adds the "/" itself when it parses endpoint_url
    ops = fake_storage_ops(mdb)
    ops.default_storages["old"] = legacy("https://s3.amazonaws.com/old-bucket")
    await Migration().migrate_up(mdb, storage_ops=ops)
    rebuilt = ops.registry.get_s3_storage("old")
    assert (
        rebuilt.endpoint_url
        == rebuilt.access_endpoint_url
        == "https://s3.amazonaws.com/old-bucket/"
    )


@pytest.mark.asyncio
async def test_runs_through_framework(mdb):
    ops = fake_storage_ops(mdb)
    assert await run_sd_migrations(mdb, storage_ops=ops) == [
        m.version for m in ALL_MIGRATIONS
    ]
    assert await get_sd_version(mdb) == ALL_MIGRATIONS[-1].version
    await ops.registry.refresh()
    assert ops.registry.is_loaded()


# ---- crawler Secret stays what the Helm chart wrote ------------------------

# chart/values.yaml "storages" default (local MinIO)
CHART_DEFAULT = {
    "name": "default",
    "type": "s3",
    "access_key": ACCESS_KEY,
    "secret_key": SECRET_KEY,
    "bucket_name": "btrix-data",
    "endpoint_url": "http://local-minio:9000/",
    "access_endpoint_url": "/data/",
}


def helm_secret(storage):
    """What upstream chart/templates/secrets.yaml wrote as storage-<name>."""
    endpoint = storage.get("endpoint_url") or ""
    return {
        "TYPE": "s3",
        "STORE_ACCESS_KEY": storage.get("access_key") or "",
        "STORE_SECRET_KEY": storage.get("secret_key") or "",
        "STORE_ENDPOINT_URL": (
            f"{endpoint}{storage['bucket_name']}/"
            if storage.get("bucket_name")
            else endpoint
        ),
        "STORE_ENDPOINT_NO_BUCKET_URL": endpoint,
        "STORE_REGION": storage.get("region") or "",
        "STORE_S3_PROVIDER": storage.get("s3_provider") or "Other",
    }


@pytest_asyncio.fixture
async def helm_ops(mdb, tmp_path, monkeypatch):
    """Real StorageOps reading a Helm STORAGES_JSON (registry not refreshed)."""
    monkeypatch.setenv("SD_SECRETS_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("DEPLOY_MODE", "docker")
    monkeypatch.setenv("LOCAL_MINIO_ACCESS_PATH", "/data/")
    # upstream keeps these on the class; isolate tests from each other
    monkeypatch.setattr(StorageOps, "default_storages", {})
    monkeypatch.setattr(StorageOps, "default_replicas", [])
    org_ops = SimpleNamespace(set_default_primary_storage=lambda ref: None)

    def make(storages):
        path = tmp_path / f"storages-{uuid4().hex}.json"
        path.write_text(json.dumps(storages), encoding="utf-8")
        monkeypatch.setenv("STORAGES_JSON", str(path))
        storage_ops = StorageOps(org_ops, None, mdb)
        storage_ops.sd_settings.ttl = 0
        return storage_ops

    return make


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "storage, provider",
    [
        (CHART_DEFAULT, "other"),
        ({**CHART_DEFAULT, "s3_provider": ""}, "other"),
        ({**CHART_DEFAULT, "s3_provider": "Minio"}, "minio"),
        (
            {
                **CHART_DEFAULT,
                "endpoint_url": "https://acct.r2.cloudflarestorage.com/",
                "bucket_name": "archive",
                "access_endpoint_url": "https://files.example.com/",
                "region": "auto",
                "s3_provider": "Cloudflare",
            },
            "r2",
        ),
        (
            {
                **CHART_DEFAULT,
                "endpoint_url": "https://s3.us-west-004.backblazeb2.com/",
                "bucket_name": "archive",
                "access_endpoint_url": None,
            },
            "b2",
        ),
    ],
)
async def test_crawler_secret_matches_helm(mdb, helm_ops, storage, provider):
    ops = helm_ops([storage])
    assert ops.helm_s3_providers == {"default": storage.get("s3_provider")}
    await Migration().migrate_up(mdb, storage_ops=ops)

    backend = ops.registry.get_cached_backend("default")
    assert backend.provider == provider
    s3 = ops.registry.get_s3_storage("default")
    assert StorageSecretSync.secret_data(backend, s3) == helm_secret(storage)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["Wasabi", "Ceph", "DigitalOcean"])
async def test_unknown_helm_provider_stops_the_migration(mdb, helm_ops, value):
    ops = helm_ops([{**CHART_DEFAULT, "s3_provider": value}])
    await assert_import_refused(
        mdb,
        ops,
        "default",
        value,
        "s3_provider",
        "Cloudflare",
        "AWS",
        "Minio",
        "Other",
        "s3_provider: Other",
    )


@pytest.mark.asyncio
async def test_concurrent_import_of_same_storage_is_tolerated(mdb):
    """Another replica's init container created the record between our check
    and our create."""
    ops = fake_storage_ops(mdb)
    registry = ops.registry
    real_create = registry.create
    raced = []

    async def racing_create(data, **kwargs):
        if kwargs["storage_id"] == "backup" and not raced:
            raced.append(True)
            await real_create(data, **kwargs)  # the other replica wins
            raise StorageRegistryError("storage_exists")
        return await real_create(data, **kwargs)

    registry.create = racing_create
    with capture_logs() as logs:
        await Migration().migrate_up(mdb, storage_ops=ops)
    assert raced
    assert {b.id for b in await registry.list()} == {"default", "backup", "old"}
    assert any(
        e["event"] == "sd_storage_import_already_imported"
        and e["log_level"] == "info"
        and e["storage_id"] == "backup"
        for e in logs
    )


@pytest.mark.asyncio
async def test_other_registry_errors_still_stop_the_import(mdb):
    ops = fake_storage_ops(mdb)

    async def broken(data, **kwargs):
        raise StorageRegistryError("storage_invalid")

    ops.registry.create = broken
    with pytest.raises(StorageRegistryError):
        await Migration().migrate_up(mdb, storage_ops=ops)


@pytest.mark.asyncio
async def test_absolute_access_host_is_allowlisted_for_storage_only(mdb):
    ops = fake_storage_ops(mdb)
    ops.default_storages["old"] = legacy(
        "https://s3.amazonaws.com/old-bucket/", "https://cdn.example.com/files/"
    )
    await Migration().migrate_up(mdb, storage_ops=ops)
    await Migration().migrate_up(mdb, storage_ops=ops)  # re-run converges

    security = (await ops.sd_settings.get_system()).security
    assert "cdn.example.com" in security.storageEndpointAllowlist
    assert len(security.storageEndpointAllowlist) == len(
        set(security.storageEndpointAllowlist)
    )
    assert security.privateEndpointAllowlist == []
