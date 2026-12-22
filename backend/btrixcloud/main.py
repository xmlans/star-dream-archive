"""
main file for browsertrix-api system
supports docker and kubernetes based deployments of multiple browsertrix-crawlers
"""

import os
import sys

import structlog
from fastapi import FastAPI, HTTPException
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.routing import APIRouter
from pydantic import BaseModel

from .logger import create_request_logging_middleware, init_logging
from .auth import JWT_TOKEN_LIFETIME
from .background_jobs import init_background_jobs_api
from .basecrawls import init_base_crawls_api
from .colls import init_collections_api
from .crawl_logs import CrawlLogOps
from .crawlconfigs import init_crawl_config_api
from .crawlmanager import CrawlManager
from .crawls import init_crawls_api
from .db import await_db_and_migrations, init_db
from .emailsender import EmailSender
from .file_uploads import init_file_uploads_api
from .invites import init_invites
from .orgs import init_orgs_api
from .pages import init_pages_api
from .profiles import init_profiles_api
from .sd.agent_api import init_sd_agent_api
from .sd.branding import BrandingStore
from .sd.docker_crawl_manager import DockerCrawlManager
from .sd.executors.agent import AgentExecutor
from .sd.media_api import init_media_api
from .sd.nodes import NodesStore
from .sd.portal_api import init_portal_api
from .sd.runtime import DeployMode, SdFeatures, get_deploy_mode, get_sd_features
from .sd.settings_api import init_sd_settings_api
from .sd.storage_admin import StorageAdmin
from .sd.storage_api import init_sd_storage_api
from .sd.storage_ops_api import init_sd_storage_ops_api
from .sd.storage_ops_service import StorageOpsService
from .sd.storage_verify import FileChecks
from .sd.task_queue import TaskQueue
from .sd.tasks_api import init_sd_tasks_api
from .sd.upload_sessions import UploadSessionStore
from .storages import StorageOps, init_storages_api
from .subs import init_subs_api
from .uploads import init_uploads_api
from .users import init_user_manager, init_users_api
from .utils import btrix_env, is_bool, register_exit_handler, run_async_task
from .version import __version__
from .webhooks import init_event_webhooks_api

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

API_PREFIX = "/api"

OPENAPI_URL = API_PREFIX + "/openapi.json"

app_root = FastAPI(
    docs_url=None,
    redoc_url=None,
    OPENAPI_URL=OPENAPI_URL,
    version=__version__,
)

app_root.middleware("http")(create_request_logging_middleware(logger))

db_inited = {"inited": False}

tags = [
    "crawlconfigs",
    "crawls",
    "settings",
    "auth",
    "users",
    "organizations",
    "profiles",
    "uploads",
    "all-crawls",
    "qa",
    "pages",
    "collections",
    "webhooks",
    "jobs",
    "invites",
    "subscriptions",
    "userfiles",
]


# ============================================================================
def make_schema():
    """make custom openapi schema"""
    schema = get_openapi(
        title="Browsertrix",
        description="""\
The Browsertrix API provides access to all aspects of the Browsertrix app.

See [https://docs.browsertrix.com/](https://docs.browsertrix.com/) for more info on deploying Browsertrix\
        """,
        summary="Browsertrix Crawling System API",
        version=__version__,
        terms_of_service="https://webrecorder.net/legal/browsertrix-terms-and-conditions/",
        contact={
            "name": "Browsertrix",
            "url": "https://webrecorder.net/browsertrix",
            "email": "info@webrecorder.net",
        },
        license_info={
            "name": "AGPL v3",
            "url": "https://www.gnu.org/licenses/agpl-3.0.en.html",
        },
        routes=app_root.routes,
        webhooks=app_root.webhooks.routes,
        tags=[{"name": tag} for tag in tags],
    )
    schema["info"]["x-logo"] = {"url": "/docs-logo.svg"}
    return schema


# ============================================================================
class SettingsResponse(BaseModel):
    """/api/settings response model"""

    registrationEnabled: bool

    jwtTokenLifetime: int

    defaultBehaviorTimeSeconds: int
    defaultPageLoadTimeSeconds: int

    maxPagesPerCrawl: int
    numBrowsersPerInstance: int
    maxBrowserWindows: int

    billingEnabled: bool

    docsUrl: str = ""
    signUpUrl: str = ""

    salesEmail: str = ""
    supportEmail: str = ""

    localesEnabled: list[str] | None

    pausedExpiryMinutes: int
    rateLimitDurationMinutes: int
    sdFeatures: SdFeatures


# ============================================================================
def startup_ready(db_state: dict[str, bool], storage_ops: StorageOps) -> bool:
    """/healthzStartup: DB available and migrations done, and the storage
    registry loaded once (until then every new file fails with 503
    storage_registry_not_ready, so the pod must not get traffic yet), and in
    k8s mode the first crawler Secret sync done (storage-<id> Secrets exist).
    Stays not ready while records exist but none can be decrypted."""
    return (
        bool(db_state.get("inited"))
        and storage_ops.registry.has_refreshed()
        and not storage_ops.registry.none_readable()
        and storage_ops.secrets_ready()
    )


# ============================================================================
# pylint: disable=too-many-locals, too-many-statements, duplicate-code
def main() -> None:
    """init browsertrix api"""

    logger.info("starting", btrix_env=btrix_env)

    app = APIRouter()

    email = EmailSender()
    deploy_mode = get_deploy_mode()

    # pylint: disable=import-outside-toplevel
    if deploy_mode != DeployMode.DOCKER and not os.environ.get(
        "KUBERNETES_SERVICE_HOST"
    ):
        logger.critical(
            "kubernetes_not_detected",
            message=(
                "Sorry, the Browsertrix Backend must be run inside a Kubernetes environment. "
                "Kubernetes not detected (KUBERNETES_SERVICE_HOST is not set), Exiting"
            ),
        )
        sys.exit(1)

    dbclient, mdb = init_db()

    crawl_manager: CrawlManager | DockerCrawlManager = (
        DockerCrawlManager(mdb) if deploy_mode == DeployMode.DOCKER else CrawlManager()
    )

    settings = SettingsResponse(
        registrationEnabled=is_bool(os.environ.get("REGISTRATION_ENABLED")),
        jwtTokenLifetime=JWT_TOKEN_LIFETIME,
        defaultBehaviorTimeSeconds=int(
            os.environ.get("DEFAULT_BEHAVIOR_TIME_SECONDS", 300)
        ),
        defaultPageLoadTimeSeconds=int(
            os.environ.get("DEFAULT_PAGE_LOAD_TIME_SECONDS", 120)
        ),
        maxPagesPerCrawl=int(os.environ.get("MAX_PAGES_PER_CRAWL", 0)),
        numBrowsersPerInstance=int(os.environ.get("NUM_BROWSERS", 1)),
        maxBrowserWindows=int(os.environ.get("MAX_BROWSER_WINDOWS", 8)),
        billingEnabled=is_bool(os.environ.get("BILLING_ENABLED")),
        docsUrl=os.environ.get("DOCS_URL", ""),
        signUpUrl=os.environ.get("SIGN_UP_URL", ""),
        salesEmail=os.environ.get("SALES_EMAIL", ""),
        supportEmail=os.environ.get("EMAIL_SUPPORT", ""),
        localesEnabled=(
            [lang.strip() for lang in os.environ.get("LOCALES_ENABLED", "").split(",")]
            if os.environ.get("LOCALES_ENABLED")
            else None
        ),
        pausedExpiryMinutes=int(os.environ.get("PAUSED_CRAWL_LIMIT_MINUTES", 10080)),
        rateLimitDurationMinutes=int(
            os.environ.get("RATE_LIMIT_DURATION_MINUTES", 720)
        ),
        sdFeatures=get_sd_features(get_deploy_mode()),
    )

    invites = init_invites(mdb, email)

    user_manager = init_user_manager(mdb, email, invites)

    current_active_user, shared_secret_or_superuser = init_users_api(app, user_manager)

    org_ops = init_orgs_api(
        app,
        dbclient,
        mdb,
        user_manager,
        crawl_manager,
        invites,
        current_active_user,
    )

    init_subs_api(app, mdb, org_ops, user_manager, shared_secret_or_superuser)

    event_webhook_ops = init_event_webhooks_api(mdb, org_ops, app_root)

    crawl_log_ops = CrawlLogOps(mdb, org_ops)

    storage_ops = init_storages_api(
        org_ops, crawl_manager, app, mdb, current_active_user
    )

    branding_store = BrandingStore(mdb)
    init_portal_api(app, mdb, branding_store)
    init_media_api(app, mdb, storage_ops, org_ops, current_active_user)
    init_sd_settings_api(
        app,
        mdb,
        storage_ops.sd_settings,
        branding_store,
        storage_ops.registry.audit,
        current_active_user,
    )

    init_sd_storage_api(
        app,
        StorageAdmin(
            storage_ops.registry,
            storage_ops.sd_settings,
            secret_sync=storage_ops.secret_sync,
        ),
        current_active_user,
    )

    # Star Dream 1B: storage jobs, run by the sd-worker
    init_sd_storage_ops_api(
        app,
        StorageOpsService(mdb, storage_ops.registry),
        FileChecks(mdb),
        current_active_user,
    )

    file_ops = init_file_uploads_api(mdb, org_ops, storage_ops, current_active_user)

    background_job_ops = init_background_jobs_api(
        app,
        mdb,
        email,
        user_manager,
        org_ops,
        crawl_manager,
        storage_ops,
        current_active_user,
    )

    profiles = init_profiles_api(
        mdb,
        org_ops,
        crawl_manager,
        storage_ops,
        background_job_ops,
        current_active_user,
    )

    crawl_config_ops = init_crawl_config_api(
        app,
        dbclient,
        mdb,
        current_active_user,
        user_manager,
        org_ops,
        crawl_manager,
        profiles,
        file_ops,
        storage_ops,
    )

    coll_ops = init_collections_api(
        app,
        mdb,
        org_ops,
        storage_ops,
        crawl_manager,
        event_webhook_ops,
        background_job_ops,
        current_active_user,
    )

    base_crawl_init = (
        app,
        current_active_user,
        # to basecrawls
        mdb,
        user_manager,
        org_ops,
        crawl_config_ops,
        coll_ops,
        storage_ops,
        event_webhook_ops,
        background_job_ops,
        crawl_log_ops,
    )

    base_crawl_ops = init_base_crawls_api(crawl_manager, *base_crawl_init)

    crawls = init_crawls_api(crawl_manager, *base_crawl_init)

    task_queue = TaskQueue(mdb, storage_ops.registry.audit)
    init_sd_tasks_api(
        app,
        task_queue,
        storage_ops.sd_settings,
        storage_ops.registry.audit,
        crawls,
        current_active_user,
    )

    upload_ops = init_uploads_api(*base_crawl_init)

    page_ops = init_pages_api(
        app,
        mdb,
        crawls,
        org_ops,
        storage_ops,
        background_job_ops,
        coll_ops,
        crawl_config_ops,
        current_active_user,
    )

    base_crawl_ops.set_page_ops(page_ops)
    crawls.set_page_ops(page_ops)
    upload_ops.set_page_ops(page_ops)

    nodes = NodesStore(mdb, storage_ops.registry.audit)
    init_sd_agent_api(
        app,
        nodes,
        task_queue,
        UploadSessionStore(mdb, storage_ops.sd_settings, storage_ops=storage_ops),
        AgentExecutor(
            mdb,
            task_queue,
            nodes,
            storage_ops.sd_settings,
            org_ops=org_ops,
            crawl_config_ops=crawl_config_ops,
            crawl_ops=crawls,
            file_ops=file_ops,
            profile_ops=profiles,
        ),
        storage_ops.sd_settings,
        current_active_user,
        crawl_ops=crawls,
        org_ops=org_ops,
        crawl_config_ops=crawl_config_ops,
        page_ops=page_ops,
        coll_ops=coll_ops,
        crawl_log_ops=crawl_log_ops,
        event_webhook_ops=event_webhook_ops,
        storage_ops=storage_ops,
        profile_ops=profiles,
    )

    org_ops.set_ops(
        base_crawl_ops,
        profiles,
        coll_ops,
        background_job_ops,
        page_ops,
        file_ops,
        crawl_config_ops,
        storage_ops,
    )

    user_manager.set_ops(org_ops, crawl_config_ops, base_crawl_ops)

    background_job_ops.set_ops(base_crawl_ops, profiles)

    crawl_config_ops.set_coll_ops(coll_ops)

    coll_ops.set_page_ops(page_ops)

    # await db init, migrations should have already completed in init containers
    run_async_task(await_db_and_migrations(mdb, db_inited))

    # registry cache + crawler storage Secrets (falls back to Helm storages
    # until sd_0001 has run; Secrets are only synced in k8s mode)
    async def _init_and_refresh_storage() -> None:
        if deploy_mode == DeployMode.DOCKER:
            try:
                await storage_ops.bootstrap_docker_storage_from_env()
            # pylint: disable=broad-exception-caught
            except Exception:
                logger.exception("sd_docker_storage_bootstrap_failed")
        await storage_ops.run_registry_refresh_loop(
            sync_secrets=deploy_mode == DeployMode.K8S
        )

    run_async_task(_init_and_refresh_storage())

    run_async_task(background_job_ops.ensure_cron_jobs_exist())

    app.include_router(org_ops.router)

    @app.get("/settings", tags=["settings"], response_model=SettingsResponse)
    async def get_settings() -> SettingsResponse:
        if not db_inited.get("inited"):
            raise HTTPException(status_code=503, detail="not_ready_yet")
        return settings

    # internal routes
    @app.get("/openapi.json", include_in_schema=False)
    async def openapi() -> JSONResponse:
        return JSONResponse(app_root.openapi())

    # Used for startup
    # Returns 200 only when db is available + migrations are done
    # (Star Dream: and the storage registry has loaded once)
    @app_root.get("/healthzStartup", include_in_schema=False)
    async def healthz_startup():
        if not startup_ready(db_inited, storage_ops):
            raise HTTPException(status_code=503, detail="not_ready_yet")
        return {}

    # Used for readiness + liveness
    # Always returns 200 while running
    @app_root.get("/healthz", include_in_schema=False)
    async def healthz():
        return {}

    app_root.include_router(app, prefix=API_PREFIX)

    # API Configurations -- needed to provide custom favicon
    @app_root.get(API_PREFIX + "/docs", include_in_schema=False)
    def overridden_swagger():
        return get_swagger_ui_html(
            openapi_url=OPENAPI_URL,
            title="Browsertrix API",
            swagger_favicon_url="/favicon.ico",
            swagger_js_url="/docs/api-assets/swagger-ui-bundle.js",
            swagger_css_url="/docs/api-assets/swagger-ui.css",
        )

    @app_root.get(API_PREFIX + "/redoc", include_in_schema=False)
    def overridden_redoc():
        return get_redoc_html(
            openapi_url=OPENAPI_URL,
            title="Browsertrix API",
            redoc_js_url="/docs/api-assets/redoc.standalone.js",
            redoc_favicon_url="/favicon.ico",
        )

    def get_api_schema():
        if not app_root.openapi_schema:
            app_root.openapi_schema = make_schema()

        return app_root.openapi_schema

    app_root.openapi = get_api_schema  # type: ignore


# ============================================================================
@app_root.on_event("startup")
async def startup():
    """init on startup"""
    init_logging()
    register_exit_handler()
    main()
