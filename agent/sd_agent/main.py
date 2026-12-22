"""Star Dream external crawler node agent entry point and orchestrator."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import signal
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import aiohttp
from aiohttp import web

from .config import (
    AgentConfig,
    ConfigError,
    sanitize_task_env,
    validate_and_build_crawler_args,
    validate_crawler_image,
)
from .dedupe_proxy import DedupeProxy
from .docker_ctl import DockerController, DockerError, DockerHttpClient
from .gateway import (
    AiohttpS3Transport,
    GatewayCreds,
    GatewayServer,
    LeaseRevokedError,
    SeqCounter,
)
from .recovery import PersistedTask, StateStore, recover_tasks
from .redis_relay import RedisRelay, redis_url_for_slot

logger = logging.getLogger("sd_agent")

RELAY_INTERVAL_SECONDS = 5.0
REPORT_RETRY_SECONDS = 1.0
REPORT_RETRY_MAX_SECONDS = 10.0
DEDUPE_CONNECT_SECONDS = 90.0


class ControlPlaneError(RuntimeError):
    """Unexpected HTTP error from control plane."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"Control plane error ({status}): {detail}")
        self.status = status
        self.detail = detail


class TokenRevokedError(ControlPlaneError):
    """Control plane rejected the node bearer token (HTTP 401)."""


class ControlPlaneHttpClient:
    """Async aiohttp client for ``/api/agent/*`` endpoints."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._owns_session = session is None
        self._session = session
        self._post_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            timeout = aiohttp.ClientTimeout(total=60)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    async def _post(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        authenticated: bool = True,
    ) -> dict[str, Any]:
        # Progress and upload callbacks share lastSeq. Preserve their send
        # order per lease, while allowing heartbeats and other tasks through.
        if "seq" in payload:
            lease = str(payload["leaseId"])
            lock = self._post_locks.setdefault(lease, asyncio.Lock())
            async with lock:
                return await self._send(path, payload, authenticated=authenticated)
        return await self._send(path, payload, authenticated=authenticated)

    async def _send(
        self, path: str, payload: Mapping[str, Any], *, authenticated: bool
    ) -> dict[str, Any]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if authenticated:
            if not self.token:
                raise TokenRevokedError(401, "missing_node_token")
            headers["Authorization"] = f"Bearer {self.token}"

        url = f"{self.base_url}{path}"
        session = self._get_session()
        async with session.post(url, json=dict(payload), headers=headers) as resp:
            text = await resp.text()
            if resp.status == 401:
                raise TokenRevokedError(401, text)
            if resp.status == 409:
                raise LeaseRevokedError(text or "lease_revoked")
            if resp.status >= 400:
                raise ControlPlaneError(resp.status, text)
            if not text:
                return {}
            data = await resp.json()
            return data if isinstance(data, dict) else {"data": data}

    async def register(self, code: str, agent_info: Mapping[str, Any]) -> dict[str, Any]:
        return await self._post(
            "/api/agent/register",
            {"code": code, "agentInfo": dict(agent_info)},
            authenticated=False,
        )

    async def heartbeat(
        self,
        reported: Mapping[str, Any],
        running_tasks: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return await self._post(
            "/api/agent/heartbeat",
            {"reported": dict(reported), "runningTasks": running_tasks},
        )

    async def ack_task(self, task_id: str, lease_id: str, seq: int) -> dict[str, Any]:
        return await self._post(
            f"/api/agent/tasks/{task_id}/ack",
            {"taskId": task_id, "leaseId": lease_id, "seq": seq},
        )

    async def report_progress(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        body = {"taskId": task_id, "leaseId": lease_id, "seq": seq, **payload}
        return await self._post(f"/api/agent/tasks/{task_id}/progress", body)

    async def request_upload(
        self, task_id: str, lease_id: str, seq: int, key: str, *, multipart: bool
    ) -> dict[str, Any]:
        return await self._post(
            f"/api/agent/tasks/{task_id}/uploads",
            {
                "taskId": task_id,
                "leaseId": lease_id,
                "seq": seq,
                "key": key,
                "multipart": multipart,
            },
        )

    async def request_upload_parts(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        session_id: str,
        part_numbers: list[int],
    ) -> dict[str, Any]:
        return await self._post(
            f"/api/agent/tasks/{task_id}/uploads/{session_id}/parts",
            {
                "taskId": task_id,
                "leaseId": lease_id,
                "seq": seq,
                "partNumbers": part_numbers,
            },
        )

    async def complete_upload(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        session_id: str,
        parts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return await self._post(
            f"/api/agent/tasks/{task_id}/uploads/{session_id}/complete",
            {
                "taskId": task_id,
                "leaseId": lease_id,
                "seq": seq,
                "parts": parts,
            },
        )

    async def report_file(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        body = {"taskId": task_id, "leaseId": lease_id, "seq": seq, **payload}
        return await self._post(f"/api/agent/tasks/{task_id}/files", body)

    async def request_download(
        self, task_id: str, lease_id: str, seq: int, key: str
    ) -> dict[str, Any]:
        return await self._post(
            f"/api/agent/tasks/{task_id}/downloads",
            {"taskId": task_id, "leaseId": lease_id, "seq": seq, "key": key},
        )

    async def dedupe_lookup(self, task_id: str, lease_id: str, hashes: list[str]) -> dict[str, Any]:
        resp = await self._post(
            f"/api/agent/tasks/{task_id}/dedupe", {"leaseId": lease_id, "hashes": hashes}
        )
        return dict(resp.get("found") or {})

    async def report_finished(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        *,
        exit_code: int,
        reason: str,
        final_stats: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._post(
            f"/api/agent/tasks/{task_id}/finished",
            {
                "taskId": task_id,
                "leaseId": lease_id,
                "seq": seq,
                "exitCode": exit_code,
                "reason": reason,
                "finalStats": dict(final_stats or {}),
            },
        )


def _read_proc_meminfo() -> tuple[int, int]:
    """Read (MemTotal, MemAvailable) in bytes from /proc/meminfo on Linux."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return 0, 0
    total_kb = 0
    avail_kb = 0
    for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                total_kb = int(parts[1])
        elif line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                avail_kb = int(parts[1])
    return total_kb * 1024, avail_kb * 1024


async def collect_host_metrics(
    config: AgentConfig,
    slots_used: int,
    docker_ctl: DockerController,
) -> dict[str, Any]:
    """Gather host CPU, memory, disk, slot usage, and cached crawler images."""
    cpu_count = os.cpu_count() or 1
    getloadavg = getattr(os, "getloadavg", None)
    if getloadavg is not None:
        try:
            load1 = float(getloadavg()[0])
        except OSError:
            load1 = 0.0
    else:
        load1 = 0.0

    mem_total, mem_avail = _read_proc_meminfo()
    try:
        usage = shutil.disk_usage(config.data_dir if config.data_dir.exists() else "/")
        disk_total = int(usage.total)
        disk_free = int(usage.free)
    except OSError:
        disk_total = 0
        disk_free = 0

    docker_version: str | None = None
    crawler_images: list[str] = []
    try:
        docker_version = await docker_ctl.get_docker_version()
        all_images = await docker_ctl.list_images()
        for img in all_images:
            try:
                validate_crawler_image(img, config.image_allowlist)
                crawler_images.append(img)
            except ConfigError:
                continue
    except (DockerError, aiohttp.ClientError, OSError):
        pass

    return {
        "cpuCount": cpu_count,
        "load1": load1,
        "memTotal": mem_total,
        "memAvailable": mem_avail,
        "diskTotal": disk_total,
        "diskFree": disk_free,
        "slotsUsed": slots_used,
        "agentVersion": config.agent_version,
        "dockerVersion": docker_version,
        "crawlerImages": crawler_images,
        "region": config.region,
    }


class AgentRuntime:
    """Main agent orchestrator tying control plane, gateway, Docker, and Redis."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        store: StateStore | None = None,
        docker_ctl: DockerController | None = None,
        redis_relay: RedisRelay | None = None,
        control_plane: ControlPlaneHttpClient | None = None,
        s3_session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.config = config
        self.store = store or StateStore(config.data_dir)
        self.docker_ctl: DockerController = docker_ctl or DockerHttpClient(config.socket_proxy_url)
        self.redis_relay = redis_relay or RedisRelay(config.redis_url)
        self.control_plane = control_plane or ControlPlaneHttpClient(config.main_url)
        self._s3_session = s3_session
        self._owns_s3_session = s3_session is None
        self.seq_counter = SeqCounter(on_next=self._save_sequence)

        if self._s3_session is None:
            self._s3_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3600))
        self.gateway = GatewayServer(
            self.control_plane,
            AiohttpS3Transport(self._s3_session),
            seq_counter=self.seq_counter,
            on_lease_revoked=self._on_lease_revoked,
        )

        self.dedupe = DedupeProxy(
            config.redis_url,
            redis_client=self.redis_relay.client,
            lookup=self.control_plane.dedupe_lookup,
            host=urlsplit(config.gateway_host).hostname or "agent",
            port=config.dedupe_port,
        )

        self._runner: web.AppRunner | None = None
        self._tasks: dict[str, PersistedTask] = {}
        self._monitors: dict[str, asyncio.Task[None]] = {}
        self._used_slots: dict[int, str] = {}
        self._command_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._heartbeat_seconds: float = 15.0
        self._lease_seconds: float = 60.0
        self._deadlines: dict[str, float] = {}
        self._pending_cleanup: dict[str, PersistedTask] = {}
        self._cleaning: set[str] = set()
        self._launching: set[str] = set()
        self._watchdog: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def _save_sequence(self, task_id: str, seq: int) -> None:
        """Persist before sending, including gateway requests between progress ticks."""
        if task := self._tasks.get(task_id):
            task.seq = seq
            self.store.save_task(task)

    async def close(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            await asyncio.gather(self._watchdog, return_exceptions=True)
        for mon in list(self._monitors.values()):
            mon.cancel()
        if self._monitors:
            await asyncio.gather(*self._monitors.values(), return_exceptions=True)
        self._monitors.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        await self.dedupe.close()
        await self.redis_relay.close()
        await self.control_plane.close()
        close_docker = getattr(self.docker_ctl, "close", None)
        if close_docker is not None:
            await close_docker()
        if self._owns_s3_session and self._s3_session is not None:
            await self._s3_session.close()
            self._s3_session = None

    async def start_gateway(self) -> None:
        app = self.gateway.build_app()
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self.config.gateway_port)
        await site.start()
        logger.info("Gateway listening on 0.0.0.0:%d", self.config.gateway_port)

    async def ensure_registered(self) -> str:
        """Load existing /data/node-token or register once with SD_REGISTRATION_CODE."""
        token = self.store.load_node_token()
        if token:
            self.control_plane.token = token
            return token

        if not self.config.registration_code:
            raise ConfigError("No /data/node-token found and SD_REGISTRATION_CODE is not set")
        metrics = await collect_host_metrics(self.config, 0, self.docker_ctl)
        resp = await self.control_plane.register(self.config.registration_code, metrics)
        token = str(resp["token"])
        node_id = str(resp.get("nodeId") or "") or None
        self.store.save_node_token(token, node_id=node_id)
        self.control_plane.token = token
        logger.info("Registered agent node_id=%s", node_id)
        return token

    async def run_recovery(self) -> None:
        """Recover persisted tasks on startup."""
        outcome = await recover_tasks(
            self.store,
            self.docker_ctl,
            self.control_plane,
            gateway=self.gateway,
            seq_counter=self.seq_counter,
            redis_relay=self.redis_relay,
        )
        active = [*outcome.resumed, *outcome.paused]
        await self.dedupe.keep_only({task.taskId for task in active})
        for task in outcome.resumed:
            self._tasks[task.taskId] = task
            self._used_slots[task.slot] = task.taskId
            self._start_monitor(task)
            logger.info("Resumed recovered task %s (slot %d)", task.taskId, task.slot)
        for task in outcome.paused:
            self._tasks[task.taskId] = task
            self._used_slots[task.slot] = task.taskId
            logger.info("Loaded paused task %s (slot %d)", task.taskId, task.slot)

    def _register_dedupe(self, task: PersistedTask) -> None:
        if token := task.gatewayCreds.get("dedupeToken"):
            self.dedupe.register(
                task_id=task.taskId,
                lease_id=task.leaseId,
                crawl_id=task.crawlId,
                slot=task.slot,
                token=token,
            )

    def _allocate_slot(self, task_id: str) -> int | None:
        for slot in range(self.config.slots):
            if slot not in self._used_slots:
                self._used_slots[slot] = task_id
                return slot
        return None

    def _free_slot(self, slot: int, task_id: str) -> None:
        if self._used_slots.get(slot) == task_id:
            self._used_slots.pop(slot, None)

    async def _on_lease_revoked(self, task_id: str) -> None:
        logger.warning("Lease revoked for task %s; aborting container", task_id)
        await self._abort_task(task_id)

    async def _abort_task(self, task_id: str) -> None:
        self._deadlines.pop(task_id, None)
        mon = self._monitors.pop(task_id, None)
        if mon is not None and mon is not asyncio.current_task() and not mon.done():
            mon.cancel()
        task = self._tasks.pop(task_id, None)
        self.gateway.unregister_task(task_id)
        self.seq_counter.clear(task_id)
        if task is None:
            task = self._pending_cleanup.get(task_id)
        if task is None or task_id in self._cleaning:
            return
        self._pending_cleanup[task_id] = task
        if task_id in self._launching:
            # Keep the slot until the in-flight Docker call returns an ID.
            return
        self._cleaning.add(task_id)
        try:
            await self.dedupe.unregister(task_id)
            if task.containerId:
                try:
                    await self.docker_ctl.remove_container(task.containerId, force=True)
                except Exception:
                    # The old container could still be writing to this Redis DB.
                    logger.exception("Retaining slot until container removal for %s", task_id)
                    return
            if task.volumeName:
                try:
                    await self.docker_ctl.remove_volume(task.volumeName, force=True)
                except Exception:
                    logger.exception("Failed to remove task volume for %s", task_id)
            try:
                await self.redis_relay.clear_db(task.slot)
            except Exception:
                logger.exception("Retaining slot until Redis cleanup for %s", task_id)
                return
            self.store.delete_task(task_id)
            self._free_slot(task.slot, task.taskId)
            self._pending_cleanup.pop(task_id, None)
        finally:
            self._cleaning.discard(task_id)

    async def assign_task(self, spec: Mapping[str, Any]) -> None:
        """Validate, ack, and launch one newly assigned task."""
        task_id = str(spec["taskId"])
        lease_id = str(spec["leaseId"])
        crawl_id = str(spec["crawlId"])

        if task_id in self._tasks or task_id in self._pending_cleanup:
            return

        crawler_image = str(spec.get("crawlerImage") or "")
        args = spec.get("args") or {}
        raw_env = dict(spec.get("env") or {})
        profile_key = spec.get("profileKey")
        crawl_config = dict(spec.get("crawlConfig") or {})
        limits = dict(spec.get("limits") or {})

        # Validate image & structured args before starting any container
        try:
            validate_crawler_image(crawler_image, self.config.image_allowlist)
            safe_env = sanitize_task_env(raw_env)
            validate_and_build_crawler_args(
                args,
                config_path="/crawls/crawl-config.json",
                redis_store_url=redis_url_for_slot(self.config.redis_url, 0),
                profile_key=profile_key,
                store_path=safe_env.get("STORE_PATH"),
            )
        except ConfigError as exc:
            logger.error("Rejected task %s allowlist check: %s", task_id, exc)
            try:
                seq = self.seq_counter.next_seq(task_id)
                await self.control_plane.ack_task(task_id, lease_id, seq)
                seq = self.seq_counter.next_seq(task_id)
                await self.control_plane.report_finished(
                    task_id,
                    lease_id,
                    seq,
                    exit_code=4,
                    reason=f"rejected:{exc}",
                    final_stats={},
                )
            except (ControlPlaneError, LeaseRevokedError):
                pass
            self.seq_counter.clear(task_id)
            return

        slot = self._allocate_slot(task_id)
        if slot is None:
            logger.warning("No free slot for assigned task %s", task_id)
            return

        access_key = secrets.token_hex(16)
        secret_key = secrets.token_hex(24)
        webhook_token = secrets.token_urlsafe(24)
        volume_name = f"sd-task-{task_id}-{lease_id}"
        store_path = safe_env.get("STORE_PATH", "")

        task = PersistedTask(
            taskId=task_id,
            crawlId=crawl_id,
            leaseId=lease_id,
            slot=slot,
            seq=0,
            volumeName=volume_name,
            gatewayCreds={
                "accessKey": access_key,
                "secretKey": secret_key,
                "webhookToken": webhook_token,
            },
            profileKey=profile_key,
            storePath=store_path,
            crawlerImage=crawler_image,
            crawlConfig=crawl_config,
            args=dict(args),
            env=safe_env,
            limits=limits,
            startedAt=datetime.now(UTC).isoformat(),
        )
        if spec.get("dedupe") is True:
            task.gatewayCreds["dedupeToken"] = secrets.token_urlsafe(24)
        self._tasks[task_id] = task
        self.store.save_task(task)

        try:
            ack_seq = self.seq_counter.next_seq(task_id)
            requested_at = time.monotonic()
            ack = await self.control_plane.ack_task(task_id, lease_id, ack_seq)
            deadline = requested_at + min(
                self._lease_seconds, float(ack.get("leaseSeconds", self._lease_seconds))
            )
            if ack.get("duplicate") or time.monotonic() >= deadline:
                raise LeaseRevokedError("uncertain or late assignment acknowledgement")

            creds = GatewayCreds(
                task_id=task_id,
                lease_id=lease_id,
                access_key=access_key,
                secret_key=secret_key,
                webhook_token=webhook_token,
                allowed_profile_key=profile_key,
                store_path=store_path,
            )
            self.gateway.register_task(creds)
            self._register_dedupe(task)

            await self.redis_relay.clear_db(slot)
            await self.docker_ctl.create_volume(
                volume_name,
                labels={"sd.managed": "1", "sd.task_id": task_id, "sd.lease_id": lease_id},
            )
            self._deadlines[task_id] = deadline
            await self._launch(task)
        except LeaseRevokedError:
            await self._abort_task(task_id)
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Failed to start task %s: %s", task_id, exc)
            try:
                fseq = self.seq_counter.next_seq(task_id)
                await self.control_plane.report_finished(
                    task_id,
                    lease_id,
                    fseq,
                    exit_code=1,
                    reason=f"start_failed:{type(exc).__name__}",
                    final_stats={},
                )
            except (ControlPlaneError, LeaseRevokedError):
                pass
            finally:
                await self._abort_task(task_id)

    async def _launch(self, task: PersistedTask) -> None:
        """Start or resume only within the current local lease budget."""
        tid = task.taskId
        deadline = self._deadlines.get(tid, 0)
        if self._tasks.get(tid) is not task or time.monotonic() >= deadline:
            raise LeaseRevokedError("lease expired during preparation")
        self._launching.add(tid)
        try:
            task.containerId = await self.docker_ctl.create_and_start_crawler(
                task_id=tid,
                lease_id=task.leaseId,
                crawl_id=task.crawlId,
                crawler_image=task.crawlerImage,
                image_allowlist=self.config.image_allowlist,
                crawl_config=task.crawlConfig,
                args=task.args,
                task_env=task.env,
                volume_name=task.volumeName,
                redis_store_url=redis_url_for_slot(self.config.redis_url, task.slot),
                gateway_host=self.config.gateway_host,
                access_key=task.gatewayCreds["accessKey"],
                secret_key=task.gatewayCreds["secretKey"],
                webhook_token=task.gatewayCreds["webhookToken"],
                crawl_network=self.config.crawl_network,
                redis_dedupe_url=self.dedupe.url(tid),
                profile_key=task.profileKey,
                cpu_limit=task.limits.get("cpu"),
                memory_limit=task.limits.get("memory"),
            )
        finally:
            self._launching.discard(tid)
        self.store.save_task(task)
        if self._tasks.get(tid) is not task or time.monotonic() >= deadline:
            raise LeaseRevokedError("lease expired during launch")
        self._start_monitor(task)

    def _start_monitor(self, task: PersistedTask) -> None:
        old = self._monitors.get(task.taskId)
        if old is not None and not old.done():
            return
        self._monitors[task.taskId] = asyncio.create_task(
            self._monitor_task(task.taskId), name=f"monitor-{task.taskId}"
        )

    async def _send_progress(
        self, task: PersistedTask, payload: Mapping[str, Any], seq: int
    ) -> dict[str, Any]:
        return await self.control_plane.report_progress(task.taskId, task.leaseId, seq, payload)

    async def _report_with_retry(
        self, task: PersistedTask, send: Callable[[int], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        """Ride out control-plane outages for as long as the lease is valid.

        The drained pages exist only in this call, so giving up loses them. Every
        attempt takes a new sequence: an upload callback may have advanced it,
        and the control plane would drop a reused number as a duplicate.
        """
        delay = REPORT_RETRY_SECONDS
        while True:
            try:
                return await send(self.seq_counter.next_seq(task.taskId))
            except (ControlPlaneError, aiohttp.ClientError, TimeoutError, OSError) as exc:
                if isinstance(exc, ControlPlaneError) and exc.status < 500 and exc.status != 429:
                    raise
                deadline = self._deadlines.get(task.taskId, 0)
                if self._tasks.get(task.taskId) is not task or time.monotonic() + delay >= deadline:
                    raise
                logger.warning(
                    "Report for task %s failed, retrying in %.0fs: %s", task.taskId, delay, exc
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, REPORT_RETRY_MAX_SECONDS)

    async def _monitor_task(self, task_id: str) -> None:
        last_tick = time.monotonic()
        running_since: float | None = None
        try:
            while not self._stop_event.is_set():
                await asyncio.sleep(RELAY_INTERVAL_SECONDS)
                task = self._tasks.get(task_id)
                if task is None:
                    return

                now_mono = time.monotonic()
                exec_delta = max(0, int(round(now_mono - last_tick)))
                last_tick = now_mono

                snap = await self.redis_relay.drain_progress(task.slot, task.crawlId)
                progress = {
                    "state": "paused" if task.paused else snap.state,
                    "stats": snap.stats,
                    "execSeconds": exec_delta,
                    "pages": snap.pages,
                    "logs": snap.logs,
                }
                try:
                    await self._report_with_retry(
                        task,
                        partial(self._send_progress, task, progress),
                    )
                except LeaseRevokedError:
                    await self._abort_task(task_id)
                    return

                if not task.containerId:
                    if task.paused:
                        return
                    continue

                inspected_id = task.containerId
                info = await self.docker_ctl.inspect_container(inspected_id)
                if info is not None and info.running:
                    running_since = running_since or now_mono
                    if (
                        now_mono - running_since >= DEDUPE_CONNECT_SECONDS
                        and not snap.stats.get("found")
                        and self.dedupe.never_reached(task_id)
                    ):
                        await self._restart_without_dedupe(task, inspected_id)
                    continue

                # Container exited
                # Serialize detaching the paused volume with stop / resume.
                relaunching = False
                async with self._command_locks[task.slot]:
                    if self._tasks.get(task_id) is not task:
                        return
                    if task.containerId != inspected_id:
                        # Resume already replaced the exited container.
                        continue
                    if task.paused:
                        await self.docker_ctl.remove_container(inspected_id, force=True)
                        if self._tasks.get(task_id) is not task:
                            return
                        task.containerId = None
                        if task.resumeRequested:
                            task.resumeRequested = False
                            task.paused = False
                            self.store.save_task(task)
                            await self.redis_relay.set_paused(task.slot, task.crawlId, paused=False)
                            try:
                                await self._launch(task)
                            except Exception:
                                await self._abort_task(task_id)
                                return
                            relaunching = True
                        else:
                            self.store.save_task(task)
                            return
                if relaunching:
                    continue

                # Final relay before reporting finished
                final_snap = await self.redis_relay.drain_progress(task.slot, task.crawlId)
                if final_snap.pages or final_snap.logs:
                    final_progress = {
                        "state": final_snap.state,
                        "stats": final_snap.stats,
                        "execSeconds": 0,
                        "pages": final_snap.pages,
                        "logs": final_snap.logs,
                    }
                    await self._report_with_retry(
                        task, partial(self._send_progress, task, final_progress)
                    )

                exit_code = info.exit_code if info is not None and info.exit_code is not None else 1
                if final_snap.fail_reason:
                    reason = final_snap.fail_reason
                elif exit_code == 0:
                    reason = "completed"
                elif exit_code == 14:
                    reason = "size-limit"
                elif exit_code == 15:
                    reason = "time-limit"
                else:
                    reason = f"exit_{exit_code}"
                try:
                    await self._report_with_retry(
                        task,
                        partial(
                            self.control_plane.report_finished,
                            task.taskId,
                            task.leaseId,
                            exit_code=exit_code,
                            reason=reason,
                            final_stats=final_snap.stats,
                        ),
                    )
                except LeaseRevokedError:
                    pass
                await self._abort_task(task_id)
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Monitor loop failed for task %s: %s", task_id, exc)
            # Do not keep renewing a crawl with no functioning progress monitor.
            await self._abort_task(task_id)

    async def _restart_without_dedupe(self, task: PersistedTask, container_id: str) -> None:
        """The crawler waits for the proxy forever before it loads any page."""
        async with self._command_locks[task.slot]:
            if self._tasks.get(task.taskId) is not task or task.containerId != container_id:
                return
            logger.error(
                "The crawler of task %s cannot reach %s:%d, crawling without deduplication. "
                "If this node uses scripts/firewall.sh, run it again with --install.",
                task.taskId,
                self.dedupe.host,
                self.dedupe.port,
            )
            await self.dedupe.unregister(task.taskId)
            task.gatewayCreds.pop("dedupeToken", None)
            await self.docker_ctl.remove_container(container_id, force=True)
            task.containerId = None
            self.store.save_task(task)
            await self._launch(task)

    async def handle_command(self, task_id: str, cmd: str) -> None:
        """Apply control-plane command (pause|resume|stop|cancel) to a task."""
        task = self._tasks.get(task_id)
        if task is None:
            return
        async with self._command_locks[task.slot]:
            if self._tasks.get(task_id) is task:
                await self._apply_command(task, cmd)

    async def _apply_command(self, task: PersistedTask, cmd: str) -> None:
        task_id = task.taskId
        if cmd == "pause":
            task.paused = True
            task.resumeRequested = False
            self.store.save_task(task)
            await self.redis_relay.set_paused(task.slot, task.crawlId, paused=True)
        elif cmd == "resume":
            if task.paused and task.containerId:
                # Docker can exit between the pause request and the next monitor tick.
                info = await self.docker_ctl.inspect_container(task.containerId)
                if self._tasks.get(task_id) is not task:
                    return
                if info is not None and info.running:
                    task.resumeRequested = True
                    self.store.save_task(task)
                    return
                if info is not None:
                    await self.docker_ctl.remove_container(task.containerId, force=True)
                if self._tasks.get(task_id) is not task:
                    return
                task.containerId = None
                self.store.save_task(task)
            await self.redis_relay.set_paused(task.slot, task.crawlId, paused=False)
            if self._tasks.get(task_id) is not task:
                return
            task.paused = False
            task.resumeRequested = False
            if not task.containerId:
                try:
                    await self._launch(task)
                except Exception:
                    await self._abort_task(task_id)
                    raise
            else:
                self.store.save_task(task)
        elif cmd == "stop":
            task.resumeRequested = False
            if task.paused and not task.containerId:
                # No crawler remains to read Redis. Preserve the last reported stats.
                try:
                    await self.control_plane.report_finished(
                        task_id,
                        task.leaseId,
                        self.seq_counter.next_seq(task_id),
                        exit_code=0,
                        reason="stopped_by_user",
                    )
                except LeaseRevokedError:
                    pass
                await self._abort_task(task_id)
                return
            await self.redis_relay.set_stopping(task.slot, task.crawlId)
            if task.paused and self._tasks.get(task_id) is task:
                task.paused = False
                self.store.save_task(task)
                await self.redis_relay.set_paused(task.slot, task.crawlId, paused=False)
        elif cmd == "cancel":
            task.resumeRequested = False
            try:
                try:
                    await self.redis_relay.set_canceled(task.slot, task.crawlId)
                except Exception:
                    pass
                try:
                    await self.control_plane.report_finished(
                        task_id,
                        task.leaseId,
                        self.seq_counter.next_seq(task_id),
                        exit_code=0,
                        reason="canceled",
                    )
                except Exception:
                    pass
            finally:
                await self._abort_task(task_id)

    async def _expire_tasks(self) -> None:
        """Local deadline only. A suspended process cannot enforce a hard fence."""
        for task_id in list(self._deadlines):
            if time.monotonic() >= self._deadlines.get(task_id, float("inf")):
                await self._abort_task(task_id)

    async def _watch_leases(self) -> None:
        while not self._stop_event.is_set():
            await self._expire_tasks()
            await asyncio.sleep(0.5)

    async def heartbeat_once(self) -> None:
        """Send one heartbeat and process assigned tasks, commands, and revokes."""
        for task_id in list(self._pending_cleanup):
            await self._abort_task(task_id)
        metrics = await collect_host_metrics(self.config, len(self._used_slots), self.docker_ctl)
        await self._expire_tasks()
        reported = dict(self._tasks)
        running_tasks = [
            {
                "taskId": t.taskId,
                "leaseId": t.leaseId,
                "crawlId": t.crawlId,
                "paused": t.paused,
            }
            for t in reported.values()
        ]
        sent = time.monotonic()
        resp = await self.control_plane.heartbeat(metrics, running_tasks)

        settings = resp.get("settings") or {}
        if isinstance(settings, Mapping) and settings.get("heartbeatSeconds"):
            self._heartbeat_seconds = max(1.0, float(settings["heartbeatSeconds"]))
        if isinstance(settings, Mapping) and settings.get("leaseSeconds"):
            self._lease_seconds = max(1.0, float(settings["leaseSeconds"]))
            self._heartbeat_seconds = min(self._heartbeat_seconds, self._lease_seconds / 3)

        deadline = sent + self._lease_seconds
        revoked = set(resp.get("revoke") or [])
        await self._expire_tasks()
        for task_id, task in reported.items():
            if self._tasks.get(task_id) is not task:
                continue
            if task_id in revoked or time.monotonic() >= deadline:
                await self._abort_task(task_id)
            else:
                self._deadlines[task_id] = deadline
        if time.monotonic() >= deadline:
            return

        commands = resp.get("commands") or {}
        if isinstance(commands, Mapping):
            for task_id, cmd in commands.items():
                await self.handle_command(str(task_id), str(cmd))

        for spec in resp.get("assign") or []:
            if isinstance(spec, Mapping):
                await self.assign_task(spec)

    async def run_forever(self) -> None:
        """Start gateway, register if needed, recover tasks, and loop heartbeats."""
        await self.start_gateway()
        # Running crawlers wait for the proxy, so it must not depend on whether
        # the control plane answers during recovery.
        for task in self.store.load_all_tasks():
            self._register_dedupe(task)
        await self.dedupe.start()
        await self.ensure_registered()
        await self.run_recovery()
        for task_id in self._tasks:
            self._deadlines[task_id] = time.monotonic() + self._lease_seconds
        self._watchdog = asyncio.create_task(self._watch_leases())
        while not self._stop_event.is_set():
            try:
                await self.heartbeat_once()
            except TokenRevokedError:
                logger.error("Node token revoked by control plane; stopping agent")
                for task_id in list(self._tasks):
                    await self._abort_task(task_id)
                self._stop_event.set()
                break
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("Heartbeat failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._heartbeat_seconds)
            except TimeoutError:
                pass


async def _run_main() -> None:
    logging.basicConfig(
        level=os.environ.get("SD_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = AgentConfig.from_env()
    runtime = AgentRuntime(config)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, runtime._stop_event.set)
        except NotImplementedError:
            pass

    try:
        await runtime.run_forever()
    finally:
        await runtime.close()


def cli() -> None:
    """Console script entry point."""
    asyncio.run(_run_main())


if __name__ == "__main__":
    cli()
