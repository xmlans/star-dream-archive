"""Crash recovery and persistent state storage under /data."""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .docker_ctl import DockerController
from .gateway import GatewayCreds, GatewayServer, LeaseRevokedError, SeqCounter
from .redis_relay import RedisRelay


class RecoveryControlPlane(Protocol):
    """Subset of control-plane calls used during startup recovery."""

    async def report_progress(
        self, task_id: str, lease_id: str, seq: int, payload: Mapping[str, Any]
    ) -> dict[str, Any]: ...

    async def report_finished(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        *,
        exit_code: int,
        reason: str,
        final_stats: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...


@dataclass
class PersistedTask:
    """Task metadata persisted to ``/data/tasks/{task_id}.json``."""

    taskId: str
    crawlId: str
    leaseId: str
    slot: int
    seq: int = 0
    containerId: str | None = None
    volumeName: str = ""
    gatewayCreds: dict[str, str] = field(default_factory=dict)
    profileKey: str | None = None
    storePath: str = ""
    crawlerImage: str = ""
    crawlConfig: dict[str, Any] = field(default_factory=dict)
    args: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    limits: dict[str, Any] = field(default_factory=dict)
    paused: bool = False
    resumeRequested: bool = False
    startedAt: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PersistedTask:
        return cls(
            taskId=str(data["taskId"]),
            crawlId=str(data["crawlId"]),
            leaseId=str(data["leaseId"]),
            slot=int(data["slot"]),
            seq=int(data.get("seq", 0)),
            containerId=data.get("containerId"),
            volumeName=str(data.get("volumeName", "")),
            gatewayCreds=dict(data.get("gatewayCreds") or {}),
            profileKey=data.get("profileKey"),
            storePath=str(data.get("storePath", "")),
            crawlerImage=str(data.get("crawlerImage", "")),
            crawlConfig=dict(data.get("crawlConfig") or {}),
            args=dict(data.get("args") or {}),
            env=dict(data.get("env") or {}),
            limits=dict(data.get("limits") or {}),
            paused=bool(data.get("paused", False)),
            resumeRequested=bool(data.get("resumeRequested", False)),
            startedAt=data.get("startedAt"),
        )

    def to_gateway_creds(self) -> GatewayCreds | None:
        ak = self.gatewayCreds.get("accessKey")
        sk = self.gatewayCreds.get("secretKey")
        wt = self.gatewayCreds.get("webhookToken")
        if not (ak and sk and wt):
            return None
        return GatewayCreds(
            task_id=self.taskId,
            lease_id=self.leaseId,
            access_key=ak,
            secret_key=sk,
            webhook_token=wt,
            allowed_profile_key=self.profileKey,
            store_path=self.storePath,
        )


def _write_atomic(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            mode,
        )
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class StateStore:
    """Manages ``/data/node-token`` and ``/data/tasks/*.json``."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.tasks_dir = self.data_dir / "tasks"
        self.token_path = self.data_dir / "node-token"
        self.node_id_path = self.data_dir / "node-id"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_dir.mkdir(parents=True, exist_ok=True)

    def save_node_token(self, token: str, node_id: str | None = None) -> None:
        self.ensure_dirs()
        _write_atomic(self.token_path, token.strip() + "\n", mode=0o600)
        if node_id is not None:
            _write_atomic(self.node_id_path, str(node_id).strip() + "\n", mode=0o600)

    def load_node_token(self) -> str | None:
        if not self.token_path.exists():
            return None
        raw = self.token_path.read_text(encoding="utf-8").strip()
        if not raw:
            return None
        if raw.startswith("{"):
            try:
                data = json.loads(raw)
                return str(data.get("token") or "") or None
            except json.JSONDecodeError:
                return None
        return raw

    def load_node_id(self) -> str | None:
        if self.node_id_path.exists():
            raw = self.node_id_path.read_text(encoding="utf-8").strip()
            if raw:
                return raw
        if self.token_path.exists():
            raw = self.token_path.read_text(encoding="utf-8").strip()
            if raw.startswith("{"):
                try:
                    data = json.loads(raw)
                    return str(data.get("nodeId") or "") or None
                except json.JSONDecodeError:
                    return None
        return None

    def task_path(self, task_id: str) -> Path:
        safe = "".join(c for c in task_id if c.isalnum() or c in "-_")
        if not safe:
            raise ValueError(f"Invalid task_id: {task_id!r}")
        return self.tasks_dir / f"{safe}.json"

    def save_task(self, task: PersistedTask) -> Path:
        self.ensure_dirs()
        path = self.task_path(task.taskId)
        _write_atomic(path, json.dumps(task.to_dict(), indent=2) + "\n", mode=0o600)
        return path

    def load_task(self, task_id: str) -> PersistedTask | None:
        path = self.task_path(task_id)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return PersistedTask.from_dict(data)

    def load_all_tasks(self) -> list[PersistedTask]:
        if not self.tasks_dir.exists():
            return []
        tasks: list[PersistedTask] = []
        for path in sorted(self.tasks_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                tasks.append(PersistedTask.from_dict(data))
            except (OSError, ValueError, KeyError):
                continue
        return tasks

    def delete_task(self, task_id: str) -> None:
        try:
            self.task_path(task_id).unlink(missing_ok=True)
        except ValueError:
            pass


@dataclass
class RecoveryResult:
    """Tasks categorized during agent startup recovery."""

    resumed: list[PersistedTask] = field(default_factory=list)
    paused: list[PersistedTask] = field(default_factory=list)
    reported_finished: list[str] = field(default_factory=list)


async def recover_tasks(
    store: StateStore,
    docker_ctl: DockerController,
    control_plane: RecoveryControlPlane,
    *,
    gateway: GatewayServer | None = None,
    seq_counter: SeqCounter | None = None,
    redis_relay: RedisRelay | None = None,
) -> RecoveryResult:
    """Reload ``/data/tasks/*.json`` and reconcile against Docker containers."""
    result = RecoveryResult()
    persisted = store.load_all_tasks()
    if not persisted:
        return result

    containers = await docker_ctl.list_sd_containers(all_containers=True)
    by_lease = {(c.task_id, c.lease_id): c for c in containers if c.task_id and c.lease_id}

    for task in persisted:
        if seq_counter is not None:
            seq_counter.set_seq(task.taskId, task.seq)

        # A task ID survives retries. Never attach credentials to, or remove,
        # another attempt's container, even when the persisted ID is stale.
        matched = by_lease.get((task.taskId, task.leaseId))

        if matched is not None and matched.running:
            if task.containerId != matched.id:
                task.containerId = matched.id
                store.save_task(task)
            if gateway is not None:
                creds = task.to_gateway_creds()
                if creds is not None:
                    gateway.register_task(creds)
            result.resumed.append(task)
            continue

        if task.paused:
            # Resume from the volume. The persisted ID may belong to a
            # previous container that has already exited or disappeared.
            task.containerId = None
            store.save_task(task)
            if gateway is not None:
                creds = task.to_gateway_creds()
                if creds is not None:
                    gateway.register_task(creds)
            result.paused.append(task)
            continue

        # Container is missing or exited while not paused
        exit_code = 1
        reason = "container_missing_on_recovery"
        final_stats: dict[str, Any] = {}

        if matched is not None:
            inspected = await docker_ctl.inspect_container(matched.id)
            if inspected is not None and inspected.exit_code is not None:
                exit_code = inspected.exit_code
            reason = (
                "exited_during_agent_restart" if exit_code == 0 else "crashed_during_agent_restart"
            )

        if redis_relay is not None:
            try:
                snap = await redis_relay.drain_progress(task.slot, task.crawlId)
                final_stats = dict(snap.stats)
                if snap.pages or snap.logs:
                    pseq = (
                        seq_counter.next_seq(task.taskId)
                        if seq_counter is not None
                        else task.seq + 1
                    )
                    task.seq = pseq
                    await control_plane.report_progress(
                        task.taskId,
                        task.leaseId,
                        pseq,
                        {
                            "state": snap.state,
                            "stats": snap.stats,
                            "pages": snap.pages,
                            "logs": snap.logs,
                        },
                    )
            except Exception:  # pylint: disable=broad-except
                pass

        fseq = seq_counter.next_seq(task.taskId) if seq_counter is not None else task.seq + 1
        try:
            await control_plane.report_finished(
                task.taskId,
                task.leaseId,
                fseq,
                exit_code=exit_code,
                reason=reason,
                final_stats=final_stats,
            )
        except LeaseRevokedError:
            pass

        if matched is not None:
            await docker_ctl.remove_container(matched.id, force=True)
        if task.volumeName:
            await docker_ctl.remove_volume(task.volumeName, force=True)
        if redis_relay is not None:
            try:
                await redis_relay.clear_db(task.slot)
            except Exception:  # pylint: disable=broad-except
                pass
        if gateway is not None:
            gateway.unregister_task(task.taskId)
        store.delete_task(task.taskId)
        result.reported_finished.append(task.taskId)

    return result
