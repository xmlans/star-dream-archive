"""Crawler-namespace Secrets ``storage-<id>`` kept in step with the registry
(design 2.11). Same keys as upstream ``chart/templates/secrets.yaml``."""

import hashlib
import json
import time
from collections.abc import Callable
from typing import Any

import structlog
from kubernetes_asyncio.client.exceptions import ApiException

from ..models import S3Storage, StorageRef
from .storage_models import RCLONE_PROVIDERS, StorageBackend

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

RESYNC_SECONDS = 60


class StorageSecretSync:
    """Writes storage Secrets through CrawlManager (k8s mode only)."""

    def __init__(self, crawl_manager: Any, clock: Callable[[], float] = time.monotonic):
        self.crawl_manager = crawl_manager
        self.clock = clock
        self._synced: dict[str, tuple[str, float]] = {}

    @staticmethod
    def secret_name(storage_id: str) -> str:
        """k8s Secret name for a bucket."""
        return f"storage-{storage_id}"

    @staticmethod
    def secret_data(backend: StorageBackend, s3: S3Storage) -> dict[str, str]:
        """Secret contents (plain text; k8s stores them base64)."""
        return {
            "TYPE": "s3",
            "STORE_ACCESS_KEY": s3.access_key,
            "STORE_SECRET_KEY": s3.secret_key,
            "STORE_ENDPOINT_URL": s3.endpoint_url,
            "STORE_ENDPOINT_NO_BUCKET_URL": s3.endpoint_no_bucket_url,
            "STORE_REGION": s3.region,
            "STORE_S3_PROVIDER": RCLONE_PROVIDERS[backend.provider],
        }

    async def ensure(
        self, backend: StorageBackend, s3: S3Storage, force: bool = False
    ) -> bool:
        """Create or patch the Secret; returns True if it was written."""
        data = self.secret_data(backend, s3)
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        last = self._synced.get(backend.id)
        if (
            not force
            and last
            and last[0] == digest
            and self.clock() - last[1] < RESYNC_SECONDS
        ):
            return False
        await self.crawl_manager.add_org_storage(StorageRef(name=backend.id), data, "")
        self._synced[backend.id] = (digest, self.clock())
        return True

    async def ensure_all(self, registry: Any) -> int:
        """Sync every cached bucket; returns how many were written."""
        written = 0
        for backend in registry.cached_backends():
            s3 = registry.get_s3_storage(backend.id)
            if not s3:
                continue
            try:
                if await self.ensure(backend, s3):
                    written += 1
            # one bad bucket must not stop the others; retried next cycle
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "sd_storage_secret_sync_failed",
                    storage_id=backend.id,
                    error=type(exc).__name__,
                )
        return written

    async def jobs_using(self, storage_id: str) -> bool:
        """Any CrawlJob or ProfileJob labelled with this storage?"""
        for plural in ("crawljobs", "profilejobs"):
            res = await self.crawl_manager.custom_api.list_namespaced_custom_object(
                group="btrix.cloud",
                version="v1",
                namespace=self.crawl_manager.namespace,
                plural=plural,
                label_selector=f"btrix.storage={storage_id}",
                limit=1,
            )
            if res.get("items"):
                return True
        return False

    async def remove(self, storage_id: str) -> None:
        """Delete the Secret (missing is fine)."""
        try:
            await self.crawl_manager.core_api.delete_namespaced_secret(
                self.secret_name(storage_id), namespace=self.crawl_manager.namespace
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
        self._synced.pop(storage_id, None)
