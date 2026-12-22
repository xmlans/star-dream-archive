import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI

from btrixcloud.sd.storage_admin import StorageAdmin, StorageProbeFailed
from btrixcloud.sd.storage_api import init_sd_storage_api
from btrixcloud.sd.storage_models import (
    ProbeResult,
    ProbeStep,
    StorageBackendIn,
    StorageBackendUpdate,
    StorageTestIn,
)
from btrixcloud.sd.storage_registry import StorageRegistryError

ADMIN = SimpleNamespace(id=uuid4(), email="admin@example.com")
OK = ProbeResult(ok=True, steps=[ProbeStep(step="address", ok=True, ms=1)])
BAD = ProbeResult(
    ok=False,
    steps=[ProbeStep(step="write", ok=False, ms=1, error="auth_failed")],
    error="auth_failed",
)


class FakeProbe:
    def __init__(self, result=OK):
        self.result = result
        self.calls = []

    async def __call__(self, target, policy, *, write=True, resolver=None):
        self.calls.append((target, write))
        return self.result


class FakeSync:
    def __init__(self, busy=False):
        self.busy = busy
        self.ensured = []
        self.removed = []

    async def ensure(self, backend, s3, force=False):
        self.ensured.append((backend.id, s3.secret_key, force))
        return True

    async def jobs_using(self, storage_id):
        return self.busy

    async def remove(self, storage_id):
        self.removed.append(storage_id)


def make_in(name="Main", **overrides):
    data = {
        "name": name,
        "endpointUrl": "https://s3.test/",
        "bucket": "bucket-" + name.lower(),
        "accessKey": "AKIAEXAMPLEKEY1234",
        "secretKey": "SECRETEXAMPLEVALUE5678",
    }
    data.update(overrides)
    return StorageBackendIn(**data)


@pytest.mark.asyncio
async def test_create_probes_then_stores_and_syncs(registry):
    probe, sync = FakeProbe(), FakeSync()
    admin = StorageAdmin(registry, registry.settings, secret_sync=sync, probe=probe)
    out = await admin.create(make_in(), ADMIN)

    assert out.id == "main" and out.locked is False
    assert out.secretKeyMasked == "SECR…5678"
    assert "SECRETEXAMPLEVALUE5678" not in out.model_dump_json()
    target, write = probe.calls[0]
    assert write is True and target.secret_key == "SECRETEXAMPLEVALUE5678"
    assert sync.ensured == [("main", "SECRETEXAMPLEVALUE5678", True)]


@pytest.mark.asyncio
async def test_create_rejected_when_probe_fails(registry, mdb):
    admin = StorageAdmin(registry, registry.settings, probe=FakeProbe(BAD))
    with pytest.raises(StorageProbeFailed) as info:
        await admin.create(make_in())
    assert info.value.result.error == "auth_failed"
    assert await mdb["sd_storage_backends"].count_documents({}) == 0


@pytest.mark.asyncio
async def test_test_reuses_stored_keys(registry):
    probe = FakeProbe()
    admin = StorageAdmin(registry, registry.settings, probe=probe)
    await admin.create(make_in())
    await admin.test(
        StorageTestIn(
            storageId="main", endpointUrl="https://s3.test/", bucket="bucket-main"
        )
    )
    assert probe.calls[-1][0].secret_key == "SECRETEXAMPLEVALUE5678"

    with pytest.raises(StorageRegistryError) as info:
        await admin.test(
            StorageTestIn(endpointUrl="https://s3.test/", bucket="bucket-main")
        )
    assert info.value.code == "storage_keys_required"


@pytest.mark.asyncio
async def test_update_probes_only_when_connection_changes(registry):
    probe = FakeProbe()
    admin = StorageAdmin(registry, registry.settings, probe=probe)
    await admin.create(make_in())

    await admin.update("main", StorageBackendUpdate(name="Renamed", weight=50))
    assert len(probe.calls) == 1

    await admin.update(
        "main", StorageBackendUpdate(secretKey="NEWSECRETVALUE0000", status="readonly")
    )
    target, write = probe.calls[-1]
    assert target.secret_key == "NEWSECRETVALUE0000" and write is False

    probe.result = BAD
    with pytest.raises(StorageProbeFailed):
        await admin.update("main", StorageBackendUpdate(bucket="bucket-other"))
    assert (await registry.get("main")).bucket == "bucket-main"


@pytest.mark.asyncio
async def test_reactivating_probes_write_access(registry):
    probe = FakeProbe()
    admin = StorageAdmin(registry, registry.settings, probe=probe)
    await admin.create(make_in(status="readonly"))
    calls = len(probe.calls)

    probe.result = BAD
    with pytest.raises(StorageProbeFailed):
        await admin.update("main", StorageBackendUpdate(status="active"))
    assert probe.calls[-1][1] is True and len(probe.calls) == calls + 1
    assert (await registry.get("main")).status == "readonly"

    probe.result = OK
    await admin.update("main", StorageBackendUpdate(status="active"))
    assert (await registry.get("main")).status == "active"


@pytest.mark.asyncio
async def test_delete_removes_record_before_secret(registry):
    class OrderedSync(FakeSync):
        async def remove(self, storage_id):
            # the record must already be gone, so no crawl can pick the bucket
            assert await registry.get_optional(storage_id) is None
            await super().remove(storage_id)

    sync = OrderedSync()
    admin = StorageAdmin(
        registry, registry.settings, secret_sync=sync, probe=FakeProbe()
    )
    await admin.create(make_in())
    await admin.delete("main", ADMIN)
    assert sync.removed == ["main"]


@pytest.mark.asyncio
async def test_update_locked_field_rejected_before_probe(registry):
    probe = FakeProbe()
    admin = StorageAdmin(registry, registry.settings, probe=probe)
    await admin.create(make_in())
    await registry.inc_used("main", 10, 1)
    with pytest.raises(StorageRegistryError) as info:
        await admin.update("main", StorageBackendUpdate(prefix="elsewhere"))
    assert info.value.code == "storage_locked_field"
    assert len(probe.calls) == 1


@pytest.mark.asyncio
async def test_delete_checks_jobs_and_removes_secret(registry):
    busy = FakeSync(busy=True)
    admin = StorageAdmin(
        registry, registry.settings, secret_sync=busy, probe=FakeProbe()
    )
    await admin.create(make_in())
    with pytest.raises(StorageRegistryError) as info:
        await admin.delete("main")
    assert info.value.code == "storage_in_use" and busy.removed == []

    idle = FakeSync()
    admin = StorageAdmin(
        registry, registry.settings, secret_sync=idle, probe=FakeProbe()
    )
    await admin.delete("main", ADMIN)
    assert idle.removed == ["main"]
    assert await registry.get_optional("main") is None


@pytest.mark.asyncio
async def test_list_and_recalculate(registry, mdb):
    admin = StorageAdmin(registry, registry.settings, probe=FakeProbe())
    await admin.create(make_in())
    await mdb["file_uploads"].insert_one(
        {
            "_id": uuid4(),
            "filename": "o/x",
            "size": 42,
            "storage": {"name": "main", "custom": False},
        }
    )
    out = await admin.recalculate("main")
    assert out.usedBytes == 42 and out.objectCount == 1 and out.locked is True
    listed = await admin.list()
    assert [o.id for o in listed] == ["main"] and listed[0].locked is True


class Resp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = body.decode()

    def json(self):
        return json.loads(self.text)


class Client:
    """Minimal ASGI caller (httpx is not a test dependency)."""

    def __init__(self, app):
        self.app = app

    async def request(self, method, path, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        sent, out = [False], {"status": 0, "body": b""}

        async def receive():
            if not sent[0]:
                sent[0] = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                out["status"] = message["status"]
            elif message["type"] == "http.response.body":
                out["body"] += message.get("body", b"")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "server": ("t", 80),
            "client": ("c", 1),
            "scheme": "http",
        }
        await self.app(scope, receive, send)
        return Resp(out["status"], out["body"])


def _client(admin, superuser):
    async def user_dep():
        yield SimpleNamespace(id=uuid4(), email="u@example.com", is_superuser=superuser)

    router = APIRouter()
    init_sd_storage_api(router, admin, user_dep)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return Client(app)


@pytest.mark.asyncio
async def test_api_requires_superuser(registry):
    admin = StorageAdmin(registry, registry.settings, probe=FakeProbe())
    oid = uuid4()
    client = _client(admin, superuser=False)
    calls = [
        ("GET", "/api/sd/storages", None),
        ("POST", "/api/sd/storages", {}),
        ("POST", "/api/sd/storages/test", {}),
        ("PATCH", "/api/sd/storages/main", {}),
        ("DELETE", "/api/sd/storages/main", None),
        ("POST", "/api/sd/storages/main/recalculate", None),
        ("GET", f"/api/orgs/{oid}/sd-storage-policy", None),
        ("PUT", f"/api/orgs/{oid}/sd-storage-policy", {}),
    ]
    for method, path, body in calls:
        resp = await client.request(method, path, body)
        assert resp.status_code == 403, (method, path, resp.text)


@pytest.mark.asyncio
async def test_api_create_masks_keys_and_maps_errors(registry):
    probe = FakeProbe()
    admin = StorageAdmin(registry, registry.settings, probe=probe)
    body = make_in().model_dump(by_alias=True, mode="json")
    body["secretKey"] = "SECRETEXAMPLEVALUE5678"
    client = _client(admin, superuser=True)

    resp = await client.request("POST", "/api/sd/storages", body)
    assert resp.status_code == 200, resp.text
    assert "SECRETEXAMPLEVALUE5678" not in resp.text
    resp = await client.request("GET", "/api/sd/storages")
    assert resp.status_code == 200 and "SECRETEXAMPLEVALUE5678" not in resp.text

    probe.result = BAD
    resp = await client.request("PATCH", "/api/sd/storages/main", {"bucket": "other"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "storage_test_failed"
    assert resp.json()["detail"]["result"]["error"] == "auth_failed"

    resp = await client.request("DELETE", "/api/sd/storages/nope")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_access_url_is_probed_on_create_update_and_test(registry):
    probe = FakeProbe()
    admin = StorageAdmin(registry, registry.settings, probe=probe)
    url = "https://files.example.com/"

    await admin.test(
        StorageTestIn(
            endpointUrl="https://s3.test/",
            bucket="bucket-main",
            accessKey="AKIAEXAMPLEKEY1234",
            secretKey="SECRETEXAMPLEVALUE5678",
            accessEndpointUrl=url,
        )
    )
    assert probe.calls[-1][0].access_endpoint_url == url

    await admin.create(make_in(accessEndpointUrl=url), ADMIN)
    assert probe.calls[-1][0].access_endpoint_url == url

    probe.calls.clear()
    await admin.update("main", StorageBackendUpdate(accessEndpointUrl="/data/"), ADMIN)
    assert probe.calls[-1][0].access_endpoint_url == "/data/"
    probe.calls.clear()
    await admin.update("main", StorageBackendUpdate(accessEndpointUrl=None), ADMIN)
    assert probe.calls == []  # clearing it needs no check

    probe.result = BAD
    with pytest.raises(StorageProbeFailed):
        await admin.update(
            "main", StorageBackendUpdate(accessEndpointUrl="https://evil.test/"), ADMIN
        )
    assert (await registry.get("main")).accessEndpointUrl is None


@pytest.mark.asyncio
async def test_storage_checks_use_the_storage_allowlist(registry):
    seen = []

    async def probe(target, policy, *, write=True, resolver=None):
        seen.append(policy)
        return OK

    await registry.settings.add_to_allowlist(["shared.internal"])
    await registry.settings.add_to_storage_allowlist(["minio.internal"])
    admin = StorageAdmin(registry, registry.settings, probe=probe)
    await admin.create(make_in(), ADMIN)
    assert seen[0].host_allowlisted("minio.internal")
    assert seen[0].host_allowlisted("shared.internal")


class BrokenSync(FakeSync):
    async def ensure(self, backend, s3, force=False):
        raise RuntimeError("k8s api down: SECRETEXAMPLEVALUE5678")


@pytest.mark.asyncio
async def test_secret_sync_failure_after_save_is_not_an_error(registry, monkeypatch):
    from btrixcloud.sd import storage_admin

    events = []
    monkeypatch.setattr(
        storage_admin.logger,
        "error",
        lambda event, **fields: events.append((event, fields)),
    )
    admin = StorageAdmin(
        registry, registry.settings, secret_sync=BrokenSync(), probe=FakeProbe()
    )
    out = await admin.create(make_in(), ADMIN)  # no exception, so no retry
    assert out.id == "main"
    out = await admin.update("main", StorageBackendUpdate(weight=5), ADMIN)
    assert out.weight == 5
    assert len(await registry.list()) == 1

    assert [e for e, _ in events] == ["sd_storage_secret_sync_failed"] * 2
    assert "SECRETEXAMPLEVALUE5678" not in str(events)
