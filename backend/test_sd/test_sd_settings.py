from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.settings import SettingsStore


@pytest.mark.asyncio
async def test_defaults_when_empty(mdb):
    system = await SettingsStore(mdb).get_system()
    assert system.storage.highWatermarkPercent == 90
    assert system.storage.nominalUnlimitedBytes == 1024**4
    assert system.storage.replicaCount == 0
    assert system.security.privateEndpointAllowlist == []
    assert system.security.requireHttpsForAgents is True


@pytest.mark.asyncio
async def test_update_merges_and_validates(mdb):
    store = SettingsStore(mdb)
    await store.update_system({"storage": {"highWatermarkPercent": 80}})
    await store.update_system({"storage": {"replicaCount": "all"}})
    system = await store.get_system()
    assert system.storage.highWatermarkPercent == 80
    assert system.storage.replicaCount == "all"

    with pytest.raises(ValidationError):
        await store.update_system({"storage": {"highWatermarkPercent": 10}})
    with pytest.raises(ValidationError):
        await store.update_system({"storage": {"replicaCount": -1}})


@pytest.mark.asyncio
async def test_cache_ttl(mdb):
    now = [0.0]
    store = SettingsStore(mdb, ttl=10, clock=lambda: now[0])
    await store.get_system()
    await mdb["sd_settings"].update_one(
        {"_id": "system"},
        {"$set": {"storage": {"highWatermarkPercent": 70}}},
        upsert=True,
    )
    assert (await store.get_system()).storage.highWatermarkPercent == 90
    now[0] = 11
    assert (await store.get_system()).storage.highWatermarkPercent == 70


@pytest.mark.asyncio
async def test_defaults_inserted_once_and_allowlist(mdb, monkeypatch):
    store = SettingsStore(mdb)
    await store.ensure_system_defaults({"replicaCount": "all"})
    await store.ensure_system_defaults({"replicaCount": 0})
    await store.add_to_allowlist(["local-minio"])
    await store.add_to_allowlist(["local-minio", " MinIO ", ""])

    system = await store.get_system()
    assert system.storage.replicaCount == "all"
    assert sorted(system.security.privateEndpointAllowlist) == ["local-minio", "minio"]

    monkeypatch.setenv("SD_SSRF_ALLOWLIST", "Host.K3D.internal, 10.0.0.0/8")
    assert set(await store.effective_allowlist()) == {
        "local-minio",
        "minio",
        "host.k3d.internal",
        "10.0.0.0/8",
    }


@pytest.mark.asyncio
async def test_audit_record(mdb):
    actor = SimpleNamespace(id=uuid4(), email="admin@example.com")
    await AuditLog(mdb).record(
        "storage.create", "r2", actor=actor, details={"bucket": "b"}
    )
    await AuditLog(mdb).record("storage.import", "default")

    docs = await mdb["sd_audit_log"].find({}).sort("ts", 1).to_list(None)
    assert [d["action"] for d in docs] == ["storage.create", "storage.import"]
    assert docs[0]["actorId"] == actor.id
    assert docs[0]["actorEmail"] == "admin@example.com"
    assert docs[0]["details"] == {"bucket": "b"}
    assert docs[1]["actorId"] is None


@pytest.mark.asyncio
async def test_audit_masks_secret_looking_details(mdb):
    await AuditLog(mdb).record(
        "storage.update",
        "r2",
        details={
            "bucket": "b",
            "secretKey": "s3cr3t",
            "accessKey": "AKIA",
            "botToken": "123:abc",
            "nested": {"password": "pw", "region": "auto"},
        },
    )
    doc = await mdb["sd_audit_log"].find_one({})
    assert doc["details"] == {
        "bucket": "b",
        "secretKey": "***",
        "accessKey": "***",
        "botToken": "***",
        "nested": {"password": "***", "region": "auto"},
    }


@pytest.mark.asyncio
async def test_create_sd_indexes_is_idempotent(mdb):
    await create_sd_indexes(mdb)
    await create_sd_indexes(mdb)
    crawl_indexes = await mdb["crawls"].index_information()
    assert {"sd_files_storage", "sd_qa_files_storage"} <= set(crawl_indexes)
    org_indexes = await mdb["organizations"].index_information()
    assert {"sd_org_storage", "sd_org_replicas", "sd_org_policy_storage"} <= set(
        org_indexes
    )
    assert "sd_profile_storage" in await mdb["profiles"].index_information()
    assert "sd_upload_storage" in await mdb["file_uploads"].index_information()
    coll_indexes = await mdb["collections"].index_information()
    assert {"sd_thumb_storage", "sd_index_storage"} <= set(coll_indexes)


@pytest.mark.asyncio
async def test_storage_allowlist_is_separate_from_webhook_allowlist(mdb, monkeypatch):
    monkeypatch.setenv("SD_SSRF_ALLOWLIST", "helm.internal")
    store = SettingsStore(mdb)
    await store.add_to_allowlist(["shared.internal"])
    await store.add_to_storage_allowlist(["Minio.Internal", "minio.internal", ""])

    assert set(await store.effective_allowlist()) == {
        "helm.internal",
        "shared.internal",
    }
    assert set(await store.storage_allowlist()) == {
        "helm.internal",
        "shared.internal",
        "minio.internal",
    }
