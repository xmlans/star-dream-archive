"""Black-box regression tests for Gate 2 security, validation, and lifecycle fixes."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI
from pydantic import ValidationError

from btrixcloud.background_jobs import BackgroundJobOps
from btrixcloud.crawls import CrawlOps, init_crawls_api
from btrixcloud.models import Organization, StorageRef, User, UserRole
from btrixcloud.sd.agent_api import init_sd_agent_api
from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.branding import BrandingStore, IndexHtmlCache
from btrixcloud.sd.cron import CronError, parse_cron
from btrixcloud.sd.docker_crawl_manager import (
    FEATURE_UNAVAILABLE_DETAIL,
    DockerCrawlManager,
)
from btrixcloud.sd.executors.agent import AgentExecutor
from btrixcloud.sd.external_links import ExternalLink
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.nodes import NodesStore
from btrixcloud.sd.portal import normalize_url
from btrixcloud.sd.scheduler import Scheduler
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.settings_api import init_sd_settings_api
from btrixcloud.sd.ssrf import EndpointPolicy, UnsafeUrlError, check_url
from btrixcloud.sd.storage_models import (
    StorageBackendIn,
    StorageBackendUpdate,
    normalize_access_endpoint,
    normalize_endpoint_url,
)
from btrixcloud.sd.storage_select import StorageSelectionError
from btrixcloud.sd.task_queue import TaskQueue
from btrixcloud.sd.upload_sessions import UploadSessionStore, validate_object_key
from btrixcloud.storages import StorageOps
from btrixcloud.utils import dt_now
from test_sd._fake_mongo import FakeDatabase
from test_sd.asgi import make_client

# ---------------------------------------------------------------------------
# 1. ssrf.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://@8.8.8.8/",
        "https://example.com/\x7f",
        "https://example.com/a\x7fb",
    ],
)
async def test_ssrf_blocks_empty_userinfo_and_del(bad_url: str):
    with pytest.raises(UnsafeUrlError) as exc_info:
        await check_url(bad_url, EndpointPolicy())
    assert exc_info.value.code == "invalid_url"


@pytest.mark.asyncio
async def test_ssrf_allows_bracketed_ipv6_loopback_policy():
    await check_url("http://[::1]/", EndpointPolicy(["[::1]"]))


# ---------------------------------------------------------------------------
# 2. storage_models.py
# ---------------------------------------------------------------------------


def test_storage_models_url_and_credential_validation():
    with pytest.raises(ValueError):
        normalize_endpoint_url("https://@s3.example.com/")

    for bad_access in ("/data/../admin/", "/\\evil.com/"):
        with pytest.raises(ValueError):
            normalize_access_endpoint(bad_access)

    base_kwargs = {
        "name": "Pool",
        "endpointUrl": "https://s3.example.com/",
        "bucket": "archive-bucket",
    }
    for key_field in ("accessKey", "secretKey"):
        for ws in (" ", "\t", " \n "):
            kwargs = {
                **base_kwargs,
                "accessKey": "ak",
                "secretKey": "sk",
                key_field: ws,
            }
            with pytest.raises(ValidationError):
                StorageBackendIn(**kwargs)
            with pytest.raises(ValidationError):
                StorageBackendUpdate(**{key_field: ws})

    empty_update = StorageBackendUpdate(accessKey="", secretKey="")
    assert empty_update.accessKey is None
    assert empty_update.secretKey is None


# ---------------------------------------------------------------------------
# 3. external_links.py + CrawlOps.get_crawl_out
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://@evil.com/file",
        "https://example.com/file\x7f",
    ],
)
def test_external_links_rejects_userinfo_and_del(bad_url: str):
    with pytest.raises(ValidationError):
        ExternalLink(label="Mirror", url=bad_url)


@pytest.mark.asyncio
async def test_crawl_ops_get_crawl_out_strips_external_links_on_non_public_workflow():
    mdb = FakeDatabase()
    oid = uuid4()
    cid = uuid4()
    private_coll_id = uuid4()
    crawl_id = "crawl-ext-1"
    await mdb["collections"].insert_one(
        {
            "_id": private_coll_id,
            "oid": oid,
            "name": "Private",
            "slug": "private",
            "access": "private",
        }
    )
    await mdb["crawls"].insert_one(
        {
            "_id": crawl_id,
            "oid": oid,
            "cid": cid,
            "type": "crawl",
            "state": "complete",
            "userid": uuid4(),
            "started": dt_now(),
            "collectionIds": [private_coll_id],
            "externalLinks": [
                {
                    "id": "m1",
                    "label": "Mirror",
                    "url": "https://mirror.example.com/a.wacz",
                }
            ],
        }
    )

    org = SimpleNamespace(
        id=oid,
        name="Org",
        storageQuota=0,
        execMinutesQuota=0,
    )
    ops = CrawlOps.__new__(CrawlOps)
    ops.crawls = mdb["crawls"]
    ops.colls = SimpleNamespace(collections=mdb["collections"])
    ops.orgs = SimpleNamespace(
        get_org_by_id=AsyncMock(return_value=org),
        storage_quota_reached=MagicMock(return_value=False),
        exec_mins_quota_reached=MagicMock(return_value=False),
    )

    public_workflow_view = await ops.get_crawl_out(
        crawl_id, org=org, skip_resources=True, cid=cid
    )
    assert public_workflow_view.externalLinks == []

    org_view = await ops.get_crawl_out(crawl_id, org=org, skip_resources=True, cid=None)
    assert len(org_view.externalLinks) == 1


# ---------------------------------------------------------------------------
# 4. portal.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://example.com/\x7f",
        "https://example.com:/a",
    ],
)
def test_portal_normalize_url_rejects_del_and_empty_port(bad_url: str):
    with pytest.raises(ValueError, match="invalid_url"):
        normalize_url(bad_url)


# ---------------------------------------------------------------------------
# 5. cron.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr", ["0 0 * * fri-sun", "0 0 * * mon-sun", "0 0 * * sat-sun"]
)
def test_cron_sunday_wrapping_ranges(expr: str):
    spec = parse_cron(expr)
    # 2026-12-20 is a Sunday
    assert spec.day_matches(datetime(2026, 12, 20, tzinfo=UTC).date()) is True


def test_cron_none_raises_cron_error():
    with pytest.raises(CronError):
        parse_cron(None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 6. indexes.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_sd_indexes_creates_ttl_index_on_sd_locks(mdb):
    await create_sd_indexes(mdb)
    info = await mdb["sd_locks"].index_information()
    ttl_indexes = [
        spec
        for spec in info.values()
        if spec.get("key") == [("expiresAt", 1)] and spec.get("expireAfterSeconds") == 0
    ]
    assert len(ttl_indexes) == 1


# ---------------------------------------------------------------------------
# 7. background_jobs.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_delete_org_files_jobs_when_default_primary_is_none(monkeypatch):
    mdb = FakeDatabase()
    monkeypatch.setenv("SD_SECRETS_KEY", base64.b64encode(b"x" * 32).decode("ascii"))
    monkeypatch.setenv("DEPLOY_MODE", "docker")
    monkeypatch.delenv("STORAGES_JSON", raising=False)
    monkeypatch.setattr(StorageOps, "default_storages", {})
    monkeypatch.setattr(StorageOps, "default_primary", None)
    monkeypatch.setattr(StorageOps, "default_replicas", [])

    storage_ops = StorageOps(
        SimpleNamespace(set_default_primary_storage=MagicMock()),
        None,
        mdb,
    )
    assert storage_ops.default_primary is None

    bg_ops = BackgroundJobOps(
        mdb,
        email=None,
        user_manager=None,
        org_ops=None,
        crawl_manager=DockerCrawlManager(mdb),
        storage_ops=storage_ops,
    )
    org = SimpleNamespace(id=uuid4())

    await bg_ops.create_delete_org_files_jobs(org)  # type: ignore[arg-type]
    assert await mdb["jobs"].count_documents({}) == 0
    assert await mdb["sd_org_cleanups"].count_documents({"_id": org.id}) == 1


# ---------------------------------------------------------------------------
# 8. upload_sessions.py
# ---------------------------------------------------------------------------


def test_upload_sessions_validate_object_key_rejects_trailing_newline():
    oid = uuid4()
    assert validate_object_key(f"{oid}/crawl-1.wacz", oid) is True
    assert validate_object_key(f"{oid}/crawl-1.wacz\n", oid) is False


# ---------------------------------------------------------------------------
# 9. scheduler.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_select_bucket_no_storage_available():
    mdb = FakeDatabase()
    queue = TaskQueue(mdb, AuditLog(mdb))
    storage_ops = SimpleNamespace(
        registry=SimpleNamespace(is_loaded=MagicMock(return_value=False)),
    )
    scheduler = Scheduler(
        mdb,
        queue,
        SettingsStore(mdb, ttl=0),
        storage_ops,
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
    )
    task = await queue.enqueue(crawl_id="c-no-storage", oid=uuid4())
    org = SimpleNamespace(storage=None)
    with pytest.raises(StorageSelectionError) as exc_info:
        await scheduler._select_bucket(task, org)  # pylint: disable=protected-access
    assert exc_info.value.code == "no_storage_available"


@pytest.mark.asyncio
async def test_scheduler_k8s_dispatch_error_fails_starting_crawl_and_recomputes_stats():
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    mdb = FakeDatabase()
    audit = AuditLog(mdb)
    queue = TaskQueue(mdb, audit, clock=lambda: now)
    settings_store = SettingsStore(mdb, ttl=0)

    oid = uuid4()
    cid = uuid4()
    uid = uuid4()
    crawl_id = "c-dispatch-fail"
    await mdb["crawls"].insert_one(
        {
            "_id": crawl_id,
            "oid": oid,
            "cid": cid,
            "type": "crawl",
            "state": "starting",
            "userid": uid,
            "started": now,
        }
    )
    await queue.enqueue(crawl_id=crawl_id, oid=oid, cid=cid)

    org = SimpleNamespace(
        id=oid,
        slug="org-slug",
        storage=StorageRef("default"),
        quotas=SimpleNamespace(maxConcurrentCrawls=0),
    )
    crawlconfig = SimpleNamespace(
        id=cid,
        oid=oid,
        lastStartedBy=uid,
        modifiedBy=uid,
        createdBy=uid,
        profileid=None,
        proxyId=None,
        dedupeCollId=None,
        crawlerChannel="default",
        browserWindows=1,
        crawlTimeout=0,
        maxCrawlSize=0,
        crawlFilenameTemplate=None,
        config=SimpleNamespace(seedFileId=None),
    )
    registry = SimpleNamespace(
        has_refreshed=MagicMock(return_value=True),
        is_loaded=MagicMock(return_value=True),
        select_primary=AsyncMock(return_value="pool-a"),
        require_writable=AsyncMock(),
    )
    storage_ops = SimpleNamespace(
        registry=registry,
        ensure_storage_secret=AsyncMock(),
        record_crawl_storage=AsyncMock(),
        get_recorded_crawl_storage=AsyncMock(return_value=None),
    )
    crawl_config_ops = SimpleNamespace(
        get_crawl_config=AsyncMock(return_value=crawlconfig),
        get_warc_prefix=MagicMock(return_value="org-slug"),
        default_filename_template="@ts.wacz",
        is_single_page=MagicMock(return_value=False),
        stats_recompute_last=AsyncMock(return_value=True),
        profiles=SimpleNamespace(
            get_profile_storage=AsyncMock(return_value=None),
            get_profile_filename_proxy_channel=AsyncMock(return_value=("", None, None)),
        ),
    )
    crawl_manager = SimpleNamespace(
        has_storage_secret=AsyncMock(),
        new_crawl_job=AsyncMock(side_effect=RuntimeError("k8s down")),
    )
    scheduler = Scheduler(
        mdb,
        queue,
        settings_store,
        storage_ops,
        SimpleNamespace(get_org_by_id=AsyncMock(return_value=org)),
        SimpleNamespace(
            get_crawl_raw=AsyncMock(return_value={"userid": str(uid), "manual": True})
        ),
        crawl_config_ops,
        crawl_manager,
        clock=lambda: now,
    )

    stats = await scheduler.tick()
    assert stats.dispatched == 0
    assert stats.skipped == 1

    crawl_doc = await mdb["crawls"].find_one({"_id": crawl_id})
    assert crawl_doc["state"] == "failed"
    assert crawl_doc["finished"] == now
    crawl_config_ops.stats_recompute_last.assert_awaited_once_with(cid, 0, 1, 0)


# ---------------------------------------------------------------------------
# 10. executors/agent.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_build_task_spec_forces_save_profile_false_when_profile_key_set():
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    mdb = FakeDatabase()
    queue = TaskQueue(mdb, clock=lambda: now)
    executor = AgentExecutor(mdb, queue, clock=lambda: now)
    oid = uuid4()
    task = await queue.enqueue(crawl_id="c-profile", oid=oid)
    node = node_from_id("node-1")
    claimed = await executor.dispatch(task, node, "default")
    assert claimed is not None

    spec = await executor.build_task_spec(
        claimed,
        profile_key=f"{oid}/profiles/prof.tar.gz",
    )
    assert spec["profileKey"] == f"{oid}/profiles/prof.tar.gz"
    assert spec["args"]["saveProfile"] is False


def node_from_id(node_id: str):
    from btrixcloud.sd.nodes import NodeDoc

    return NodeDoc(id=node_id, name=node_id, created=datetime(2026, 12, 20, tzinfo=UTC))


# ---------------------------------------------------------------------------
# 11. agent_api.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exit_code", "reason"),
    [
        (14, "size-limit"),
        (15, "time-limit"),
    ],
)
async def test_agent_task_finished_maps_limit_exit_codes_to_complete_without_retry(
    mdb, exit_code: int, reason: str, monkeypatch
):
    monkeypatch.delenv("SD_AGENT_ALLOW_INSECURE", raising=False)
    await create_sd_indexes(mdb)
    now = dt_now()
    queue = TaskQueue(mdb, clock=lambda: now)
    nodes = NodesStore(mdb, clock=lambda: now)
    settings = SettingsStore(mdb, ttl=0)
    executor = AgentExecutor(mdb, queue, nodes, settings, clock=lambda: now)
    client = make_client(
        init_sd_agent_api,
        nodes,
        queue,
        UploadSessionStore(mdb, settings, clock=lambda: now),
        executor,
        settings,
        clock=lambda: now,
    )

    created = (
        await client.request(
            "POST", "/api/sd/nodes", {"name": f"worker-{exit_code}"}, scheme="https"
        )
    ).json()
    registered = (
        await client.request(
            "POST",
            "/api/agent/register",
            {"code": created["registrationCode"]},
            scheme="https",
        )
    ).json()
    token = registered["token"]
    node = await nodes.get_node(registered["nodeId"])

    crawl_id = f"crawl-limit-{exit_code}"
    oid = uuid4()
    await mdb["crawls"].insert_one(
        {
            "_id": crawl_id,
            "oid": oid,
            "type": "crawl",
            "state": "running",
            "started": now,
            "files": [{"filename": f"{oid}/limit.wacz", "size": 0}],
        }
    )
    task = await queue.enqueue(crawl_id=crawl_id, oid=oid)
    task = await executor.dispatch(task, node, "default")
    lease_id = str(task.lease.id)
    path = f"/api/agent/tasks/{task.id}"

    ack_resp = await client.request(
        "POST",
        path + "/ack",
        {"leaseId": lease_id, "seq": 1},
        scheme="https",
        token=token,
    )
    assert ack_resp.status_code == 200

    fin_resp = await client.request(
        "POST",
        path + "/finished",
        {"leaseId": lease_id, "seq": 2, "exitCode": exit_code, "reason": reason},
        scheme="https",
        token=token,
    )
    assert fin_resp.status_code == 200
    body = fin_resp.json()
    assert body["requeued"] is False
    assert body["state"] == "complete"

    updated_task = await queue.get_task(task.id)
    assert updated_task.state == "done"
    assert updated_task.attempt == 1
    assert (await mdb["crawls"].find_one({"_id": crawl_id}))["state"] == "complete"


# ---------------------------------------------------------------------------
# 12. docker_crawl_manager.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_docker_crawl_manager_shutdown_crawl_returns_not_found_when_no_active_agent():
    mdb = FakeDatabase()
    mgr = DockerCrawlManager(mdb)
    assert await mgr.shutdown_crawl("missing-crawl") == {"error": "Not Found"}

    # Even if a task exists on k8s or in a terminal state, it must not match
    queue = TaskQueue(mdb)
    await queue.enqueue(crawl_id="queued-crawl", oid=uuid4())
    assert await mgr.shutdown_crawl("queued-crawl") == {"error": "Not Found"}


# ---------------------------------------------------------------------------
# 13. crawls.py scale_crawl
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["docker_manager", "agent_executor"])
async def test_scale_crawl_returns_400_without_mutating_crawls(case: str, monkeypatch):
    monkeypatch.setenv("DEPLOY_MODE", "k8s")
    mdb = FakeDatabase()
    oid = uuid4()
    crawl_id = f"crawl-scale-{case}"
    user = User(
        id=uuid4(),
        name="Admin",
        email="admin@example.com",
        is_superuser=True,
        is_verified=True,
        hashed_password="x",
    )
    org = Organization(
        id=oid,
        name="Org",
        slug="org",
        created=dt_now(),
        users={str(user.id): UserRole.OWNER},
        storage=StorageRef("default"),
    )
    original_crawl = {
        "_id": crawl_id,
        "oid": oid,
        "cid": uuid4(),
        "type": "crawl",
        "state": "running",
        "userid": user.id,
        "started": dt_now(),
        "scale": 1,
        "browserWindows": 1,
        "config": {"seeds": [{"url": "https://example.com"}]},
    }
    await mdb["crawls"].insert_one(dict(original_crawl))

    if case == "agent_executor":
        queue = TaskQueue(mdb)
        task = await queue.enqueue(
            crawl_id=crawl_id, oid=oid, cid=original_crawl["cid"]
        )
        await queue.coll.update_one(
            {"_id": task.id},
            {"$set": {"state": "running", "executor": "agent", "nodeId": "n1"}},
        )
        crawl_manager = SimpleNamespace(
            scale_crawl=AsyncMock(return_value={"success": True})
        )
    else:
        crawl_manager = DockerCrawlManager(mdb)

    async def user_dep():
        yield user

    router = APIRouter()
    orgs = SimpleNamespace(
        org_viewer_dep=lambda: org,
        org_crawl_dep=lambda: org,
    )
    storage_ops = SimpleNamespace(registry=SimpleNamespace(mdb=mdb, audit=None))
    init_crawls_api(
        crawl_manager,
        router,
        user_dep,
        mdb,
        SimpleNamespace(),  # user_manager
        orgs,
        SimpleNamespace(
            set_crawl_ops=MagicMock(),
            stats_recompute_last=AsyncMock(),
        ),
        SimpleNamespace(set_crawl_ops=MagicMock()),
        storage_ops,
        SimpleNamespace(set_crawl_ops=MagicMock()),
        SimpleNamespace(),
        SimpleNamespace(),
    )
    app = FastAPI()
    app.include_router(router, prefix="/api")

    sent = [False]
    out = {"status": 0, "body": b""}
    raw = json.dumps({"browserWindows": 4}).encode()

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

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "path": f"/api/orgs/{oid}/crawls/{crawl_id}/scale",
            "raw_path": f"/api/orgs/{oid}/crawls/{crawl_id}/scale".encode(),
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "server": ("t", 80),
            "client": ("c", 1),
            "scheme": "http",
        },
        receive,
        send,
    )
    assert out["status"] == 400
    assert json.loads(out["body"].decode())["detail"] == FEATURE_UNAVAILABLE_DETAIL

    after = await mdb["crawls"].find_one({"_id": crawl_id})
    assert after["scale"] == 1
    assert after["browserWindows"] == 1


# ---------------------------------------------------------------------------
# 14. settings_api.py SVG favicon security headers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_settings_api_svg_favicon_headers(mdb):
    branding = BrandingStore(mdb)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>'
    await branding.upload_asset("favicon", svg, "image/svg+xml")

    user = SimpleNamespace(id=uuid4(), email="guest@example.com", is_superuser=False)

    async def user_dep():
        yield user

    router = APIRouter()
    init_sd_settings_api(
        router,
        mdb,
        SettingsStore(mdb),
        branding,
        AuditLog(mdb),
        user_dep,
        index_cache=IndexHtmlCache(branding),
    )
    app = FastAPI()
    app.include_router(router, prefix="/api")

    out: dict = {"status": 0, "headers": {}, "body": b""}

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
            out["headers"] = {
                k.decode("latin1").lower(): v.decode("latin1")
                for k, v in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": "/api/sd/branding/favicon",
            "raw_path": b"/api/sd/branding/favicon",
            "query_string": b"",
            "headers": [],
            "server": ("t", 80),
            "client": ("c", 1),
            "scheme": "http",
        },
        receive,
        send,
    )
    assert out["status"] == 200
    assert out["headers"]["content-type"] == "image/svg+xml"
    assert out["headers"]["content-security-policy"] == "default-src 'none'"
    assert out["headers"]["x-content-type-options"] == "nosniff"
    assert out["body"] == svg
