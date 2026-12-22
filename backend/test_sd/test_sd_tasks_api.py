"""Non-Docker ASGI tests for ``sd/tasks_api.py``."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI, HTTPException

from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.task_queue import TaskQueue
from btrixcloud.sd.tasks_api import init_sd_tasks_api
from test_sd._fake_mongo import FakeDatabase
from test_sd.asgi import AsgiClient, make_client


def _make_env():
    mdb = FakeDatabase()
    audit = AuditLog(mdb)
    queue = TaskQueue(mdb, audit)
    settings_store = SettingsStore(mdb, ttl=0)
    crawl_ops = SimpleNamespace(
        orgs=SimpleNamespace(get_org_by_id=AsyncMock()),
        shutdown_crawl=AsyncMock(),
        stop_crawl_qa_run=AsyncMock(),
    )
    return mdb, audit, queue, settings_store, crawl_ops


def _make_unauth_client(queue, settings_store, audit, crawl_ops):
    async def unauth_dep():
        raise HTTPException(status_code=401, detail="Unauthorized")
        yield  # pragma: no cover

    router = APIRouter()
    init_sd_tasks_api(router, queue, settings_store, audit, crawl_ops, unauth_dep)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return AsgiClient(app)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, path, body",
    [
        ("GET", "/api/sd/tasks", None),
        ("PATCH", f"/api/sd/tasks/{uuid4()}", {"priority": 5}),
        ("POST", f"/api/sd/tasks/{uuid4()}/requeue", None),
        ("POST", f"/api/sd/tasks/{uuid4()}/cancel", None),
        ("GET", "/api/sd/scheduler", None),
        ("PUT", "/api/sd/scheduler", {"dispatchPaused": True}),
    ],
)
async def test_requires_authenticated_superuser(method, path, body):
    _, audit, queue, settings_store, crawl_ops = _make_env()

    unauth = _make_unauth_client(queue, settings_store, audit, crawl_ops)
    res_401 = await unauth.request(method, path, body)
    assert res_401.status_code == 401

    non_super = make_client(
        init_sd_tasks_api, queue, settings_store, audit, crawl_ops, superuser=False
    )
    res_403 = await non_super.request(method, path, body)
    assert res_403.status_code == 403
    assert res_403.json()["detail"] == "not_allowed"


@pytest.mark.asyncio
async def test_list_tasks_filters_pagination_and_enrichment():
    mdb, audit, queue, settings_store, crawl_ops = _make_env()
    oid1, oid2 = uuid4(), uuid4()
    cid1 = uuid4()
    await mdb["organizations"].insert_one({"_id": oid1, "name": "Org One"})
    await mdb["crawl_configs"].insert_one({"_id": cid1, "name": "Workflow Alpha"})

    t1 = await queue.enqueue(crawl_id="c-1", oid=oid1, cid=cid1, priority=1)
    t2 = await queue.enqueue(crawl_id="c-2", oid=oid2, priority=10)
    await queue.claim_for_dispatch(
        t2.id, executor="agent", storage_id="default", node_id="node-a"
    )

    client = make_client(
        init_sd_tasks_api, queue, settings_store, audit, crawl_ops, superuser=True
    )

    resp_all = await client.get("/api/sd/tasks?page=1&pageSize=1")
    assert resp_all.status_code == 200
    body = resp_all.json()
    assert body["total"] == 2
    assert len(body["items"]) == 1

    resp_queued = await client.get(f"/api/sd/tasks?state=queued&oid={oid1}")
    assert resp_queued.status_code == 200
    items = resp_queued.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == str(t1.id)
    assert items[0]["orgName"] == "Org One"
    assert items[0]["workflowName"] == "Workflow Alpha"

    resp_node = await client.get("/api/sd/tasks?executor=agent&node=node-a")
    assert resp_node.status_code == 200
    assert [i["crawlId"] for i in resp_node.json()["items"]] == ["c-2"]


@pytest.mark.asyncio
async def test_patch_priority_requeue_and_cancel_endpoints():
    mdb, audit, queue, settings_store, crawl_ops = _make_env()
    oid = uuid4()
    crawl_ops.orgs.get_org_by_id.return_value = SimpleNamespace(id=oid)
    task = await queue.enqueue(crawl_id="c-api", oid=oid, priority=0)

    client = make_client(
        init_sd_tasks_api, queue, settings_store, audit, crawl_ops, superuser=True
    )

    # PATCH priority
    res_patch = await client.request(
        "PATCH", f"/api/sd/tasks/{task.id}", {"priority": 25}
    )
    assert res_patch.status_code == 200
    assert res_patch.json()["priority"] == 25

    res_oob = await client.request(
        "PATCH", f"/api/sd/tasks/{task.id}", {"priority": 5000}
    )
    assert res_oob.status_code == 422

    # Requeue while queued -> 400 task_bad_state
    res_bad_requeue = await client.post(f"/api/sd/tasks/{task.id}/requeue")
    assert res_bad_requeue.status_code == 400
    assert res_bad_requeue.json()["detail"] == "task_bad_state"

    # Mark failed -> requeue succeeds -> 200
    await queue.mark_task_terminal("c-api", "failed", reason="oom")
    res_requeue = await client.post(f"/api/sd/tasks/{task.id}/requeue")
    assert res_requeue.status_code == 200
    assert res_requeue.json()["state"] == "queued"

    # Cancel queued task -> 200; cancel again -> 400
    res_cancel = await client.post(f"/api/sd/tasks/{task.id}/cancel")
    assert res_cancel.status_code == 200
    assert res_cancel.json()["state"] == "canceled"

    res_cancel_again = await client.post(f"/api/sd/tasks/{task.id}/cancel")
    assert res_cancel_again.status_code == 400
    assert res_cancel_again.json()["detail"] == "task_bad_state"

    # Missing task -> 404
    assert (await client.post(f"/api/sd/tasks/{uuid4()}/requeue")).status_code == 404
    assert (
        await client.request("PATCH", f"/api/sd/tasks/{uuid4()}", {"priority": 1})
    ).status_code == 404

    actions = [
        doc["action"] for doc in await mdb["sd_audit_log"].find({}).to_list(None)
    ]
    assert actions == ["task.priority", "task.requeue", "task.cancel"]


@pytest.mark.asyncio
async def test_scheduler_get_and_put_endpoints():
    mdb, audit, queue, settings_store, crawl_ops = _make_env()
    client = make_client(
        init_sd_tasks_api, queue, settings_store, audit, crawl_ops, superuser=True
    )

    res_get = await client.get("/api/sd/scheduler")
    assert res_get.status_code == 200
    assert res_get.json() == {"dispatchPaused": False, "globalMaxConcurrent": 0}

    res_put = await client.request(
        "PUT",
        "/api/sd/scheduler",
        {"dispatchPaused": True, "globalMaxConcurrent": 4},
    )
    assert res_put.status_code == 200
    assert res_put.json() == {"dispatchPaused": True, "globalMaxConcurrent": 4}

    res_get_after = await client.get("/api/sd/scheduler")
    assert res_get_after.status_code == 200
    assert res_get_after.json() == {"dispatchPaused": True, "globalMaxConcurrent": 4}

    res_bad = await client.request(
        "PUT", "/api/sd/scheduler", {"globalMaxConcurrent": -1}
    )
    assert res_bad.status_code == 422

    audit_doc = await mdb["sd_audit_log"].find_one({"action": "scheduler.update"})
    assert audit_doc is not None
    assert audit_doc["details"] == {"dispatchPaused": True, "globalMaxConcurrent": 4}
