"""Agent protocol against temporary Mongo databases, without starting a crawler."""

import asyncio
import hashlib
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
import pytest
import pytest_asyncio
from botocore.exceptions import ClientError
from fastapi import HTTPException

from btrixcloud.crawls import CrawlOps
from btrixcloud.models import CrawlOutWithResources
from btrixcloud.sd.agent_api import init_sd_agent_api
from btrixcloud.sd.executors.agent import AgentExecutor, agent_filename
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.nodes import NodesStore
from btrixcloud.sd.scheduler import run_scheduler_tick
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.storage_ops_service import OPS_COLLECTION
from btrixcloud.sd.task_queue import TaskQueue
from btrixcloud.sd.upload_sessions import UploadSessionError, UploadSessionStore
from btrixcloud.utils import dt_now
from test_sd.asgi import make_client
from test_sd.conftest import get_bytes, put_bytes, s3_client

pytestmark = pytest.mark.asyncio
NODES = "/api/sd/nodes"
REGISTER = "/api/agent/register"
HEARTBEAT = "/api/agent/heartbeat"


@pytest_asyncio.fixture
async def service(mdb, monkeypatch):
    monkeypatch.delenv("SD_AGENT_ALLOW_INSECURE", raising=False)
    await create_sd_indexes(mdb)
    svc = SimpleNamespace(now=dt_now(), mdb=mdb)

    def clock():
        return svc.now

    svc.queue = TaskQueue(mdb, clock=clock)
    svc.nodes = NodesStore(mdb, clock=clock)
    settings = SettingsStore(mdb, ttl=0)
    svc.executor = AgentExecutor(mdb, svc.queue, svc.nodes, settings, clock=clock)
    svc.args = (
        init_sd_agent_api,
        svc.nodes,
        svc.queue,
        UploadSessionStore(mdb, settings, clock=clock),
        svc.executor,
        settings,
    )
    svc.client = make_client(*svc.args, clock=clock)

    async def post(path, data=None, token=None):
        return await svc.client.request(
            "POST", path, data or {}, scheme="https", token=token
        )

    svc.post = post
    return svc


async def test_node_lifecycle(service):
    s = service
    assert (await s.post(NODES, {"name": "large", "slotsTotal": 17})).status_code == 422
    assert (await make_client(*s.args, superuser=False).get(NODES)).status_code == 403
    a, b = [
        (await s.post(NODES, {"name": name})).json() for name in ("first", "second")
    ]
    body = {"code": a["registrationCode"]}
    assert a["node"]["registrationPending"] and a["node"]["registrationExpiresAt"]
    assert (await s.client.post(REGISTER, body)).status_code == 403
    results = await asyncio.gather(s.post(REGISTER, body), s.post(REGISTER, body))
    assert sorted(r.status_code for r in results) == [200, 401]
    token = next(r.json()["token"] for r in results if r.status_code == 200)
    path = NODES + "/" + a["node"]["id"]
    code = (await s.post(path + "/rotate")).json()["registrationCode"]
    assert (await s.post(HEARTBEAT, token=token)).status_code == 200
    new = (await s.post(REGISTER, {"code": code})).json()["token"]
    assert (await s.post(HEARTBEAT, token=token)).status_code == 401
    assert new not in (await s.client.get(NODES)).text
    for node in (a, b):
        assert (
            await s.post(NODES + "/" + node["node"]["id"] + "/revoke")
        ).status_code == 200
    assert (await s.post(HEARTBEAT, token=new)).status_code == 401
    assert (await s.post(REGISTER, {"code": b["registrationCode"]})).status_code == 401


async def test_setup_text_uses_the_configured_address(service, monkeypatch):
    """Without X-Forwarded-Proto the request looks like http, which nodes refuse."""
    monkeypatch.setattr(
        "btrixcloud.sd.agent_api.default_origin", "https://archive.example.com"
    )
    created = (await service.client.post(NODES, {"name": "remote"})).json()
    line = "SD_MAIN_URL=https://archive.example.com\n"
    assert line in created["composeSnippet"]
    path = f"{NODES}/{created['node']['id']}/rotate"
    assert line in (await service.client.post(path)).json()["composeSnippet"]


async def prepare(s):
    created = (await s.post(NODES, {"name": "worker"})).json()
    registered = (
        await s.post(
            REGISTER,
            {
                "code": created["registrationCode"],
                "agentInfo": {"memAvailable": 2**32, "diskFree": 2**36},
            },
        )
    ).json()
    s.token = registered["token"]
    s.node = await s.nodes.get_node(registered["nodeId"])
    await s.mdb.crawls.insert_one({"_id": "c1", "state": "starting", "type": "crawl"})
    s.task = await s.queue.enqueue(crawl_id="c1", oid=uuid4())
    s.path = "/api/agent/tasks/" + str(s.task.id)


@pytest_asyncio.fixture
async def assigned(service):
    s = service
    await prepare(s)
    s.task = await s.executor.dispatch(s.task, s.node, "default")
    s.payload = {"leaseId": str(s.task.lease.id), "seq": 1}
    return s


async def add_file(s):
    """The archive that a successful crawl registers before it finishes."""
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$set": {"files": [{"filename": "c1.wacz", "size": 0}]}}
    )


async def test_finished_without_files_is_retried_then_failed(assigned):
    s = assigned
    task = await ack(s)
    finished = dict(s.payload, seq=2, exitCode=0, reason="completed")
    body = (await s.post(s.path + "/finished", finished, s.token)).json()
    assert body == {"ok": True, "state": "queued", "requeued": True}
    queued = await s.queue.get_task(task.id)
    assert queued.history[-1].reason == "no_files"

    # out of attempts: never reported as complete
    await s.queue.coll.update_one({"_id": task.id}, {"$set": {"maxAttempts": 2}})
    s.now = queued.nextAttemptAt
    retry = await s.executor.dispatch(queued, s.node, "default", now=s.now)
    s.payload["leaseId"] = str(retry.lease.id)
    await ack(s)
    body = (await s.post(s.path + "/finished", dict(s.payload, seq=2), s.token)).json()
    assert body["state"] == "failed"
    assert (await s.mdb.crawls.find_one({"_id": "c1"}))["state"] == "failed"


@pytest.mark.parametrize("done,state", [(0, "canceled"), (3, "failed")])
async def test_stopped_without_files_is_not_successful(assigned, done, state):
    s = assigned
    task = await ack(s)
    await s.queue.coll.update_one(
        {"_id": task.id}, {"$set": {"desired.stop": True, "state": "stopping"}}
    )
    finished = dict(s.payload, seq=2, exitCode=0, finalStats={"done": done})
    body = (await s.post(s.path + "/finished", finished, s.token)).json()
    assert body["state"] == state and not body["requeued"]
    assert (await s.mdb.crawls.find_one({"_id": "c1"}))["state"] == state


async def test_ack_expired_before_sweep(assigned):
    s = assigned
    s.now = s.task.lease.ackDeadline
    assert (await s.post(s.path + "/ack", s.payload, s.token)).status_code == 409
    assert await s.executor.sweep_leases() == 1
    queued = await s.queue.get_task(s.task.id)
    assert queued.attempt == 0 and queued.state == "queued"
    newer = await s.executor.dispatch(queued, s.node, "default", lease_seconds=5)
    assert (await s.post(s.path + "/ack", s.payload, s.token)).status_code == 409
    s.now = newer.lease.expiresAt
    assert not (await s.post(HEARTBEAT, token=s.token)).json()["assign"]
    assert await s.executor.sweep_leases() == 1


async def test_undeliverable_task_does_not_fail_the_heartbeat(assigned, monkeypatch):
    s = assigned
    await s.mdb.crawls.insert_one({"_id": "c2", "state": "starting", "type": "crawl"})
    other = await s.queue.enqueue(crawl_id="c2", oid=uuid4())
    other = await s.executor.dispatch(other, s.node, "default")
    build = s.executor.build_task_spec

    async def broken(task, **kwargs):
        if task.id == s.task.id:
            raise HTTPException(status_code=404, detail="crawl_config_not_found")
        return await build(task, **kwargs)

    monkeypatch.setattr(s.executor, "build_task_spec", broken)
    response = await s.post(HEARTBEAT, token=s.token)
    assert response.status_code == 200
    assert [spec["taskId"] for spec in response.json()["assign"]] == [str(other.id)]
    queued = await s.queue.get_task(s.task.id)
    assert (queued.state, queued.attempt) == ("queued", 1)
    assert queued.nextAttemptAt > s.now

    # out of attempts: failed for good instead of being assigned forever
    await s.queue.coll.update_one({"_id": s.task.id}, {"$set": {"maxAttempts": 2}})
    s.now = queued.nextAttemptAt
    await s.executor.dispatch(
        await s.queue.get_task(s.task.id), s.node, "default", now=s.now
    )
    assert (await s.post(HEARTBEAT, token=s.token)).status_code == 200
    assert (await s.queue.get_task(s.task.id)).state == "finishing"


async def test_lease_protocol(assigned):
    s = assigned
    tid = str(s.task.id)
    (spec,) = (await s.post(HEARTBEAT, token=s.token)).json()["assign"]
    assert spec["taskId"] == tid and spec["leaseId"] == s.payload["leaseId"]
    assert (await s.post(s.path + "/progress", s.payload, s.token)).status_code == 409
    acks = await asyncio.gather(
        *(s.post(s.path + "/ack", s.payload, s.token) for _ in range(2))
    )
    assert sorted(bool(r.json().get("duplicate")) for r in acks) == [False, True]
    s.now += timedelta(seconds=10)
    for item in [tid, {"taskId": tid, "leaseId": str(uuid4())}]:
        assert (await s.post(HEARTBEAT, {"runningTasks": [item]}, s.token)).json()[
            "revoke"
        ] == [tid]
    assert (await s.queue.get_task(s.task.id)).lease.expiresAt == s.task.lease.expiresAt
    item = {"taskId": tid, "leaseId": s.payload["leaseId"]}
    assert not (await s.post(HEARTBEAT, {"runningTasks": [item]}, s.token)).json()[
        "revoke"
    ]
    assert (await s.queue.get_task(s.task.id)).lease.expiresAt > s.task.lease.expiresAt
    for seq, state in enumerate(["paused", "running"], 2):
        report = dict(s.payload, seq=seq, state=state, execSeconds=2)
        assert (await s.post(s.path + "/progress", report, s.token)).status_code == 200
        assert (await s.post(s.path + "/progress", report, s.token)).json()["duplicate"]
        assert (await s.queue.get_task(s.task.id)).state == state
    assert (await s.mdb.crawls.find_one({}))["crawlExecSeconds"] == 4
    await add_file(s)
    assert (await s.post(s.path + "/finished", dict(s.payload, seq=4), s.token)).json()[
        "state"
    ] == "complete"
    assert (await s.queue.get_task(s.task.id)).state == "done"
    assert (await s.post(s.path + "/progress", report, s.token)).status_code == 409


async def test_agent_accepts_dispatched_task_spec(assigned, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "agent"))
    from sd_agent.config import (
        sanitize_task_env,
        validate_and_build_crawler_args,
        validate_crawler_image,
    )

    s = assigned
    (spec,) = (await s.post(HEARTBEAT, token=s.token)).json()["assign"]
    validate_crawler_image(spec["crawlerImage"])
    env = sanitize_task_env(spec["env"])
    assert env["STORE_PATH"] == f"{s.task.oid}/"
    assert env["STORE_FILENAME"] == "@ts-@hostsuffix-a1.wacz"
    persisted = await s.queue.get_task(s.task.id)
    assert persisted.lease.storeFilename == env["STORE_FILENAME"]
    assert agent_filename("custom.wacz", 2) == "custom-@ts-a2.wacz"
    argv = validate_and_build_crawler_args(
        spec["args"],
        redis_store_url="redis://localhost/0",
        profile_key=spec["profileKey"],
    )
    assert "--generateWACZ" in argv and "--saveProfile" not in argv
    # Without these a collection has no page to pick as its cover
    assert argv[argv.index("--screenshot") + 1] == "thumbnail"
    assert argv[argv.index("--text") + 1] == "to-warc"
    await ack(s)
    duplicate = await s.post(
        s.path + "/uploads", dict(s.payload, key=f"{s.task.oid}/test.wacz"), s.token
    )
    assert duplicate.json() == {"duplicate": True}
    assert await s.mdb.sd_upload_sessions.count_documents({}) == 0
    wrong_attempt = await s.post(
        s.path + "/uploads",
        dict(s.payload, seq=2, key=f"{s.task.oid}/20261220120000-node-a2.wacz"),
        s.token,
    )
    assert (
        wrong_attempt.status_code == 400
        and wrong_attempt.json()["detail"] == "invalid_object_key"
    )


async def test_worker_dispatch(service, sd_ops):
    s = service
    await prepare(s)
    await s.mdb.organizations.insert_one({"_id": s.task.oid})
    await sd_ops.registry.refresh()
    org = SimpleNamespace(quotas=SimpleNamespace(maxConcurrentCrawls=0))
    ctx = SimpleNamespace(
        mdb=s.mdb,
        storage_ops=sd_ops,
        org_ops=SimpleNamespace(get_org_by_id=AsyncMock(return_value=org)),
        crawl_ops=SimpleNamespace(crawl_configs=None, event_webhook_ops=None),
        page_ops=None,
        coll_ops=None,
        crawl_manager=None,
    )
    await run_scheduler_tick(ctx)
    task = await s.queue.get_task(s.task.id)
    assert task.state == "assigned" and task.nodeId == s.node.id
    assert task.storageId == "default"
    (node,) = (await s.client.get(NODES)).json()
    assert node["runningTasks"][0]["taskId"] == str(task.id)
    doc = await s.mdb.crawls.find_one({"_id": task.crawlId})
    doc.update(userid=uuid4(), oid=task.oid, started=s.now)
    out = CrawlOutWithResources.from_dict(doc).model_dump()
    assert out["sdNodeId"] == s.node.id and out["sdExecutor"] == "agent"
    assert out["sdTaskId"] == str(task.id) and "sdLeaseId" not in out
    assert await s.executor.sweep_leases(now=task.lease.ackDeadline) == 1
    assert not (await s.mdb.crawls.find_one({"_id": task.crawlId})).get("sdNodeId")


async def ack(s):
    assert (await s.post(s.path + "/ack", s.payload, s.token)).status_code == 200
    return await s.queue.get_task(s.task.id)


async def test_pause_expiry_stops_and_preserves_progress(assigned):
    s = assigned
    task = await ack(s)
    s.executor.crawl_config_ops = SimpleNamespace(paused_expiry_delta=timedelta(days=7))
    await s.queue.coll.update_one(
        {"_id": task.id}, {"$set": {"desired.pause": True, "state": "pausing"}}
    )
    await s.mdb.crawls.update_one(
        {"_id": "c1"},
        {
            "$set": {
                "oid": task.oid,
                "pausedAt": s.now - timedelta(days=7) + timedelta(seconds=1),
            }
        },
    )
    response = await s.post(
        s.path + "/progress",
        dict(s.payload, seq=2, state="paused", stats={"done": 9}),
        s.token,
    )
    assert response.status_code == 200
    assert await s.executor.sweep_leases() == 0
    assert (await s.queue.get_task(task.id)).state == "paused"
    s.now += timedelta(seconds=1)
    assert await s.executor.sweep_leases() == 1
    assert await s.executor.sweep_leases() == 0
    assert (await s.post(HEARTBEAT, token=s.token)).json()["commands"] == {
        str(task.id): "stop"
    }
    await add_file(s)
    result = await s.post(
        s.path + "/finished",
        dict(s.payload, seq=3, reason="stopped_by_user", finalStats={}),
        s.token,
    )
    assert result.json()["state"] == "stopped_pause_expired"
    crawl = await s.mdb.crawls.find_one({"_id": "c1"})
    assert crawl["state"] == "stopped_pause_expired"
    assert crawl["stats"]["done"] == 9


async def test_manual_retry_after_pause_failure_starts_clean(assigned):
    s = assigned
    task = await ack(s)
    await s.mdb.crawls.update_one(
        {"_id": "c1"},
        {
            "$set": {
                "oid": task.oid,
                "pausedAt": s.now,
                "shouldPause": True,
                "stopping": True,
            }
        },
    )
    await s.queue.coll.update_one(
        {"_id": task.id},
        {"$set": {"desired.stop": True, "state": "stopping", "pauseExpired": True}},
    )
    result = await s.post(
        s.path + "/finished", dict(s.payload, seq=2, exitCode=1), s.token
    )
    assert result.json()["state"] == "failed"
    prior = await s.mdb.crawls.find_one({"_id": "c1"})
    retry = await s.queue.requeue_failed(task.id)
    crawl = await s.mdb.crawls.find_one({"_id": "c1"})
    assert not retry.pauseExpired
    assert not crawl.get("pausedAt") and not crawl.get("shouldPause")
    assert not crawl.get("stopping") and not crawl.get("sdFinishId")
    next_task = await s.executor.dispatch(retry, s.node, "default")
    assert next_task.lease.id != task.lease.id
    s.payload["leaseId"] = str(next_task.lease.id)
    await ack(s)
    await add_file(s)
    result = await s.post(s.path + "/finished", dict(s.payload, seq=2), s.token)
    assert result.json()["state"] == "complete"
    assert (await s.mdb.crawls.find_one({"_id": "c1"}))["sdFinishId"] != prior[
        "sdFinishId"
    ]


async def test_resumed_task_wins_pause_expiry_race(assigned):
    s = assigned
    task = await ack(s)
    s.executor.crawl_config_ops = SimpleNamespace(paused_expiry_delta=timedelta(0))
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$set": {"oid": task.oid, "pausedAt": s.now}}
    )
    await s.queue.coll.update_one(
        {"_id": task.id}, {"$set": {"desired.pause": True, "state": "paused"}}
    )
    stale = await s.queue.get_task(task.id)
    await s.queue.coll.update_one({"_id": task.id}, {"$set": {"desired.pause": False}})
    assert not await s.executor._expire_pause(s.queue, stale, s.now)
    assert (await s.post(HEARTBEAT, token=s.token)).json()["commands"] == {
        str(task.id): "resume"
    }


@pytest.mark.parametrize("paused", [False, True])
async def test_offline_grace_and_retry(assigned, paused):
    s = assigned
    await ack(s)
    if paused:
        await s.post(
            s.path + "/progress", dict(s.payload, seq=2, state="paused"), s.token
        )
    s.now += timedelta(seconds=61)
    assert await s.executor.sweep_leases() == 0
    s.now += timedelta(seconds=300)
    if paused:
        assert await s.executor.sweep_leases() == 0
        s.now += timedelta(days=1)
    assert await s.executor.sweep_leases() == 1
    retry = await s.queue.get_task(s.task.id)
    assert retry.state == "queued" and retry.lease is None
    assert retry.attempt == 1 and retry.nextAttemptAt == s.now + timedelta(seconds=60)
    assert (
        await s.post(s.path + "/finished", dict(s.payload, seq=3), s.token)
    ).status_code == 409


async def test_expired_paused_heartbeat_cannot_revive(assigned):
    s = assigned
    task = await ack(s)
    await s.post(s.path + "/progress", dict(s.payload, seq=2, state="paused"), s.token)
    s.now = task.lease.expiresAt
    tid = str(task.id)
    response = await s.post(
        HEARTBEAT,
        {"runningTasks": [{"taskId": tid, "leaseId": str(task.lease.id)}]},
        s.token,
    )
    assert response.json()["revoke"] == [tid] and not response.json()["commands"]
    assert await s.executor.sweep_leases() == 1


async def test_renewal_races_sweep(assigned, monkeypatch):
    s = assigned
    task = await ack(s)
    s.now = task.lease.expiresAt
    await s.nodes.record_heartbeat(s.node.id, s.node.reported, now=s.now)
    get_node = s.nodes.get_node

    async def renewed(node_id):
        await s.queue.coll.update_one(
            {"_id": task.id},
            {"$set": {"lease.expiresAt": s.now + timedelta(seconds=30)}},
        )
        return await get_node(node_id)

    monkeypatch.setattr(s.nodes, "get_node", renewed)
    assert await s.executor.sweep_leases() == 0
    assert (await s.queue.get_task(task.id)).state == "running"


async def test_reassigned_task_rejects_old_terminal_and_retry(assigned):
    s = assigned
    old = await ack(s)
    response = await s.post(
        s.path + "/finished", dict(s.payload, seq=2, exitCode=1), s.token
    )
    assert response.json()["requeued"]
    s.now += timedelta(seconds=60)
    new = await s.executor.dispatch(await s.queue.get_task(old.id), s.node, "default")
    s.payload["leaseId"] = str(new.lease.id)
    await ack(s)
    assert not await s.queue.mark_task_terminal(old.crawlId, "done", expected_agent=old)
    assert not await s.executor.requeue_task_with_backoff(
        s.queue, old, retry_backoff_seconds=1, reason="late", now=s.now
    )
    assert (await s.queue.get_task(old.id)).lease.id == new.lease.id


@pytest.mark.parametrize("cancel", [False, True])
async def test_revocation_stops_canceled_or_exhausted_task(assigned, cancel):
    s = assigned
    task = await ack(s)
    if cancel:
        await s.queue.cancel_task(task.id)
        assert (await s.post(HEARTBEAT, token=s.token)).json()["commands"] == {
            str(task.id): "cancel"
        }
    else:
        await s.queue.coll.update_one({"_id": task.id}, {"$set": {"maxAttempts": 1}})
    await s.nodes.revoke_node(s.node.id)
    failed = AsyncMock()
    assert await s.executor.sweep_leases(on_final_fail=failed) == 1
    assert await s.executor.sweep_leases(on_final_fail=failed) == 0
    assert failed.await_count == int(not cancel)
    assert (await s.queue.get_task(task.id)).state == (
        "canceled" if cancel else "failed"
    )


async def test_upload_verification_and_stale_lease(
    assigned, sd_ops, s3_bucket, monkeypatch
):
    s = assigned
    task = await ack(s)
    await sd_ops.registry.refresh()
    store = UploadSessionStore(
        s.mdb, sd_ops.sd_settings, storage_ops=sd_ops, clock=lambda: s.now
    )
    data = b"local test archive"
    ops = dict(
        org=SimpleNamespace(id=task.oid), crawl_ops=AsyncMock(), org_ops=AsyncMock()
    )
    digest = hashlib.sha256(data).hexdigest()
    key = f"{task.oid}/a.wacz"
    # the archive of a crawl that reached its size limit is larger than the limit
    session = await store.create_session(task, key, max_crawl_size=len(data) - 1)
    assert session.uploadUrl
    await put_bytes(s3_bucket, key, data)
    assert await store.verify_and_accept_file(task, key, len(data), digest, **ops) == (
        True,
        None,
    )
    assert not (
        await store.verify_and_accept_file(task, key, len(data), digest, **ops)
    )[0]
    key = f"{task.oid}/b.wacz"
    await store.create_session(task, key)
    await put_bytes(s3_bucket, key, data)
    head = store._head_size

    async def delayed(*args):
        size = await head(*args)
        await s.queue.coll.update_one({"_id": task.id}, {"$set": {"lease.id": uuid4()}})
        return size

    monkeypatch.setattr(store, "_head_size", delayed)
    with pytest.raises(UploadSessionError, match="lease_revoked"):
        await store.verify_and_accept_file(task, key, len(data), digest, **ops)
    ops["crawl_ops"].add_crawl_file.assert_awaited_once()
    ops["org_ops"].inc_org_bytes_stored.assert_awaited_once()


async def test_stopping_a_queued_crawl_records_the_request(service):
    s = service
    await prepare(s)
    oid = s.task.oid
    await s.mdb.crawls.update_one({"_id": "c1"}, {"$set": {"oid": oid}})
    crawls = CrawlOps.__new__(CrawlOps)
    crawls.mdb = s.mdb
    crawls.crawls = s.mdb.crawls
    crawls.storage_ops = SimpleNamespace(
        registry=SimpleNamespace(mdb=s.mdb, audit=None)
    )
    crawls.get_base_crawl = AsyncMock(return_value=SimpleNamespace(type="crawl"))
    crawls.get_crawl = AsyncMock(return_value=SimpleNamespace(cid=None))
    org = SimpleNamespace(id=oid)
    assert await crawls.shutdown_crawl("c1", org, graceful=True) == {"success": True}
    crawl = await s.mdb.crawls.find_one({"_id": "c1"})
    assert crawl["state"] == "canceled" and crawl["stopping"]
    assert (await s.queue.get_task(s.task.id)).state == "canceled"


async def test_cleanup_multipart_in_minio(assigned, sd_ops, s3_bucket):
    s = assigned
    task = await ack(s)
    await sd_ops.registry.refresh()
    store = UploadSessionStore(
        s.mdb, sd_ops.sd_settings, storage_ops=sd_ops, clock=lambda: s.now
    )
    session = await store.create_session(task, f"{task.oid}/open.wacz", multipart=True)
    assert await store.cleanup_expired_sessions() == 0
    async with s3_client() as client:
        target = dict(
            Bucket=s3_bucket.bucket, Key=session.key, UploadId=session.uploadId
        )
        try:
            await client.upload_part(**target, PartNumber=1, Body=b"partial")
            before = await client.list_parts(**target)
            assert before["Parts"][0]["Size"] == 7
            assert await store.cleanup_expired_sessions(now=session.expiresAt) == 1
            with pytest.raises(ClientError) as missing:
                await client.list_parts(**target)
            assert missing.value.response["Error"]["Code"] == "NoSuchUpload"
        finally:
            await store.cleanup_expired_sessions(now=session.expiresAt)


async def test_agent_api_to_minio_and_crawl(assigned, sd_ops, s3_bucket):
    """Real HTTP PUT to the isolated bucket, real crawl writes, mocked org counters."""
    s = assigned
    await sd_ops.registry.refresh()
    org = SimpleNamespace(id=s.task.oid)
    await s.mdb.organizations.insert_one({"_id": org.id, "name": "test"})
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$set": {"started": s.now, "oid": org.id}}
    )
    org_ops = AsyncMock()
    org_ops.get_org_by_id.return_value = org
    crawls = CrawlOps.__new__(CrawlOps)
    crawls.crawls = s.mdb.crawls
    store = UploadSessionStore(
        s.mdb, sd_ops.sd_settings, storage_ops=sd_ops, clock=lambda: s.now
    )
    s.client = make_client(
        init_sd_agent_api,
        s.nodes,
        s.queue,
        store,
        s.executor,
        sd_ops.sd_settings,
        crawl_ops=crawls,
        org_ops=org_ops,
        storage_ops=sd_ops,
        clock=lambda: s.now,
    )
    await ack(s)

    async def send(route, seq, **kwargs):
        return await s.post(
            s.path + "/" + route, dict(s.payload, seq=seq, **kwargs), s.token
        )

    assert (await send("uploads", 2, key=f"{uuid4()}/other.wacz")).status_code == 400
    data = b"test archive"
    digest = hashlib.sha256(data).hexdigest()
    async with aiohttp.ClientSession(
        headers={"User-Agent": "Star Dream AI support@xmyun.org"}
    ) as client:
        for seq in (3, 5):
            key = f"{org.id}/attempt-{seq}.wacz"
            response = await send("uploads", seq, key=key)
            assert response.status_code == 200
            url = response.json()["uploadUrl"]
            parts = urlsplit(url)
            assert parts.hostname == "127.0.0.1" and parts.port == 19000
            assert s3_bucket.bucket in parts.path
            assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in parts.query
            async with client.put(url, data=data, allow_redirects=False) as result:
                assert result.status == 200
            size = len(data) + (seq == 3)
            report = dict(key=key, size=size, hash=digest)
            accepted = await send("files", seq + 1, **report)
            if seq == 3:
                assert (
                    accepted.status_code == 400
                    and accepted.json()["detail"] == "size_mismatch"
                )
                assert not (await s.mdb.crawls.find_one({})).get("files")
            else:
                assert accepted.status_code == 200
                assert (await send("files", seq + 1, **report)).json() == {
                    "duplicate": True
                }
    assert (await send("finished", 7)).json()["state"] == "complete"
    doc = await s.mdb.crawls.find_one({"_id": "c1"})
    assert (
        doc["state"] == "complete"
        and doc["fileCount"] == 1
        and doc["fileSize"] == len(data)
    )
    assert doc["files"][0]["filename"] == key
    assert (
        await s.mdb[OPS_COLLECTION].count_documents(
            {"orgId": org.id, "source": "default", "kind": "deep"}
        )
        == 1
    )
    org_ops.inc_org_bytes_stored.assert_awaited_once()
    org_ops.inc_org_time_stats.assert_awaited_once()


async def test_agent_multipart_api(assigned, sd_ops, s3_bucket):
    s = assigned
    task = await ack(s)
    await sd_ops.registry.refresh()
    store = UploadSessionStore(
        s.mdb, sd_ops.sd_settings, storage_ops=sd_ops, clock=lambda: s.now
    )
    s.client = make_client(
        init_sd_agent_api,
        s.nodes,
        s.queue,
        store,
        s.executor,
        sd_ops.sd_settings,
        clock=lambda: s.now,
    )
    path = s.path + "/uploads"
    key = f"{task.oid}/multi.wacz"
    create = await s.post(
        path, dict(s.payload, seq=2, key=key, multipart=True), s.token
    )
    assert create.status_code == 200
    base = path + "/" + create.json()["sessionId"]
    try:
        parts = await s.post(
            base + "/parts", dict(s.payload, seq=3, partNumbers=[1]), s.token
        )
        url = parts.json()["urls"]["1"]
        target = urlsplit(url)
        assert (
            target.hostname == "127.0.0.1"
            and target.port == 19000
            and s3_bucket.bucket in target.path
        )
        async with aiohttp.ClientSession(
            headers={"User-Agent": "Star Dream AI support@xmyun.org"}
        ) as client:
            async with client.put(
                url, data=b"multipart", allow_redirects=False
            ) as response:
                assert response.status == 200
                etag = response.headers["ETag"]
        for invalid in (
            [{"etag": etag}],
            [{"partNumber": 1, "etag": etag}, {"n": 1, "etag": etag}],
        ):
            assert (
                await s.post(
                    base + "/complete", dict(s.payload, seq=4, parts=invalid), s.token
                )
            ).status_code == 422
        complete = await s.post(
            base + "/complete",
            dict(s.payload, seq=4, parts=[{"n": 1, "etag": etag}]),
            s.token,
        )
        assert complete.json()["state"] == "completed"
        assert await get_bytes(s3_bucket, key) == b"multipart"
    finally:
        await store.cleanup_expired_sessions(now=s.now + timedelta(days=2))
