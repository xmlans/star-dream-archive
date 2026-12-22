"""Crawler Redis DB relay for progress, logs, pause/stop flags, and cleanup."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import redis.asyncio as aioredis


def redis_url_for_slot(base_redis_url: str, slot: int) -> str:
    """Build a Redis URL targeting DB ``slot`` (0..15)."""
    if slot < 0 or slot > 15:
        raise ValueError(f"Redis DB slot must be in 0..15, got {slot}")
    base = base_redis_url.rstrip("/")
    # Strip trailing /<db> if already present
    parts = base.rsplit("/", 1)
    if len(parts) == 2 and parts[1].isdigit() and "://" in parts[0]:
        base = parts[0]
    return f"{base}/{slot}"


@dataclass
class ProgressSnapshot:
    """One relay snapshot drained from a crawler's Redis DB."""

    state: str
    stats: dict[str, int]
    pages: list[dict[str, Any]] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    fail_reason: str | None = None
    profile_uploaded: str | None = None


def derive_crawl_state(status_map: dict[str, str], *, rate_limited: bool = False) -> str:
    """Compute CrawlState string from Redis ``{crawl_id}:status`` hash."""
    if rate_limited:
        return "rate-limited"
    values = set(status_map.values())
    if "generate-wacz" in values:
        return "generate-wacz"
    if "uploading-wacz" in values:
        return "uploading-wacz"
    if "pending-wait" in values:
        return "pending-wait"
    return "running"


class RedisRelay:
    """Reads crawler progress/logs and writes pause/stop/cancel flags per slot."""

    def __init__(
        self,
        base_redis_url: str,
        *,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.base_redis_url = base_redis_url
        self._client_factory = client_factory or (
            lambda url: aioredis.from_url(url, decode_responses=True)
        )
        self._clients: dict[int, Any] = {}

    def _get_client(self, slot: int) -> Any:
        client = self._clients.get(slot)
        if client is None:
            url = redis_url_for_slot(self.base_redis_url, slot)
            client = self._client_factory(url)
            self._clients[slot] = client
        return client

    def client(self, slot: int) -> Any:
        """The shared client of one slot."""
        return self._get_client(slot)

    async def close(self) -> None:
        for client in self._clients.values():
            close_fn = getattr(client, "aclose", None) or getattr(client, "close", None)
            if close_fn is not None:
                res = close_fn()
                if hasattr(res, "__await__"):
                    await res
        self._clients.clear()

    async def drain_progress(
        self, slot: int, crawl_id: str, *, max_items_per_list: int = 1000
    ) -> ProgressSnapshot:
        """Pop newly crawled pages and logs and read current stats from Redis."""
        client = self._get_client(slot)

        pages: list[dict[str, Any]] = []
        for _ in range(max_items_per_list):
            raw_page = await client.rpop(f"{crawl_id}:pages")
            if raw_page is None:
                break
            if isinstance(raw_page, bytes):
                raw_page = raw_page.decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_page)
                if isinstance(parsed, dict):
                    pages.append(parsed)
            except json.JSONDecodeError:
                continue

        logs: list[str] = []
        for key in (f"{crawl_id}:e", f"{crawl_id}:b"):
            for _ in range(max_items_per_list):
                raw_log = await client.rpop(key)
                if raw_log is None:
                    break
                if isinstance(raw_log, bytes):
                    raw_log = raw_log.decode("utf-8", errors="replace")
                logs.append(str(raw_log))

        pipe = client.pipeline(transaction=False)
        pipe.get(f"{crawl_id}:d")
        pipe.scard(f"{crawl_id}:s")
        pipe.llen(f"{crawl_id}:extraSeeds")
        pipe.scard(f"{crawl_id}:excluded")
        pipe.hgetall(f"{crawl_id}:size")
        pipe.hgetall(f"{crawl_id}:status")
        pipe.get(f"{crawl_id}:rateLimited")
        pipe.get(f"{crawl_id}:failReason")
        pipe.get(f"{crawl_id}:profileUploaded")
        res = await pipe.execute()

        done = int(res[0] or 0)
        found = max(0, int(res[1] or 0) - int(res[2] or 0) - int(res[3] or 0))
        sizes = res[4] or {}
        pending_size = sum(int(v) for v in sizes.values())
        status_map = {str(k): str(v) for k, v in (res[5] or {}).items()}
        rate_limited = str(res[6] or "") == "1"
        fail_reason = str(res[7]) if res[7] else None
        profile_uploaded = str(res[8]) if res[8] else None

        state = derive_crawl_state(status_map, rate_limited=rate_limited)
        return ProgressSnapshot(
            state=state,
            stats={
                "found": found,
                "done": done,
                "failed": 0,
                "size": pending_size,
            },
            pages=pages,
            logs=logs,
            fail_reason=fail_reason,
            profile_uploaded=profile_uploaded,
        )

    async def set_paused(self, slot: int, crawl_id: str, *, paused: bool = True) -> None:
        """Write or clear ``{crawl_id}:paused`` matching CrawlOperator."""
        client = self._get_client(slot)
        key = f"{crawl_id}:paused"
        if paused:
            await client.set(key, "1", nx=True)
        else:
            await client.delete(key)

    async def set_stopping(self, slot: int, crawl_id: str) -> None:
        """Write ``{crawl_id}:stopping`` matching CrawlOperator."""
        client = self._get_client(slot)
        await client.set(f"{crawl_id}:stopping", "1", nx=True)

    async def set_canceled(self, slot: int, crawl_id: str) -> None:
        """Write ``{crawl_id}:canceled`` matching CrawlOperator."""
        client = self._get_client(slot)
        await client.set(f"{crawl_id}:canceled", "1")

    async def clear_db(self, slot: int) -> None:
        """Flush the slot's Redis DB on task cleanup."""
        client = self._get_client(slot)
        await client.flushdb()
