from uuid import uuid4

import pytest
import pytest_asyncio

from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.storage_models import StorageBackendIn
from btrixcloud.sd.storage_ops_api import init_sd_storage_ops_api
from btrixcloud.sd.storage_ops_service import StorageOpsService
from btrixcloud.sd.storage_verify import FileCheckKind, FileChecks
from test_sd.asgi import make_client

SECRET = "SECRETEXAMPLEVALUE5678"


@pytest_asyncio.fixture
async def api(registry):
    for storage_id in ("a", "b"):
        await registry.create(
            StorageBackendIn(
                name=storage_id,
                endpointUrl="https://s3.test/",
                bucket="bucket-" + storage_id,
                accessKey="AKIAEXAMPLEKEY1234",
                secretKey=SECRET,
            ),
            storage_id=storage_id,
        )
    await create_sd_indexes(registry.mdb)
    service = StorageOpsService(registry.mdb, registry)
    checks = FileChecks(registry.mdb)
    admin = make_client(init_sd_storage_ops_api, service, checks)
    user = make_client(init_sd_storage_ops_api, service, checks, superuser=False)
    return admin, user, checks


@pytest.mark.asyncio
async def test_create_get_list(api):
    admin, _, _ = api
    resp = await admin.post(
        "/api/sd/storage-ops", {"type": "migrate", "source": "a", "target": "b"}
    )
    assert resp.status_code == 200, resp.text
    op = resp.json()
    assert set(op) == {
        "id",
        "type",
        "source",
        "target",
        "orgId",
        "kind",
        "deleteSourceAfterDays",
        "state",
        "counts",
        "errors",
        "blockedReason",
        "trigger",
        "created",
        "createdBy",
        "started",
        "finished",
        "modified",
    }
    assert (op["state"], op["createdBy"], op["deleteSourceAfterDays"]) == (
        "queued",
        "admin@example.com",
        7,
    )
    assert op["counts"] == {
        "total": 0,
        "done": 0,
        "failed": 0,
        "skipped": 0,
        "bytes": 0,
    }

    got = await admin.get(f"/api/sd/storage-ops/{op['id']}")
    assert got.status_code == 200 and got.json()["id"] == op["id"]

    await admin.post(
        "/api/sd/storage-ops", {"type": "verify", "source": "b", "kind": "deep"}
    )
    page = (await admin.get("/api/sd/storage-ops?pageSize=1")).json()
    assert (page["total"], page["page"], page["pageSize"], len(page["items"])) == (
        2,
        1,
        1,
        1,
    )
    only_a = (await admin.get("/api/sd/storage-ops?storageId=a")).json()
    assert [i["id"] for i in only_a["items"]] == [op["id"]]
    queued = (await admin.get("/api/sd/storage-ops?state=queued")).json()
    assert queued["total"] == 2
    assert (await admin.get("/api/sd/storage-ops?state=bogus")).status_code == 422
    assert (await admin.get("/api/sd/storage-ops?pageSize=0")).status_code == 422


@pytest.mark.asyncio
async def test_errors(api):
    admin, user, _ = api
    body = {"type": "migrate", "source": "a", "target": "b"}
    assert (await user.post("/api/sd/storage-ops", body)).status_code == 403
    assert (await user.get("/api/sd/storage-ops")).status_code == 403

    resp = await admin.post("/api/sd/storage-ops", {**body, "source": "nope"})
    assert (resp.status_code, resp.json()["detail"]) == (404, "storage_not_found")
    resp = await admin.post("/api/sd/storage-ops", {**body, "target": "a"})
    assert resp.json()["detail"] == "storage_op_same_storage"
    resp = await admin.post("/api/sd/storage-ops", {**body, "type": "copy"})
    assert resp.status_code == 422
    assert (await admin.post("/api/sd/storage-ops", body)).status_code == 200
    resp = await admin.post("/api/sd/storage-ops", body)
    assert (resp.status_code, resp.json()["detail"]) == (409, "storage_op_conflict")

    missing = await admin.get(f"/api/sd/storage-ops/{uuid4()}")
    assert (missing.status_code, missing.json()["detail"]) == (
        404,
        "storage_op_not_found",
    )


@pytest.mark.asyncio
async def test_pause_resume_cancel(api):
    admin, user, _ = api
    op = (
        await admin.post(
            "/api/sd/storage-ops", {"type": "migrate", "source": "a", "target": "b"}
        )
    ).json()
    base = f"/api/sd/storage-ops/{op['id']}"
    assert (await user.post(f"{base}/pause")).status_code == 403
    assert (await admin.post(f"{base}/pause")).json()["state"] == "paused"
    resp = await admin.post(f"{base}/pause")
    assert (resp.status_code, resp.json()["detail"]) == (400, "storage_op_bad_state")
    assert (await admin.post(f"{base}/resume")).json()["state"] == "queued"
    assert (await admin.post(f"{base}/cancel")).json()["state"] == "canceled"
    assert (
        await admin.post(f"/api/sd/storage-ops/{uuid4()}/cancel")
    ).status_code == 404


@pytest.mark.asyncio
async def test_failed_checks(api):
    admin, user, checks = api
    await checks.record(
        "a", "o/1.wacz", FileCheckKind.DEEP, ok=False, error="sha256_mismatch", size=5
    )
    await checks.record("a", "o/2.wacz", FileCheckKind.QUICK, ok=True, size=5)

    resp = await admin.get("/api/sd/storages/a/failed-checks?page=1&pageSize=10")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["total"], body["page"], body["pageSize"]) == (1, 1, 10)
    item = body["items"][0]
    assert set(item) == {
        "filename",
        "storageId",
        "kind",
        "ok",
        "error",
        "checkedAt",
        "size",
        "oid",
    }
    assert (item["filename"], item["kind"], item["error"]) == (
        "o/1.wacz",
        "deep",
        "sha256_mismatch",
    )
    assert (await admin.get("/api/sd/storages/b/failed-checks")).json()["items"] == []
    resp = await admin.get("/api/sd/storages/nope/failed-checks")
    assert (resp.status_code, resp.json()["detail"]) == (404, "storage_not_found")
    assert (await user.get("/api/sd/storages/a/failed-checks")).status_code == 403
