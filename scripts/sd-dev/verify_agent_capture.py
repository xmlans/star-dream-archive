"""Opt-in loopback integration with a cached crawler image, MongoDB and MinIO.

Run from backend with the local test environment set and SD_TEST_CRAWLER_IMAGE
set to the immutable ID of the locally inspected Browsertrix image. The crawler
runs without a network or mounts. A stdio bridge carries the original signed
requests and responses between the crawler and the real Agent gateway.
"""

import asyncio
import base64
import gzip
import hashlib
import io
import json
import os
import re
import socket
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode
from uuid import uuid4
from zipfile import ZipFile

import aiohttp
import pytest
import uvicorn
from aiohttp.test_utils import TestServer
from fastapi import APIRouter, FastAPI

from btrixcloud.colls import init_collections_api
from btrixcloud.crawls import CrawlOps
from btrixcloud.sd.agent_api import init_sd_agent_api
from btrixcloud.sd.branding import BrandingStore
from btrixcloud.sd.executors.agent import AgentExecutor
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.nodes import NodesStore
from btrixcloud.sd.portal import rebuild_crawl
from btrixcloud.sd.portal_api import init_portal_api
from btrixcloud.sd.task_queue import TaskQueue
from btrixcloud.sd.upload_sessions import UploadSessionStore
from btrixcloud.utils import dt_now
from test_sd.asgi import AsgiClient, make_client
from test_sd.conftest import SD_TEST_MONGO_URL, SD_TEST_S3_ENDPOINT, get_bytes

pytest_plugins = ["test_sd.conftest"]
ROOT = Path(__file__).resolve().parents[2]
UA = "Star Dream AI support@xmyun.org"


@pytest.fixture(scope="session", autouse=True)
def isolated():
    assert SD_TEST_MONGO_URL in {
        "mongodb://127.0.0.1:27018",
        "mongodb://127.0.0.1:27018/?directConnection=true",
    }
    assert SD_TEST_S3_ENDPOINT.rstrip("/") == "http://127.0.0.1:19000"
    image = os.environ["SD_TEST_CRAWLER_IMAGE"]
    assert re.fullmatch("sha256:[0-9a-f]{64}", image)
    return image


def container_cmd(image, entrypoint):
    return [
        "docker",
        "--context",
        "desktop-linux",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--network",
        "none",
        "--security-opt",
        "no-new-privileges:true",
        "--memory",
        "2g",
        "--cpus",
        "2",
        "--entrypoint",
        entrypoint,
        image,
    ]


async def capture(image, creds, template, argv, gateway):
    script = (ROOT / "backend/test_sd/crawler_capture.py").read_text(encoding="utf-8")
    proc = await asyncio.create_subprocess_exec(
        *container_cmd(image, "python3"),
        "-u",
        "-c",
        script,
        "--gateway",
        template,
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    stdin, stdout = proc.stdin, proc.stdout
    peers = {}
    pages = None

    async def send_response(idx, reader):
        while True:
            chunk = await reader.read(16384)
            stdin.write(
                json.dumps([idx, base64.b64encode(chunk).decode()]).encode() + b"\n"
            )
            await stdin.drain()
            if not chunk:
                break

    try:
        stdin.write(
            json.dumps(
                {
                    "prefix": creds.store_path,
                    "access": creds.access_key,
                    "secret": creds.secret_key,
                    "token": creds.webhook_token,
                }
            ).encode()
            + b"\n"
        )
        await stdin.drain()
        async with asyncio.timeout(150), asyncio.TaskGroup() as group:
            while line := await stdout.readline():
                frame = json.loads(line)
                if isinstance(frame, dict):
                    pages = frame["pages"]
                    break
                idx, data = frame
                if data and idx not in peers:
                    reader, writer = await asyncio.open_connection(
                        "127.0.0.1", gateway.port
                    )
                    peers[idx] = writer
                    group.create_task(send_response(idx, reader))
                if data:
                    peers[idx].write(base64.b64decode(data, validate=True))
                    await peers[idx].drain()
                elif idx in peers:
                    peers.pop(idx).close()
            for writer in peers.values():
                writer.close()
    finally:
        for writer in peers.values():
            writer.close()
        stdin.close()
        code = await proc.wait()
    assert code == 0 and pages
    return pages


async def check_uploads(notices, oid, s3_bucket):
    assert [item["completed"] for item in notices] == [False, True]
    segments = []
    all_warcs = []
    for notice in notices:
        body = await get_bytes(s3_bucket, f"{oid}/" + notice["path"])
        assert notice["hash"] == hashlib.sha256(body).hexdigest()
        assert notice["size"] == len(body)
        assert notice["filename"] == f"http://127.0.0.1:8112/sd/{oid}/" + notice["path"]
        with ZipFile(io.BytesIO(body)) as archive:
            assert archive.testzip() is None
            assert "datapackage.json" in archive.namelist()
            warcs = [
                gzip.decompress(archive.read(n))
                for n in archive.namelist()
                if n.endswith(".warc.gz")
            ]
            all_warcs.extend(warcs)
            assert any(b"archive-test-" in warc for warc in warcs)
        segments.append((notice, body))
    assert len({notice["path"] for notice, _ in segments}) == 2
    for page in ("one", "two"):
        assert any(f"archive-test-{page}".encode() in warc for warc in all_warcs)
    return segments


async def check_replay(image, mdb, oid, segments, storage):
    """Search the actual page records and use portal deep links in ReplayWeb.page."""
    coll = uuid4()
    await mdb.collections.insert_one(
        {
            "_id": coll,
            "oid": oid,
            "name": "Local",
            "slug": "local",
            "access": "public",
            "allowPublicDownload": True,
        }
    )
    await mdb.crawls.update_one(
        {"_id": "offline-agent"}, {"$set": {"collectionIds": [coll]}}
    )
    await rebuild_crawl(mdb, "offline-agent")
    app, router = FastAPI(), APIRouter()
    init_portal_api(router, mdb, BrandingStore(mdb))
    orgs = SimpleNamespace(
        get_org_by_slug=AsyncMock(return_value=SimpleNamespace(id=oid, slug="test")),
        org_owner_dep=lambda: None,
        org_crawl_dep=lambda: None,
        org_viewer_dep=lambda: None,
        org_public=lambda: None,
    )
    init_collections_api(router, mdb, orgs, storage, None, None, None, lambda: None)
    app.include_router(router, prefix="/api")
    result = await AsgiClient(app).get(
        "/api/sd/public/captures?"
        + urlencode({"url": "http://127.0.0.1:8111/", "prefix": 1})
    )
    items = result.json()["items"]
    assert {item["url"] for item in items} == {
        "http://127.0.0.1:8111/one",
        "http://127.0.0.1:8111/two",
    }
    make_links = """
import { readFileSync } from "node:fs";
import { buildReplayUrl } from "./frontend/src/features/sd/portal-helpers.ts";
const items = JSON.parse(readFileSync(0, "utf8"));
console.log(JSON.stringify(items.map(i => buildReplayUrl(i.orgSlug, i.collections[0].slug, i.url, i.ts))));
"""
    links = json.loads(
        await asyncio.to_thread(
            subprocess.check_output,
            ["node", "--input-type=module", "-e", make_links],
            cwd=ROOT,
            input=json.dumps(items).encode(),
            timeout=10,
        )
    )
    resources = [
        {
            "name": n["path"],
            "hash": n["hash"],
            "size": n["size"],
            "archive": base64.b64encode(body).decode(),
        }
        for n, body in segments
    ]
    script = Path(__file__).with_name("replay_capture.cjs").read_text(encoding="utf-8")
    # Exercise real Mongo membership, MinIO object reads and the HTTP stream.
    # Replay again using only the downloaded WACZ, with no original segments.
    async with (
        loopback(app) as url,
        aiohttp.ClientSession(headers={"User-Agent": UA}) as session,
    ):
        endpoint = (
            url + "/api/public/orgs/test/collections/local/download-site?host=127.0.0.1"
        )
        async with session.get(endpoint) as resp:
            assert resp.status == 200, await resp.text()
            exported = await resp.read()
            assert resp.content_length == len(exported)
        await mdb.collections.update_one(
            {"_id": coll}, {"$set": {"allowPublicDownload": False}}
        )
        async with session.get(endpoint) as resp:
            assert resp.status == 403
    site = {
        "name": "127.0.0.1.wacz",
        "hash": hashlib.sha256(exported).hexdigest(),
        "size": len(exported),
        "archive": base64.b64encode(exported).decode(),
    }
    await asyncio.to_thread(
        subprocess.run,
        [*container_cmd(image, "node"), "-e", script],
        input=json.dumps({"links": links, "resources": [site]}).encode(),
        check=True,
        timeout=75,
    )
    await asyncio.to_thread(
        subprocess.run,
        [*container_cmd(image, "node"), "-e", script],
        input=json.dumps({"links": links, "resources": resources}).encode(),
        check=True,
        timeout=75,
    )


@asynccontextmanager
async def loopback(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                lifespan="off",
                access_log=False,
                log_config=None,
                proxy_headers=False,
            )
        )
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if running.done():
                        await running
                        raise RuntimeError("loopback server stopped")
                    await asyncio.sleep(0.01)
            yield url
        finally:
            server.should_exit = True
            await running


@pytest.mark.asyncio
async def test_capture_to_agent_and_control_plane(
    isolated, mdb, sd_ops, s3_bucket, tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(ROOT / "agent"))
    monkeypatch.setenv("SD_AGENT_ALLOW_INSECURE", "1")
    from sd_agent import main
    from sd_agent.config import AgentConfig, validate_and_build_crawler_args
    from sd_agent.redis_relay import ProgressSnapshot

    await create_sd_indexes(mdb)
    await sd_ops.registry.refresh()
    oid = uuid4()
    argv = validate_and_build_crawler_args(
        {
            "workers": 1,
            "generateWACZ": True,
            "writePagesToRedis": True,
            "logErrorsToRedis": True,
        },
        redis_store_url="redis://127.0.0.1:6379/0",
    )
    org = SimpleNamespace(
        id=oid, readOnly=False, quotas=SimpleNamespace(storageQuota=0)
    )
    org_ops = AsyncMock()
    org_ops.get_org_by_id.return_value = org
    org_ops.exec_mins_quota_reached = Mock(return_value=False)
    await mdb.organizations.insert_one({"_id": oid, "name": "test", "slug": "test"})
    await mdb.crawls.insert_one(
        {
            "_id": "offline-agent",
            "oid": oid,
            "type": "crawl",
            "state": "starting",
            "started": dt_now(),
        }
    )
    crawls = CrawlOps.__new__(CrawlOps)
    crawls.crawls = mdb.crawls
    nodes = NodesStore(mdb)
    queue = TaskQueue(mdb)
    settings = sd_ops.sd_settings
    executor = AgentExecutor(mdb, queue, nodes, settings)
    api = make_client(
        init_sd_agent_api,
        nodes,
        queue,
        UploadSessionStore(mdb, settings, storage_ops=sd_ops),
        executor,
        settings,
        crawl_ops=crawls,
        org_ops=org_ops,
        storage_ops=sd_ops,
    )
    enrollment = (await api.post("/api/sd/nodes", {"name": "local-test"})).json()
    docker, relay = AsyncMock(), AsyncMock()
    docker.create_and_start_crawler.return_value = "local-test"
    docker.list_images.return_value = []
    docker.get_docker_version.return_value = "local"
    docker.inspect_container.return_value = SimpleNamespace(running=False, exit_code=0)
    ready = asyncio.Event()

    async with (
        loopback(api.app) as url,
        aiohttp.ClientSession(headers={"User-Agent": UA}) as session,
    ):
        client = main.ControlPlaneHttpClient(url, session=session)
        config = AgentConfig(
            main_url=url,
            allow_insecure=True,
            data_dir=tmp_path,
            registration_code=enrollment["registrationCode"],
        )
        runtime = main.AgentRuntime(
            config,
            docker_ctl=docker,
            redis_relay=relay,
            control_plane=client,
            s3_session=session,
        )
        # Hold the simulated container's exit until the real upload callback has returned.
        snapshots = relay.drain_progress

        async def drain(*args):
            await ready.wait()
            return await snapshots(*args)

        relay.drain_progress = drain
        monkeypatch.setattr(main, "RELAY_INTERVAL_SECONDS", 0.01)
        try:
            await runtime.ensure_registered()
            node = await nodes.get_node(runtime.store.load_node_id())
            task = await queue.enqueue(crawl_id="offline-agent", oid=oid)
            task = await executor.dispatch(task, node, "default")
            await runtime.heartbeat_once()
            tid = str(task.id)
            assert (await queue.get_task(task.id)).state == "running"
            creds = runtime.gateway.get_creds_for_task(tid)
            assert creds.lease_id == str(task.lease.id)
            notices = []
            uploads = []

            @aiohttp.web.middleware
            async def observe(request, handler):
                if request.path.startswith("/_hook/"):
                    notices.append(await request.json())
                else:
                    assert request.headers.get("Authorization", "").startswith(
                        "AWS4-HMAC-SHA256 "
                    )
                    uploads.append(request.method)
                response = await handler(request)
                assert response.status == 200, (request.method, response.status)
                return response

            app = runtime.gateway.build_app()
            app.middlewares.append(observe)
            async with TestServer(app, host="127.0.0.1") as gateway:
                task_env = docker.create_and_start_crawler.await_args.kwargs["task_env"]
                pages = await capture(
                    isolated, creds, task_env["STORE_FILENAME"], argv, gateway
                )
                assert uploads == ["PUT", "PUT"]
                segments = await check_uploads(notices, oid, s3_bucket)
                stats = {
                    "found": 2,
                    "done": 2,
                    "size": sum(len(body) for _, body in segments),
                }
                snapshots.side_effect = [
                    ProgressSnapshot("running", stats, pages=pages),
                    ProgressSnapshot("running", stats),
                ]
            monitor = runtime._monitors[tid]
            ready.set()
            await asyncio.wait_for(monitor, timeout=10)
            assert (await queue.get_task(task.id)).state == "done"
            crawl = await mdb.crawls.find_one({"_id": "offline-agent"})
            assert crawl["state"] == "complete" and crawl["stats"]["done"] == 2
            assert len(crawl["files"]) == 2
            for record, (notice, body) in zip(crawl["files"], segments, strict=True):
                assert record["filename"] == f"{oid}/" + notice["path"]
                assert await get_bytes(s3_bucket, record["filename"]) == body
            assert await mdb.pages.count_documents({"oid": oid}) == 2
            assert not runtime._used_slots and not runtime._tasks
            await check_replay(isolated, mdb, oid, segments, sd_ops)
        finally:
            await runtime.close()


@pytest.mark.asyncio
async def test_disconnect_and_reassignment(mdb, monkeypatch):
    """Close a real listener, wait for grace and retry, reject old HTTP reports."""
    monkeypatch.syspath_prepend(str(ROOT / "agent"))
    monkeypatch.setenv("SD_AGENT_ALLOW_INSECURE", "1")
    from sd_agent.main import (
        ControlPlaneHttpClient,
        LeaseRevokedError,
        TokenRevokedError,
    )

    from btrixcloud.sd.settings import SettingsStore

    await create_sd_indexes(mdb)
    settings = SettingsStore(mdb)
    policy = await settings.update_system(
        {
            "scheduler": {
                "leaseSeconds": 7,
                "heartbeatSeconds": 1,
                "offlineAfterSeconds": 5,
                "offlineGraceSeconds": 4,
                "retryBackoffSeconds": 2,
            }
        }
    )
    nodes = NodesStore(mdb)
    queue = TaskQueue(mdb)
    executor = AgentExecutor(mdb, queue, nodes, settings)
    api = make_client(
        init_sd_agent_api,
        nodes,
        queue,
        UploadSessionStore(mdb, settings),
        executor,
        settings,
    )
    oid = uuid4()
    await mdb.crawls.insert_one(
        {"_id": "disconnect", "type": "crawl", "state": "starting", "oid": oid}
    )
    task = await queue.enqueue(crawl_id="disconnect", oid=oid)
    tid = str(task.id)

    async with aiohttp.ClientSession(
        headers={"User-Agent": UA}, timeout=aiohttp.ClientTimeout(total=5)
    ) as session:

        async def enroll(base, name):
            client = ControlPlaneHttpClient(base, session=session)
            code = (await api.post("/api/sd/nodes", {"name": name})).json()[
                "registrationCode"
            ]
            registration = await client.register(code, {})
            client.token = registration["token"]
            node = await nodes.get_node(registration["nodeId"])
            return client, node

        async with loopback(api.app) as first:
            old, original = await enroll(first, "first")
            await executor.dispatch(task, original, "default", settings=policy)
            spec = (await old.heartbeat({}, []))["assign"][0]
            await old.ack_task(tid, spec["leaseId"], 1)
            assert spec["env"]["STORE_FILENAME"].endswith("-a1.wacz")
            prior = [{"taskId": tid, "leaseId": spec["leaseId"]}]
            assert not (await old.heartbeat({}, prior))["revoke"]

        with pytest.raises(aiohttp.ClientConnectionError):
            await old.heartbeat({}, prior)
        async with asyncio.timeout(20):
            while dt_now() < (await queue.get_task(task.id)).lease.expiresAt:
                await asyncio.sleep(0.15)
            assert await executor.sweep_leases(policy) == 0
            assert (await queue.get_task(task.id)).state == "running"
            while not await executor.sweep_leases(policy):
                await asyncio.sleep(0.2)
            retry = await queue.get_task(task.id)
            assert retry.state == "queued" and retry.lease is None
            assert retry.history[-1].reason == "lease_revoked:node_offline"
            assert not await executor.dispatch(
                task, original, "default", settings=policy
            )
            while dt_now() < retry.nextAttemptAt:
                await asyncio.sleep(0.15)

        async with loopback(api.app) as second:
            new, replacement = await enroll(second, "second")
            claims = await asyncio.gather(
                *(
                    executor.dispatch(retry, replacement, "default", settings=policy)
                    for _ in range(2)
                )
            )
            assert sum(bool(claim) for claim in claims) == 1
            assignment = (await new.heartbeat({}, []))["assign"][0]
            assert assignment["env"]["STORE_FILENAME"].endswith("-a2.wacz")
            assert assignment["leaseId"] != spec["leaseId"]
            await new.ack_task(tid, assignment["leaseId"], 1)
            old.base_url = second
            assert (await old.heartbeat({}, prior))["revoke"] == [tid]
            with pytest.raises(LeaseRevokedError):
                await old.report_finished(
                    tid, spec["leaseId"], 2, exit_code=0, reason="complete"
                )
            with pytest.raises(LeaseRevokedError):
                await old.report_file(
                    tid,
                    spec["leaseId"],
                    3,
                    {"key": f"{oid}/late.wacz", "size": 2, "hash": "a" * 64},
                )
            await nodes.revoke_node(original.id)
            with pytest.raises(TokenRevokedError):
                await old.heartbeat({}, prior)
            current = await queue.get_task(task.id)
            assert current.state == "running" and current.nodeId == replacement.id
            assert (
                str(current.lease.id) == assignment["leaseId"] and current.lastSeq == 1
            )
            assert not (await mdb.crawls.find_one({"_id": "disconnect"})).get("files")
