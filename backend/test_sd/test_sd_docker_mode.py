"""Tests for Docker deploy mode (DockerCrawlManager, startup/ops, and API gates)."""

from __future__ import annotations

import base64
import copy
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI, HTTPException

from btrixcloud import main_migrations, main_worker
from btrixcloud import ops as ops_mod
from btrixcloud.background_jobs import BackgroundJobOps
from btrixcloud.basecrawls import BaseCrawlOps
from btrixcloud.colls import init_collections_api
from btrixcloud.crawl_logs import CrawlLogOps
from btrixcloud.crawlconfigs import init_crawl_config_api
from btrixcloud.crawls import init_crawls_api
from btrixcloud.emailsender import EmailSender
from btrixcloud.file_uploads import FileUploadOps
from btrixcloud.invites import InviteOps
from btrixcloud.models import (
    BgJobType,
    Collection,
    CrawlConfigIn,
    Organization,
    RawCrawlConfig,
    StorageRef,
    User,
    UserRole,
)
from btrixcloud.orgs import init_orgs_api
from btrixcloud.profiles import init_profiles_api
from btrixcloud.sd.docker_crawl_manager import (
    FEATURE_UNAVAILABLE_DETAIL,
    WORKER_JOBS_COLLECTION,
    WORKER_SCHEDULES_COLLECTION,
    DockerCrawlManager,
)
from btrixcloud.sd.runtime import DeployMode
from btrixcloud.sd.task_queue import TASKS_COLLECTION
from btrixcloud.sd.worker_bg import docker_worker_jobs
from btrixcloud.storages import StorageOps
from btrixcloud.users import UserManager
from btrixcloud.utils import dt_now
from btrixcloud.webhooks import EventWebhookOps
from test_sd._fake_mongo import (
    FakeCollection,
    FakeDatabase,
    _apply_update,
    _get_path,
    _matches,
)
from test_sd.asgi import AsgiClient


class _DockerFakeCollection(FakeCollection):
    """Extend FakeCollection with delete_one and distinct used by Docker-mode ops."""

    async def delete_one(self, query: dict) -> SimpleNamespace:
        for idx, doc in enumerate(self.docs):
            if _matches(doc, query):
                self.docs.pop(idx)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def distinct(self, field: str, query: dict | None = None) -> list:
        seen = []
        for doc in self.docs:
            if not _matches(doc, query):
                continue
            exists, val = _get_path(doc, field)
            if exists and val not in seen:
                seen.append(copy.deepcopy(val))
        return seen


class _DockerFakeDatabase(FakeDatabase):
    def __getitem__(self, name: str) -> _DockerFakeCollection:
        if name not in self._collections:
            unique = ("crawlId",) if name == TASKS_COLLECTION else ()
            self._collections[name] = _DockerFakeCollection(name, unique_fields=unique)
        return self._collections[name]  # type: ignore[return-value]

    def get_collection(self, name: str, **_kwargs) -> _DockerFakeCollection:
        return self[name]


def _set_docker_env(monkeypatch, *, clear_optional: bool = True) -> None:
    monkeypatch.setenv("DEPLOY_MODE", "docker")
    monkeypatch.setenv(
        "SD_SECRETS_KEY", base64.b64encode(os.urandom(32)).decode("ascii")
    )
    monkeypatch.setattr(StorageOps, "default_storages", {})
    monkeypatch.setattr(StorageOps, "default_primary", None)
    monkeypatch.setattr(StorageOps, "default_replicas", [])
    if clear_optional:
        for var in (
            "STORAGES_JSON",
            "CRAWLER_CHANNELS_JSON",
            "DEFAULT_CRAWL_FILENAME_TEMPLATE",
            "EMAIL_TEMPLATE_ENDPOINT",
            "KUBERNETES_SERVICE_HOST",
            "SD_INIT_STORAGE_ENDPOINT",
            "SD_INIT_STORAGE_BUCKET",
            "SD_INIT_STORAGE_ACCESS_KEY",
            "SD_INIT_STORAGE_SECRET_KEY",
        ):
            monkeypatch.delenv(var, raising=False)


# ============================================================================
# DockerCrawlManager


@pytest.mark.asyncio
async def test_docker_crawl_manager_never_calls_k8s(monkeypatch):
    import kubernetes_asyncio.config as k8s_config

    load_incluster = MagicMock(side_effect=AssertionError("k8s should not be called"))
    monkeypatch.setattr(k8s_config, "load_incluster_config", load_incluster)

    mdb = _DockerFakeDatabase()
    mgr = DockerCrawlManager(mdb)

    await mgr.ensure_cleanup_seed_file_cron_job_exists()
    await mgr.ensure_retry_stuck_uploads_cron_job_exists()
    await mgr.ensure_file_replication_cron_job_exists(replicas_configured=False)
    await mgr.run_optimize_pages_job()
    assert await mgr.get_running_background_job_count("") == 1
    assert await mgr.validate_k8s_obj_exists("job", "anything") is False
    assert mgr.get_redis_url("crawl-1") == ""
    assert await mgr.get_redis_client("") is None
    await mgr.reload_running_crawl_config("crawl-1")
    await mgr.rollover_restart_crawl("crawl-1")
    await mgr.delete_dedupe_index_resources("oid", str(uuid4()))
    load_incluster.assert_not_called()


@pytest.mark.asyncio
async def test_docker_crawl_manager_enqueues_background_jobs_and_counts():
    mdb = _DockerFakeDatabase()
    mgr = DockerCrawlManager(mdb)
    oid = str(uuid4())
    coll_id = str(uuid4())

    opt_id = await mgr.run_optimize_pages_job(scale=3)
    opt_doc = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": opt_id})
    assert opt_doc is not None
    assert opt_doc["jobType"] == BgJobType.OPTIMIZE_PAGES.value
    assert opt_doc["state"] == "pending"
    assert opt_doc["params"] == {"scale": 3}

    # First call enqueues update-coll-<id>; second call without existing_job_id does not reset active job
    coll_job_id = await mgr.run_update_coll_stats_job(oid, coll_id)
    assert coll_job_id == f"update-coll-{coll_id}"
    await mdb[WORKER_JOBS_COLLECTION].update_one(
        {"_id": coll_job_id}, {"$set": {"state": "running"}}
    )
    await mgr.run_update_coll_stats_job(oid, coll_id)
    still_running = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": coll_job_id})
    assert still_running["state"] == "running"

    # Delayed vs immediate org files deletion
    before = dt_now()
    imm_id, imm_sched = await mgr.run_delete_org_files_job(
        StorageRef("default"), "http://minio:9000", f"{oid}/", oid, delay_days=0
    )
    del_id, del_sched = await mgr.run_delete_org_files_job(
        StorageRef("replica"), "http://minio:9000", f"{oid}/", oid, delay_days=7
    )
    assert imm_sched is None
    assert del_sched == "delay:7d"
    imm_doc = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": imm_id})
    del_doc = await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": del_id})
    assert imm_doc["runAt"] >= before - timedelta(seconds=2)
    assert imm_doc["runAt"] <= before + timedelta(seconds=10)
    assert del_doc["runAt"] >= before + timedelta(days=6, hours=23)

    # Other job types
    rep_job, rep_sched = await mgr.run_delete_replica_job(
        oid,
        StorageRef("replica"),
        f"bucket/{oid}/a.wacz",
        "http://minio:9000",
        delay_days=3,
    )
    assert rep_sched == "delay:3d"
    assert (await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": rep_job}))[
        "jobType"
    ] == BgJobType.DELETE_REPLICA.value

    copy_id = await mgr.run_copy_replicas_job(
        StorageRef("default"),
        StorageRef("replica"),
        "http://p:9000",
        "p/",
        "http://r:9000",
        "r/",
    )
    assert (await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": copy_id}))[
        "jobType"
    ] == BgJobType.COPY_REPLICAS.value

    del_org_id = await mgr.run_delete_org_job(oid)
    recalc_id = await mgr.run_recalculate_org_stats_job(oid)
    readd_id = await mgr.run_re_add_org_pages_job(
        oid, crawl_type="crawl", crawl_id="c1"
    )
    post_id = await mgr.run_postprocess_upload_job(oid, "up-1")
    assert await mgr.has_job(post_id) is True
    assert (await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": del_org_id}))[
        "jobType"
    ] == BgJobType.DELETE_ORG.value
    assert (await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": recalc_id}))[
        "jobType"
    ] == BgJobType.RECALCULATE_ORG_STATS.value
    assert (await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": readd_id}))[
        "crawlId"
    ] == "c1"

    # Label selector counts
    assert (
        await mgr.get_running_background_job_count(
            f"btrix.org={oid},job_type={BgJobType.UPDATE_COLL_STATS.value},btrix.collid={coll_id}"
        )
        == 1
    )
    assert await mgr.get_running_background_job_count(f"btrix.org={oid}") == 8

    # Delete scheduled deletion job removes pending, preserves running
    await mgr.delete_scheduled_deletion_job(del_id)
    assert await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": del_id}) is None
    await mgr.delete_scheduled_deletion_job(coll_job_id)
    assert await mdb[WORKER_JOBS_COLLECTION].find_one({"_id": coll_job_id}) is not None

    with pytest.raises(HTTPException) as exc_info:
        await mgr.create_scheduled_deletion_job(
            "bad-1", BgJobType.OPTIMIZE_PAGES.value, {}, 1
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "invalid_job_type"


@pytest.mark.asyncio
async def test_docker_crawl_manager_cron_schedules_and_task_commands(monkeypatch):
    mdb = _DockerFakeDatabase()
    mgr = DockerCrawlManager(mdb)

    monkeypatch.setenv("CLEANUP_JOB_CRON_SCHEDULE", "15 2 * * 0")
    monkeypatch.setenv("RETRY_STUCK_UPLOADS_CRON_SCHEDULE", "*/10 * * * *")
    monkeypatch.setenv("REPLICATION_JOB_CRON_SCHEDULE", "0 */4 * * *")

    await mgr.ensure_cleanup_seed_file_cron_job_exists()
    await mgr.ensure_retry_stuck_uploads_cron_job_exists()
    await mgr.ensure_file_replication_cron_job_exists(replicas_configured=True)

    c_doc = await mdb[WORKER_SCHEDULES_COLLECTION].find_one(
        {"_id": "cleanup-seed-files-cron"}
    )
    r_doc = await mdb[WORKER_SCHEDULES_COLLECTION].find_one(
        {"_id": "retry-stuck-uploads-cron"}
    )
    rep_doc = await mdb[WORKER_SCHEDULES_COLLECTION].find_one(
        {"_id": "replicate-files-cron"}
    )
    assert c_doc["cronExpr"] == "15 2 * * 0"
    assert r_doc["cronExpr"] == "*/10 * * * *"
    assert rep_doc["cronExpr"] == "0 */4 * * *"

    await mgr.ensure_file_replication_cron_job_exists(replicas_configured=False)
    assert (
        await mdb[WORKER_SCHEDULES_COLLECTION].find_one({"_id": "replicate-files-cron"})
        is None
    )

    # shutdown_crawl & pause_resume_crawl update sd_crawl_tasks desired commands
    await mdb[TASKS_COLLECTION].insert_many(
        [
            {
                "_id": uuid4(),
                "crawlId": "agent-crawl",
                "executor": "agent",
                "state": "running",
                "desired": {"pause": False, "stop": False, "cancel": False},
            },
            {
                "_id": uuid4(),
                "crawlId": "k8s-crawl",
                "executor": "k8s",
                "state": "running",
                "desired": {"pause": False, "stop": False, "cancel": False},
            },
        ]
    )

    await mgr.shutdown_crawl("agent-crawl", graceful=True)
    await mgr.shutdown_crawl("k8s-crawl", graceful=False)
    agent_task = await mdb[TASKS_COLLECTION].find_one({"crawlId": "agent-crawl"})
    k8s_task = await mdb[TASKS_COLLECTION].find_one({"crawlId": "k8s-crawl"})
    assert agent_task["desired"]["stop"] is True
    assert k8s_task["desired"]["cancel"] is False  # only executor == "agent"

    await mgr.shutdown_crawl("agent-crawl", graceful=False)
    agent_task = await mdb[TASKS_COLLECTION].find_one({"crawlId": "agent-crawl"})
    assert agent_task["desired"]["cancel"] is True

    await mgr.pause_resume_crawl("agent-crawl", paused_at=datetime.now(UTC))
    assert (await mdb[TASKS_COLLECTION].find_one({"crawlId": "agent-crawl"}))[
        "desired"
    ]["pause"] is True
    await mgr.pause_resume_crawl("agent-crawl", paused_at=None)
    assert (await mdb[TASKS_COLLECTION].find_one({"crawlId": "agent-crawl"}))[
        "desired"
    ]["pause"] is False


@pytest.mark.asyncio
async def test_docker_crawl_manager_k8s_only_methods_raise_400():
    mdb = _DockerFakeDatabase()
    mgr = DockerCrawlManager(mdb)

    calls = [
        mgr.run_profile_browser(
            "u",
            "o",
            "https://example.com",
            StorageRef("default"),
            "default",
            "img",
            "IfNotPresent",
        ),
        mgr.keep_alive_profile_browser("b-1"),
        mgr.get_profile_browser_metadata("b-1"),
        mgr.delete_profile_browser("b-1"),
        mgr.create_qa_crawl_job(
            SimpleNamespace(), StorageRef("default"), "u", "f.wacz", "src"
        ),
        mgr.create_crawl_job(
            SimpleNamespace(), StorageRef("default"), "u", "p", "f", "", "", True, ""
        ),
        mgr.scale_crawl("c-1", scale=2, browser_windows=4),
    ]
    for coro in calls:
        with pytest.raises(HTTPException) as exc:
            await coro
        assert exc.value.status_code == 400
        assert exc.value.detail == FEATURE_UNAVAILABLE_DETAIL


# ============================================================================
# Docker mode startup / ops


@pytest.mark.asyncio
async def test_init_ops_and_org_startup_in_docker_mode_with_unset_envs(monkeypatch):
    _set_docker_env(monkeypatch, clear_optional=True)
    mdb = _DockerFakeDatabase()
    fake_client = SimpleNamespace(close=MagicMock())
    monkeypatch.setattr(ops_mod, "init_db", lambda: (fake_client, mdb))

    result = ops_mod.init_ops()
    org_ops = result[0]
    crawl_config_ops = result[1]
    storage_ops = result[8]
    crawl_manager = result[15]

    assert isinstance(crawl_manager, DockerCrawlManager)
    assert storage_ops.default_storages == {}
    assert storage_ops.default_primary is None
    assert storage_ops.secret_sync is None
    assert crawl_config_ops.default_filename_template == "@ts-@hostsuffix.wacz"
    assert "default" in crawl_config_ops.crawler_images_map

    email = EmailSender()
    assert email.email_template_endpoint == ""
    with pytest.raises(HTTPException) as exc:
        await email._send_encrypted("a@example.com", "verifyEmail")
    assert exc.value.status_code == 503
    assert exc.value.detail == "email_template_not_configured"

    # OrgOps.create_default_org() + check_all_org_default_storages() with empty sd_storage_backends
    await org_ops.create_default_org()
    default_org = await org_ops.get_default_org()
    assert default_org.default is True
    assert default_org.storage is None
    await org_ops.check_all_org_default_storages()


@pytest.mark.asyncio
async def test_bootstrap_docker_storage_from_env(monkeypatch):
    _set_docker_env(monkeypatch, clear_optional=True)
    mdb = _DockerFakeDatabase()
    org_ops = SimpleNamespace(set_default_primary_storage=MagicMock())
    storage_ops = StorageOps(org_ops, None, mdb)

    # Without SD_INIT_STORAGE_* -> False
    assert await storage_ops.bootstrap_docker_storage_from_env() is False

    monkeypatch.setenv("SD_INIT_STORAGE_ENDPOINT", "http://minio:9000")
    monkeypatch.setenv("SD_INIT_STORAGE_BUCKET", "btrix-pool")
    monkeypatch.setenv("SD_INIT_STORAGE_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("SD_INIT_STORAGE_SECRET_KEY", "miniosecret")
    monkeypatch.setenv("SD_INIT_STORAGE_PROVIDER", "minio")

    created = await storage_ops.bootstrap_docker_storage_from_env()
    assert created is True
    assert storage_ops.registry.is_loaded() is True
    backend = storage_ops.registry.get_cached_backend("default")
    assert backend is not None
    assert backend.bucket == "btrix-pool"
    assert backend.accessAddressingStyle == "path"

    allowlist = await storage_ops.sd_settings.storage_allowlist()
    assert "minio" in allowlist

    # Idempotent: second call sees existing record and returns False
    assert await storage_ops.bootstrap_docker_storage_from_env() is False


def test_main_worker_build_jobs_docker_vs_k8s():
    docker_names = [j.name for j in main_worker.build_jobs(DeployMode.DOCKER)]
    k8s_names = [j.name for j in main_worker.build_jobs(DeployMode.K8S)]

    for job in docker_worker_jobs():
        assert job.name in docker_names
        assert job.name not in k8s_names


@pytest.mark.asyncio
async def test_main_migrations_and_main_worker_allow_missing_k8s_host_in_docker(
    monkeypatch,
):
    _set_docker_env(monkeypatch, clear_optional=True)
    mdb = _DockerFakeDatabase()
    fake_client = SimpleNamespace(close=MagicMock())
    storage_ops = SimpleNamespace(
        bootstrap_docker_storage_from_env=AsyncMock(return_value=True),
        init_registry_with_retry=AsyncMock(),
        run_registry_refresh_loop=AsyncMock(return_value=None),
        registry=SimpleNamespace(none_readable=MagicMock(return_value=False)),
    )
    fake_ops = (
        SimpleNamespace(),  # 0 org_ops
        SimpleNamespace(),  # 1 crawl_config_ops
        SimpleNamespace(),  # 2 base_crawl_ops
        SimpleNamespace(),  # 3 crawl_ops
        SimpleNamespace(),  # 4 upload_ops
        SimpleNamespace(),  # 5 page_ops
        SimpleNamespace(),  # 6 coll_ops
        SimpleNamespace(),  # 7 profile_ops
        storage_ops,  # 8 storage_ops
        SimpleNamespace(),  # 9 bg_job_ops
        SimpleNamespace(),  # 10 event_webhook_ops
        SimpleNamespace(),  # 11 user_manager
        SimpleNamespace(),  # 12 invite_ops
        SimpleNamespace(),  # 13 file_ops
        SimpleNamespace(),  # 14 crawl_log_ops
        DockerCrawlManager(mdb),  # 15 crawl_manager
        fake_client,  # 16 dbclient
        mdb,  # 17 mdb
    )

    # main_migrations.main()
    monkeypatch.setattr(main_migrations, "init_logging", lambda: None)
    monkeypatch.setattr(main_migrations, "init_ops", lambda: fake_ops)
    monkeypatch.setattr(main_migrations, "ensure_feature_version", AsyncMock())
    monkeypatch.setattr(main_migrations, "update_and_prepare_db", AsyncMock())
    assert await main_migrations.main() == 0
    storage_ops.bootstrap_docker_storage_from_env.assert_awaited_once()

    # main_worker.main()
    monkeypatch.setattr(main_worker, "init_logging", lambda: None)
    monkeypatch.setattr(main_worker, "register_exit_handler", lambda: None)
    monkeypatch.setattr(main_worker, "init_ops", lambda: fake_ops)
    monkeypatch.setattr(main_worker, "await_db_and_migrations", AsyncMock())
    monkeypatch.setattr(main_worker, "write_heartbeats", AsyncMock(return_value=None))
    monkeypatch.setattr(main_worker, "run_as_leader", AsyncMock(return_value=None))
    assert await main_worker.main() == 0
    fake_client.close.assert_called_once()


# ============================================================================
# HTTP 400 feature_unavailable_in_deploy_mode on k8s-only API routes


@pytest.mark.asyncio
async def test_k8s_only_api_routes_return_400_in_docker_mode(monkeypatch):
    _set_docker_env(monkeypatch, clear_optional=True)
    mdb = _DockerFakeDatabase()
    fake_client = SimpleNamespace(close=MagicMock())
    oid = uuid4()
    coll_id = uuid4()
    crawl_id = "crawl-docker-1"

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
        name="Docker Org",
        slug="docker-org",
        created=dt_now(),
        users={str(user.id): UserRole.OWNER},
        storage=StorageRef("default"),
    )
    await mdb["organizations"].insert_one(org.to_dict())
    await mdb["collections"].insert_one(
        Collection(
            id=coll_id,
            oid=oid,
            name="Col 1",
            slug="col-1",
            created=dt_now(),
            modified=dt_now(),
        ).to_dict()
    )
    await mdb["crawls"].insert_one(
        {
            "_id": crawl_id,
            "oid": oid,
            "cid": uuid4(),
            "type": "crawl",
            "state": "running",
            "userid": user.id,
            "started": dt_now(),
        }
    )

    async def user_dep():
        yield user

    router = APIRouter()
    email = EmailSender()
    invites = InviteOps(mdb, email)
    user_manager = UserManager(mdb, email, invites)
    crawl_manager = DockerCrawlManager(mdb)
    org_ops = init_orgs_api(
        router, fake_client, mdb, user_manager, crawl_manager, invites, user_dep
    )
    event_webhook_ops = EventWebhookOps(mdb, org_ops)
    crawl_log_ops = CrawlLogOps(mdb, org_ops)
    storage_ops = StorageOps(org_ops, crawl_manager, mdb)
    file_ops = FileUploadOps(mdb, org_ops, storage_ops)
    bg_ops = BackgroundJobOps(
        mdb, email, user_manager, org_ops, crawl_manager, storage_ops
    )
    profile_ops = init_profiles_api(
        mdb, org_ops, crawl_manager, storage_ops, bg_ops, user_dep
    )
    crawl_config_ops = init_crawl_config_api(
        router,
        fake_client,
        mdb,
        user_dep,
        user_manager,
        org_ops,
        crawl_manager,
        profile_ops,
        file_ops,
        storage_ops,
    )
    coll_ops = init_collections_api(
        router,
        mdb,
        org_ops,
        storage_ops,
        crawl_manager,
        event_webhook_ops,
        bg_ops,
        user_dep,
    )
    base_init = (
        router,
        user_dep,
        mdb,
        user_manager,
        org_ops,
        crawl_config_ops,
        coll_ops,
        storage_ops,
        event_webhook_ops,
        bg_ops,
        crawl_log_ops,
    )
    base_crawl_ops = BaseCrawlOps(*base_init[2:])
    crawls_ops = init_crawls_api(crawl_manager, *base_init)
    org_ops.set_ops(
        base_crawl_ops,
        profile_ops,
        coll_ops,
        bg_ops,
        SimpleNamespace(),
        file_ops,
        crawl_config_ops,
        storage_ops,
    )
    crawl_config_ops.set_coll_ops(coll_ops)
    crawl_config_ops.set_crawl_ops(crawls_ops)

    router.include_router(org_ops.router)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    client = AsgiClient(app)

    k8s_only_requests = [
        # profiles
        ("POST", f"/api/orgs/{oid}/profiles/browser", {"url": "https://example.com"}),
        ("POST", f"/api/orgs/{oid}/profiles/browser/br-1/ping", None),
        (
            "POST",
            f"/api/orgs/{oid}/profiles/browser/br-1/navigate",
            {"url": "https://example.com"},
        ),
        ("GET", f"/api/orgs/{oid}/profiles/browser/br-1", None),
        ("GET", f"/api/orgs/{oid}/profiles/browser/br-1/access", None),
        ("DELETE", f"/api/orgs/{oid}/profiles/browser/br-1", None),
        # crawls (scale, QA, live-Redis queue/exclusions)
        ("POST", f"/api/orgs/{oid}/crawls/{crawl_id}/scale", {"scale": 2}),
        ("POST", f"/api/orgs/{oid}/crawls/{crawl_id}/qa/start", None),
        ("GET", f"/api/orgs/{oid}/crawls/{crawl_id}/queue?offset=0&count=10", None),
        ("GET", f"/api/orgs/{oid}/crawls/{crawl_id}/queueMatchAll?regex=abc", None),
        ("POST", f"/api/orgs/{oid}/crawls/{crawl_id}/exclusions?regex=abc", None),
        ("DELETE", f"/api/orgs/{oid}/crawls/{crawl_id}/exclusions?regex=abc", None),
        # crawlconfigs (proxy)
        (
            "POST",
            f"/api/orgs/{oid}/crawlconfigs/",
            CrawlConfigIn(
                name="With Proxy",
                proxyId="proxy-1",
                config=RawCrawlConfig(seeds=[{"url": "https://example.com"}]),
            ).model_dump(mode="json"),
        ),
    ]

    for method, path, body in k8s_only_requests:
        resp = await client.request(method, path, body)
        assert resp.status_code == 400, (
            f"{method} {path} -> {resp.status_code}: {resp.text}"
        )
        assert resp.json()["detail"] == FEATURE_UNAVAILABLE_DETAIL

    proxies_resp = await client.get(f"/api/orgs/{oid}/crawlconfigs/crawler-proxies")
    assert proxies_resp.status_code == 200
    assert proxies_resp.json()["servers"] == []
