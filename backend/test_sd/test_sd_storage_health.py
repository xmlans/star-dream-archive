import asyncio
from datetime import timedelta

import pytest

from btrixcloud.sd.storage_admin import StorageAdmin
from btrixcloud.sd.storage_api import init_sd_storage_api
from btrixcloud.sd.storage_health import (
    HEALTH_LOG_LIMIT,
    clear_presigned,
    compute_health,
    health_due,
    record_health,
)
from btrixcloud.sd.storage_models import (
    HealthLogEntry,
    ProbeResult,
    ProbeStep,
    StorageBackendIn,
    StorageBackendUpdate,
    StorageHealth,
    StorageStatus,
)
from btrixcloud.sd.storage_registry import StorageRegistryError
from btrixcloud.utils import dt_now
from test_sd.asgi import make_client

SECRET = "SECRETEXAMPLEVALUE5678"


def log(*oks):
    now = dt_now()
    return [
        HealthLogEntry(at=now - timedelta(minutes=len(oks) - i), ok=ok, ms=1)
        for i, ok in enumerate(oks)
    ]


@pytest.mark.parametrize(
    "oks, health",
    [
        ((), StorageHealth.UNKNOWN),
        ((True,), StorageHealth.OK),
        ((True, True), StorageHealth.OK),
        ((False,), StorageHealth.DEGRADED),
        ((False, False), StorageHealth.DEGRADED),
        ((False, False, False), StorageHealth.FAILED),
        ((True, False, False, False), StorageHealth.FAILED),
        ((False, False, False, True), StorageHealth.DEGRADED),
        ((False, True, True), StorageHealth.DEGRADED),
        ((False, True, True, True), StorageHealth.OK),
        ((True, False, True), StorageHealth.DEGRADED),
    ],
)
def test_compute_health(oks, health):
    assert compute_health(log(*oks)) == health


class SeqProbe:
    """Answers ok/failed in the given order (then keeps the last answer)."""

    def __init__(self, *oks):
        self.oks = list(oks)
        self.calls = []

    async def __call__(self, target, policy, *, write=True, resolver=None):
        self.calls.append((target, write))
        ok = self.oks.pop(0) if len(self.oks) > 1 else self.oks[0]
        step = ProbeStep(
            step="write" if write else "read",
            ok=ok,
            ms=7,
            error=None if ok else "timeout",
        )
        return ProbeResult(ok=ok, steps=[step], error=step.error)


async def make_bucket(registry, storage_id="a", **extra):
    data = {
        "name": storage_id,
        "endpointUrl": "https://s3.test/",
        "bucket": "bucket-" + storage_id,
        "accessEndpointUrl": "https://cdn.test/",
        "accessKey": "AKIAEXAMPLEKEY1234",
        "secretKey": SECRET,
        **extra,
    }
    return await registry.create(StorageBackendIn(**data), storage_id=storage_id)


@pytest.mark.asyncio
async def test_health_due(registry):
    backend = await make_bucket(registry)
    now = dt_now()
    assert health_due(backend, 5, now)
    backend.healthLog = [HealthLogEntry(at=now - timedelta(minutes=4), ok=True, ms=1)]
    assert not health_due(backend, 5, now)
    assert health_due(backend, 5, now + timedelta(minutes=1))
    backend.status = StorageStatus.DISABLED
    assert not health_due(backend, 5, now + timedelta(hours=1))


@pytest.mark.asyncio
async def test_failed_bucket_clears_its_signed_urls(registry):
    await make_bucket(registry, "a")
    presigned = registry.mdb["presigned_urls"]
    await presigned.insert_many(
        [
            {"_id": "f1", "storage": "a"},
            {"_id": "f2", "storage": "b"},
            {"_id": "f3"},  # signed before 1B, bucket unknown
        ]
    )
    for _ in range(2):
        health = await record_health(
            registry, "a", HealthLogEntry(at=dt_now(), ok=False, ms=1, error="timeout")
        )
        assert health == StorageHealth.DEGRADED
    assert await presigned.count_documents({}) == 3

    health = await record_health(
        registry, "a", HealthLogEntry(at=dt_now(), ok=False, ms=1)
    )
    assert health == StorageHealth.FAILED
    assert [d["_id"] async for d in presigned.find({})] == ["f2"]
    assert registry.get_cached_backend("a").health == StorageHealth.FAILED
    assert await clear_presigned(registry.mdb, "b") == 1


@pytest.mark.asyncio
async def test_concurrent_health_matches_last_entries(registry):
    await make_bucket(registry, "a")
    await asyncio.gather(
        *(
            record_health(registry, "a", HealthLogEntry(at=dt_now(), ok=False, ms=1))
            for _ in range(5)
        )
    )
    backend = await registry.get("a")
    assert len(backend.healthLog) == 5
    assert backend.health == compute_health(backend.healthLog) == StorageHealth.FAILED


@pytest.mark.asyncio
async def test_health_log_is_capped(registry):
    await make_bucket(registry, "a")
    for _ in range(HEALTH_LOG_LIMIT + 5):
        await record_health(registry, "a", HealthLogEntry(at=dt_now(), ok=True, ms=1))
    backend = await registry.get("a")
    assert len(backend.healthLog) == HEALTH_LOG_LIMIT
    with pytest.raises(StorageRegistryError):
        await record_health(
            registry, "gone", HealthLogEntry(at=dt_now(), ok=True, ms=1)
        )


@pytest.mark.asyncio
async def test_check_health_probes_by_status(registry):
    await make_bucket(registry, "a")
    await make_bucket(registry, "r", status="readonly")
    await make_bucket(registry, "d", status="disabled")
    probe = SeqProbe(True)
    admin = StorageAdmin(registry, registry.settings, probe=probe)

    out = await admin.check_health("a")
    assert out.probe.ok and out.storage.health == StorageHealth.OK
    assert out.storage.healthLog[-1].ms == 7
    target, write = probe.calls[-1]
    assert write and target.secret_key == SECRET
    assert target.access_endpoint_url == "https://cdn.test/"

    await admin.check_health("r")
    assert probe.calls[-1][1] is False  # read-only probe

    with pytest.raises(StorageRegistryError) as err:
        await admin.check_health("d")
    assert err.value.code == "storage_disabled"
    with pytest.raises(StorageRegistryError) as err:
        await admin.check_health("nope")
    assert err.value.status == 404


@pytest.mark.asyncio
async def test_check_health_api(registry):
    await make_bucket(registry, "a")
    probe = SeqProbe(False)
    admin = StorageAdmin(registry, registry.settings, probe=probe)
    client = make_client(init_sd_storage_api, admin)

    for expected in ("degraded", "degraded", "failed"):
        resp = await client.post("/api/sd/storages/a/check-health")
        assert resp.status_code == 200, resp.text
        assert resp.json()["storage"]["health"] == expected
    body = resp.json()
    assert body["probe"] == {
        "ok": False,
        "steps": [{"step": "write", "ok": False, "ms": 7, "error": "timeout"}],
        "error": "timeout",
    }
    assert SECRET not in resp.text and "secretKeyEnc" not in resp.text

    other = make_client(init_sd_storage_api, admin, superuser=False)
    assert (await other.post("/api/sd/storages/a/check-health")).status_code == 403
    missing = await client.post("/api/sd/storages/nope/check-health")
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_changing_keys_or_access_url_clears_signed_urls(registry):
    await make_bucket(registry, "a")
    presigned = registry.mdb["presigned_urls"]
    admin = StorageAdmin(registry, registry.settings, probe=SeqProbe(True))

    await presigned.insert_one({"_id": "f1", "storage": "a"})
    await admin.update("a", StorageBackendUpdate(name="renamed"))
    assert await presigned.count_documents({}) == 1  # name only: kept

    await admin.update("a", StorageBackendUpdate(accessKey="AKIANEWKEY12345678"))
    assert await presigned.count_documents({}) == 0

    await presigned.insert_one({"_id": "f2", "storage": "a"})
    await admin.update("a", StorageBackendUpdate(accessAddressingStyle="path"))
    assert await presigned.count_documents({}) == 0
