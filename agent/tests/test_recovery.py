"""Black-box tests for StateStore persistence and startup crash recovery."""

from __future__ import annotations

import json
import os
import stat
import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from sd_agent.docker_ctl import ContainerInfo
from sd_agent import main
from sd_agent.config import AgentConfig
from sd_agent.gateway import GatewayCreds, GatewayServer, LeaseRevokedError, SeqCounter
from sd_agent.recovery import PersistedTask, StateStore, recover_tasks
from sd_agent.redis_relay import ProgressSnapshot


class DummyControlPlane:
    def __init__(self, *, revoke_finished: bool = False) -> None:
        self.progress_calls: list[dict[str, Any]] = []
        self.finished_calls: list[dict[str, Any]] = []
        self.revoke_finished = revoke_finished

    async def report_progress(
        self, task_id: str, lease_id: str, seq: int, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        self.progress_calls.append(
            {
                "task_id": task_id,
                "lease_id": lease_id,
                "seq": seq,
                "payload": dict(payload),
            }
        )
        return {"ok": True}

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
        self.finished_calls.append(
            {
                "task_id": task_id,
                "lease_id": lease_id,
                "seq": seq,
                "exit_code": exit_code,
                "reason": reason,
                "final_stats": dict(final_stats or {}),
            }
        )
        if self.revoke_finished:
            raise LeaseRevokedError("lease_revoked")
        return {"ok": True}

    # Unused Gateway protocol stubs for constructing GatewayServer
    async def request_upload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def request_upload_parts(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def complete_upload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def request_download(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def report_file(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}


class DummyS3Transport:
    async def put_stream(self, *args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, ""

    async def get_stream(self, *args: Any, **kwargs: Any) -> tuple[int, Mapping[str, str], Any]:
        async def _empty() -> Any:
            if False:
                yield b""

        return 200, {}, _empty()


@dataclass
class FakeDockerController:
    containers: list[ContainerInfo] = field(default_factory=list)
    inspected: dict[str, ContainerInfo] = field(default_factory=dict)
    removed_containers: list[str] = field(default_factory=list)
    removed_volumes: list[str] = field(default_factory=list)

    async def create_volume(self, name: str, labels: Mapping[str, str] | None = None) -> str:
        return name

    async def remove_volume(self, name: str, force: bool = True) -> None:
        self.removed_volumes.append(name)

    async def create_and_start_crawler(self, **kwargs: Any) -> str:
        return "new-cid"

    async def inspect_container(self, container_id: str) -> ContainerInfo | None:
        return self.inspected.get(container_id)

    async def stop_container(self, container_id: str, timeout: int = 30) -> None:
        return None

    async def remove_container(self, container_id: str, force: bool = True) -> None:
        self.removed_containers.append(container_id)

    async def list_sd_containers(self, all_containers: bool = True) -> list[ContainerInfo]:
        return list(self.containers)

    async def list_images(self) -> list[str]:
        return []

    async def get_docker_version(self) -> str | None:
        return "27.0.0"


class FakeRedisRelay:
    def __init__(self, snapshots: dict[int, ProgressSnapshot] | None = None) -> None:
        self.snapshots = snapshots or {}
        self.cleared_slots: list[int] = []

    async def drain_progress(self, slot: int, crawl_id: str) -> ProgressSnapshot:
        return self.snapshots.get(
            slot, ProgressSnapshot(state="running", stats={"found": 0, "done": 0})
        )

    async def clear_db(self, slot: int) -> None:
        self.cleared_slots.append(slot)


def _make_task(
    task_id: str,
    *,
    slot: int = 0,
    seq: int = 5,
    container_id: str | None = "cid-1",
    volume_name: str = "sd-task-1",
    paused: bool = False,
    profile_key: str | None = "org-1/profiles/p.tar.gz",
) -> PersistedTask:
    return PersistedTask(
        taskId=task_id,
        crawlId=f"crawl-{task_id}",
        leaseId=f"lease-{task_id}",
        slot=slot,
        seq=seq,
        containerId=container_id,
        volumeName=volume_name,
        gatewayCreds={
            "accessKey": f"ak-{task_id}",
            "secretKey": f"sk-{task_id}",
            "webhookToken": f"wh-{task_id}",
        },
        profileKey=profile_key,
        storePath=f"org-1/crawls/crawl-{task_id}",
        crawlerImage="docker.io/webrecorder/browsertrix-crawler:1.0",
        crawlConfig={"seeds": [{"url": "https://example.com"}]},
        args={"workers": 2, "generateWACZ": True},
        env={"STORE_PATH": f"org-1/crawls/crawl-{task_id}"},
        limits={"cpu": "2", "memory": "2Gi"},
        paused=paused,
        startedAt="2026-12-20T00:00:00+00:00",
    )


def test_state_store_0600_token_and_task_json_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chmod_calls: list[tuple[str, int]] = []
    real_chmod = os.chmod

    def _spy_chmod(path: Any, mode: int) -> None:
        chmod_calls.append((Path(path).name, mode))
        real_chmod(path, mode)

    monkeypatch.setattr(os, "chmod", _spy_chmod)

    store = StateStore(tmp_path)
    store.save_node_token("sdn_secret_token_123", node_id="node-42")

    assert store.load_node_token() == "sdn_secret_token_123"
    assert store.load_node_id() == "node-42"
    assert ("node-token", 0o600) in chmod_calls
    assert ("node-id", 0o600) in chmod_calls
    if os.name != "nt":
        assert stat.S_IMODE(store.token_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(store.node_id_path.stat().st_mode) == 0o600

    task = _make_task("task-alpha", slot=2, seq=11, paused=True)
    task.resumeRequested = True
    saved_path = store.save_task(task)
    assert saved_path == store.tasks_dir / "task-alpha.json"
    assert ("task-alpha.json", 0o600) in chmod_calls
    if os.name != "nt":
        assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600

    loaded = store.load_task("task-alpha")
    assert loaded == task
    assert loaded.resumeRequested is True

    # Missing resumeRequested in older persisted JSON defaults to False
    raw_task_data = json.loads(saved_path.read_text(encoding="utf-8"))
    raw_task_data.pop("resumeRequested")
    assert PersistedTask.from_dict(raw_task_data).resumeRequested is False
    creds = loaded.to_gateway_creds()
    assert isinstance(creds, GatewayCreds)
    assert creds.task_id == "task-alpha"
    assert creds.allowed_profile_key == "org-1/profiles/p.tar.gz"

    # Corrupted JSON in tasks dir is skipped gracefully by load_all_tasks
    (store.tasks_dir / "corrupt.json").write_text("{bad json", encoding="utf-8")
    assert store.load_all_tasks() == [task]

    store.delete_task("task-alpha")
    assert store.load_task("task-alpha") is None

    # JSON-format legacy node-token file is also readable
    store.node_id_path.unlink()
    store.token_path.write_text(
        json.dumps({"token": "sdn_json", "nodeId": "node-99"}), encoding="utf-8"
    )
    assert store.load_node_token() == "sdn_json"
    assert store.load_node_id() == "node-99"


@pytest.mark.asyncio
async def test_recover_tasks_resumes_live_preserves_paused_and_cleans_missing_or_exited(
    tmp_path: Path,
) -> None:
    store = StateStore(tmp_path)

    live_task = _make_task("t-live", slot=0, seq=10, container_id="cid-old", volume_name="vol-live")
    paused_task = _make_task(
        "t-paused", slot=1, seq=4, container_id=None, volume_name="vol-paused", paused=True
    )
    missing_task = _make_task(
        "t-missing", slot=2, seq=7, container_id="cid-gone", volume_name="vol-missing"
    )
    crashed_task = _make_task(
        "t-crashed", slot=3, seq=3, container_id="cid-crashed", volume_name="vol-crashed"
    )

    for t in (live_task, paused_task, missing_task, crashed_task):
        store.save_task(t)

    docker_ctl = FakeDockerController(
        containers=[
            # Matched by sd.task_id label even though containerId changed
            ContainerInfo(
                id="cid-live-actual",
                name="sd-crawler-t-live",
                status="running",
                running=True,
                exit_code=None,
                oom_killed=False,
                labels={"sd.managed": "1", "sd.task_id": "t-live", "sd.lease_id": "lease-t-live"},
            ),
            ContainerInfo(
                id="cid-crashed",
                name="sd-crawler-t-crashed",
                status="exited",
                running=False,
                exit_code=None,
                oom_killed=True,
                labels={
                    "sd.managed": "1",
                    "sd.task_id": "t-crashed",
                    "sd.lease_id": "lease-t-crashed",
                },
            ),
        ],
        inspected={
            "cid-crashed": ContainerInfo(
                id="cid-crashed",
                name="sd-crawler-t-crashed",
                status="exited",
                running=False,
                exit_code=137,
                oom_killed=True,
                labels={
                    "sd.managed": "1",
                    "sd.task_id": "t-crashed",
                    "sd.lease_id": "lease-t-crashed",
                },
            )
        },
    )

    cp = DummyControlPlane()
    seq_counter = SeqCounter()
    gateway = GatewayServer(cp, DummyS3Transport(), seq_counter=seq_counter)
    redis_relay = FakeRedisRelay(
        snapshots={
            2: ProgressSnapshot(
                state="running",
                stats={"found": 10, "done": 8, "failed": 0, "size": 512},
                pages=[{"url": "https://example.com"}],
                logs=["last log line"],
            ),
            3: ProgressSnapshot(
                state="running",
                stats={"found": 5, "done": 2, "failed": 0, "size": 128},
            ),
        }
    )

    result = await recover_tasks(
        store,
        docker_ctl,
        cp,
        gateway=gateway,
        seq_counter=seq_counter,
        redis_relay=redis_relay,
    )

    # 1. Live container resumed & containerId updated + gateway creds registered
    assert [t.taskId for t in result.resumed] == ["t-live"]
    assert result.resumed[0].containerId == "cid-live-actual"
    assert store.load_task("t-live") is not None
    assert gateway.get_creds_for_task("t-live") is not None
    assert seq_counter.get_seq("t-live") == 10

    # 2. Paused task preserved + gateway creds registered
    assert [t.taskId for t in result.paused] == ["t-paused"]
    assert store.load_task("t-paused") is not None
    assert gateway.get_creds_for_task("t-paused") is not None

    # 3. Missing and crashed tasks reported finished (non-zero exit) & cleaned up
    assert sorted(result.reported_finished) == ["t-crashed", "t-missing"]

    finished_by_id = {c["task_id"]: c for c in cp.finished_calls}
    assert finished_by_id["t-missing"]["exit_code"] == 1
    assert finished_by_id["t-missing"]["reason"] == "container_missing_on_recovery"
    assert finished_by_id["t-missing"]["seq"] == 9  # seq 8 used for final progress drain
    assert finished_by_id["t-missing"]["final_stats"] == {
        "found": 10,
        "done": 8,
        "failed": 0,
        "size": 512,
    }

    assert finished_by_id["t-crashed"]["exit_code"] == 137
    assert finished_by_id["t-crashed"]["reason"] == "crashed_during_agent_restart"
    assert finished_by_id["t-crashed"]["seq"] == 4

    assert len(cp.progress_calls) == 1
    assert cp.progress_calls[0]["task_id"] == "t-missing"
    assert cp.progress_calls[0]["seq"] == 8

    assert "cid-crashed" in docker_ctl.removed_containers
    assert set(docker_ctl.removed_volumes) == {"vol-missing", "vol-crashed"}
    assert set(redis_relay.cleared_slots) == {2, 3}
    assert gateway.get_creds_for_task("t-missing") is None
    assert gateway.get_creds_for_task("t-crashed") is None
    assert store.load_task("t-missing") is None
    assert store.load_task("t-crashed") is None


@pytest.mark.asyncio
async def test_recover_tasks_handles_lease_revoked_during_finish(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.save_task(_make_task("t-revoked", slot=0, seq=1, volume_name="vol-revoked"))

    docker_ctl = FakeDockerController(containers=[])
    cp = DummyControlPlane(revoke_finished=True)
    gateway = GatewayServer(cp, DummyS3Transport())

    result = await recover_tasks(store, docker_ctl, cp, gateway=gateway)

    assert result.reported_finished == ["t-revoked"]
    assert docker_ctl.removed_volumes == ["vol-revoked"]
    assert store.load_task("t-revoked") is None


@pytest.mark.asyncio
async def test_recovery_ignores_another_lease_of_same_task(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    task = _make_task("reused", slot=0, seq=2, volume_name="old-volume")
    task.containerId = "new-container"
    store.save_task(task)
    other = ContainerInfo(
        id="new-container",
        name="crawler",
        status="running",
        running=True,
        exit_code=None,
        oom_killed=False,
        labels={"sd.task_id": task.taskId, "sd.lease_id": "different"},
    )
    docker = FakeDockerController(containers=[other])
    cp = DummyControlPlane(revoke_finished=True)
    result = await recover_tasks(store, docker, cp)
    assert not result.resumed
    assert not docker.removed_containers
    assert cp.finished_calls[0]["lease_id"] == task.leaseId


def make_runtime(tmp_path):
    return main.AgentRuntime(
        AgentConfig(main_url="https://example.test", data_dir=tmp_path),
        docker_ctl=AsyncMock(),
        redis_relay=AsyncMock(),
        control_plane=AsyncMock(),
        s3_session=AsyncMock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_stop_after_paused_container_exited(tmp_path, revoked):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True, container_id=None)
    runtime._tasks[task.taskId] = task
    runtime._used_slots[task.slot] = task.taskId
    runtime.seq_counter.set_seq(task.taskId, task.seq)
    if revoked:
        runtime.control_plane.report_finished.side_effect = LeaseRevokedError("expired")
    await runtime.handle_command(task.taskId, "stop")
    runtime.control_plane.report_finished.assert_awaited_once_with(
        task.taskId, task.leaseId, 6, exit_code=0, reason="stopped_by_user"
    )
    runtime.redis_relay.set_stopping.assert_not_awaited()
    assert not runtime._tasks and not runtime._used_slots
    assert runtime.store.load_task(task.taskId) is None


@pytest.mark.asyncio
async def test_stop_during_pause_keeps_monitor_finishing(tmp_path):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True)
    runtime._tasks[task.taskId] = task
    await runtime.handle_command(task.taskId, "stop")
    runtime.redis_relay.set_stopping.assert_awaited_once_with(task.slot, task.crawlId)
    assert not task.paused and not runtime.store.load_task(task.taskId).paused
    runtime.control_plane.report_finished.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_waits_for_paused_detach(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True)
    runtime._tasks[task.taskId] = task
    monkeypatch.setattr(main, "RELAY_INTERVAL_SECONDS", 0)
    runtime.redis_relay.drain_progress.return_value = ProgressSnapshot("running", {"done": 3})
    runtime.docker_ctl.inspect_container.return_value = SimpleNamespace(running=False)
    started, release = asyncio.Event(), asyncio.Event()

    async def detach(*args, **kwargs):
        started.set()
        await release.wait()

    runtime.docker_ctl.remove_container.side_effect = detach
    runtime._start_monitor(task)
    async with asyncio.timeout(2):
        await started.wait()
        stop = asyncio.create_task(runtime.handle_command(task.taskId, "stop"))
        await asyncio.sleep(0)
        assert not stop.done()
        release.set()
        await stop
    runtime.control_plane.report_finished.assert_awaited_once()
    assert not runtime._tasks and not runtime._monitors


@pytest.mark.asyncio
async def test_resume_before_monitor_observes_paused_exit(tmp_path):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True)
    runtime._tasks[task.taskId] = task
    runtime._deadlines[task.taskId] = main.time.monotonic() + 30
    runtime.docker_ctl.inspect_container.return_value = SimpleNamespace(running=False)
    runtime.docker_ctl.create_and_start_crawler.return_value = "new-container"
    try:
        await runtime.handle_command(task.taskId, "resume")
        runtime.docker_ctl.remove_container.assert_awaited_once_with("cid-1", force=True)
        assert task.containerId == "new-container" and not task.paused
        assert runtime.store.load_task(task.taskId).containerId == "new-container"
        runtime.control_plane.report_finished.assert_not_awaited()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_late_inspect_of_old_container_does_not_finish_resumed_task(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True)
    runtime._tasks[task.taskId] = task
    runtime._deadlines[task.taskId] = main.time.monotonic() + 30
    monkeypatch.setattr(main, "RELAY_INTERVAL_SECONDS", 0)
    runtime.redis_relay.drain_progress.return_value = ProgressSnapshot("running", {})
    runtime.docker_ctl.create_and_start_crawler.return_value = "new-container"
    inspecting, resumed, monitoring_new = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def inspect(container_id):
        if container_id == "new-container":
            monitoring_new.set()
            return SimpleNamespace(running=True)
        if not inspecting.is_set():
            inspecting.set()
            await resumed.wait()
        return SimpleNamespace(running=False, exit_code=0)

    runtime.docker_ctl.inspect_container.side_effect = inspect
    runtime._start_monitor(task)
    try:
        async with asyncio.timeout(2):
            await inspecting.wait()
            await runtime.handle_command(task.taskId, "resume")
            resumed.set()
            await monitoring_new.wait()
        runtime.control_plane.report_finished.assert_not_awaited()
        assert runtime._tasks[task.taskId].containerId == "new-container"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_ack_arriving_after_ttl_does_not_launch(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    times = iter([0.0, 6.0])
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: next(times)))
    runtime.control_plane.ack_task.return_value = {"leaseSeconds": 5}
    await runtime.assign_task(
        {
            "taskId": "t1",
            "leaseId": "l1",
            "crawlId": "c1",
            "crawlerImage": "docker.io/webrecorder/browsertrix-crawler:latest",
        }
    )
    runtime.control_plane.ack_task.assert_awaited_once()
    runtime.docker_ctl.create_and_start_crawler.assert_not_awaited()
    assert not runtime._tasks and not runtime._used_slots


@pytest.mark.asyncio
async def test_delayed_heartbeat_cannot_revive_expired_task(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1")
    runtime._tasks[task.taskId] = task
    runtime._deadlines[task.taskId] = 5.0
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(main, "collect_host_metrics", AsyncMock(return_value={}))

    async def respond(*args):
        clock.now = 6.0
        return {"settings": {"leaseSeconds": 60}}

    runtime.control_plane.heartbeat.side_effect = respond
    await runtime.heartbeat_once()
    runtime.docker_ctl.remove_container.assert_awaited_once_with(task.containerId, force=True)
    assert not runtime._tasks and not runtime._deadlines


@pytest.mark.asyncio
async def test_monitor_can_clean_its_own_task(tmp_path):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1")
    runtime._tasks[task.taskId] = task
    runtime.store.save_task(task)

    async def cleanup():
        runtime._monitors[task.taskId] = asyncio.current_task()
        await runtime._abort_task(task.taskId)
        await asyncio.sleep(0)

    await asyncio.create_task(cleanup())
    assert runtime.store.load_task(task.taskId) is None
    runtime.docker_ctl.remove_container.assert_awaited_once()


@pytest.mark.asyncio
async def test_gateway_and_progress_preserve_wire_order_without_blocking_heartbeat(
    tmp_path, monkeypatch
):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1")
    runtime._tasks[task.taskId] = task
    runtime.seq_counter.set_seq(task.taskId, task.seq)
    client = main.ControlPlaneHttpClient("https://example.test")
    started, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def record(path, payload, **kwargs):
        calls.append(path.rsplit("/", 1)[-1])
        if path.endswith("/uploads"):
            started.set()
            await resume.wait()
        return {}

    monkeypatch.setattr(client, "_send", record)
    upload = asyncio.create_task(
        client.request_upload(
            task.taskId,
            task.leaseId,
            runtime.gateway.seq_counter.next_seq(task.taskId),
            "a.wacz",
            multipart=False,
        )
    )
    await asyncio.wait_for(started.wait(), 1)
    assert runtime.store.load_task(task.taskId).seq == 6
    progress = asyncio.create_task(
        client.report_progress(
            task.taskId, task.leaseId, runtime.seq_counter.next_seq(task.taskId), {}
        )
    )
    await asyncio.sleep(0)
    await asyncio.wait_for(client.heartbeat({}, []), 1)
    assert calls == ["uploads", "heartbeat"]
    resume.set()
    await asyncio.gather(upload, progress)
    assert calls[-1] == "progress"
    assert runtime.store.load_task(task.taskId).seq == 7


@pytest.mark.asyncio
async def test_failed_container_removal_quarantines_slot(tmp_path):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1")
    runtime._tasks[task.taskId] = task
    runtime._used_slots[task.slot] = task.taskId
    runtime.store.save_task(task)
    runtime.docker_ctl.remove_container.side_effect = [TimeoutError(), None]
    await runtime._abort_task(task.taskId)
    assert runtime._allocate_slot("t2") is None
    assert runtime.store.load_task(task.taskId) is not None
    runtime.redis_relay.clear_db.assert_not_awaited()
    await runtime._abort_task(task.taskId)
    assert runtime._allocate_slot("t2") == task.slot
    assert runtime.store.load_task(task.taskId) is None
    runtime.redis_relay.clear_db.assert_awaited_once_with(task.slot)


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", ["other", "live", "stopped"])
async def test_container_reuse_checks_lease_and_immutable_id(previous):
    client = main.DockerHttpClient()
    old = ContainerInfo(
        id="immutable-id",
        name="old",
        status="running" if previous == "live" else "exited",
        running=previous == "live",
        exit_code=0,
        oom_killed=False,
        labels={"sd.task_id": "task", "sd.lease_id": "wrong" if previous == "other" else "lease"},
    )
    client.inspect_container = AsyncMock(return_value=old)
    client.remove_container = AsyncMock()
    client._request = AsyncMock(return_value=(201, {"Id": "new"}))
    image = "docker.io/webrecorder/browsertrix-crawler:latest"

    async def launch():
        return await client.create_and_start_crawler(
            task_id="task",
            lease_id="lease",
            crawl_id="crawl",
            crawler_image=image,
            image_allowlist=[image],
            crawl_config={},
            args={},
            task_env={},
            volume_name="vol",
            redis_store_url="redis://localhost/0",
            gateway_host="http://localhost",
            access_key="test",
            secret_key="test",
            webhook_token="test",
            crawl_network="test",
        )

    if previous == "stopped":
        assert await launch() == "new"
        client.remove_container.assert_awaited_once_with("immutable-id", force=False)
    else:
        with pytest.raises(main.DockerError):
            await launch()
        client.remove_container.assert_not_awaited()
        client._request.assert_not_awaited()
    client.inspect_container.assert_awaited_once_with("sd-crawler-task-lease")


@pytest.mark.asyncio
async def test_expired_resume_cleans_up_late_docker_success(tmp_path):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True, container_id=None)
    runtime._tasks[task.taskId] = task
    runtime._used_slots[task.slot] = task.taskId
    runtime._deadlines[task.taskId] = main.time.monotonic() + 30

    async def delayed_start(**kwargs):
        runtime._deadlines[task.taskId] = 0
        await runtime._expire_tasks()
        assert runtime._allocate_slot("t2") is None
        return "late"

    runtime.docker_ctl.create_and_start_crawler.side_effect = delayed_start
    with pytest.raises(LeaseRevokedError):
        await runtime.handle_command(task.taskId, "resume")
    runtime.docker_ctl.remove_container.assert_awaited_once_with("late", force=True)
    assert not runtime._used_slots and not runtime._monitors
    assert runtime.store.load_task(task.taskId) is None


@pytest.mark.asyncio
async def test_pause_resume_while_container_still_running_defers_until_exit(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True, container_id="cid-pausing")
    runtime._tasks[task.taskId] = task
    runtime._used_slots[task.slot] = task.taskId
    runtime._deadlines[task.taskId] = main.time.monotonic() + 30
    runtime.store.save_task(task)
    monkeypatch.setattr(main, "RELAY_INTERVAL_SECONDS", 0)
    runtime.redis_relay.drain_progress.return_value = ProgressSnapshot("paused", {})
    runtime.docker_ctl.create_and_start_crawler.return_value = "cid-relaunched"

    still_running = True
    monitoring_new = asyncio.Event()

    async def inspect(container_id):
        if container_id == "cid-relaunched":
            monitoring_new.set()
            return SimpleNamespace(running=True)
        return SimpleNamespace(running=still_running, exit_code=None if still_running else 0)

    runtime.docker_ctl.inspect_container.side_effect = inspect

    # Resume arrives while paused container is still exiting (running=True)
    await runtime.handle_command(task.taskId, "resume")
    assert task.resumeRequested is True
    assert task.paused is True
    assert runtime.store.load_task(task.taskId).resumeRequested is True
    runtime.redis_relay.set_paused.assert_not_awaited()
    runtime.docker_ctl.create_and_start_crawler.assert_not_awaited()

    # Container exits 0 -> monitor removes old container, clears paused/resumeRequested, relaunches
    still_running = False
    runtime._start_monitor(task)
    try:
        async with asyncio.timeout(2):
            await monitoring_new.wait()
        runtime.docker_ctl.remove_container.assert_awaited_once_with("cid-pausing", force=True)
        runtime.redis_relay.set_paused.assert_awaited_once_with(
            task.slot, task.crawlId, paused=False
        )
        runtime.docker_ctl.create_and_start_crawler.assert_awaited_once()
        runtime.control_plane.report_finished.assert_not_awaited()
        assert task.containerId == "cid-relaunched"
        assert task.paused is False
        assert task.resumeRequested is False
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_stop_clears_pending_resume_requested(tmp_path):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True, container_id="cid-1")
    task.resumeRequested = True
    runtime._tasks[task.taskId] = task
    runtime.store.save_task(task)

    await runtime.handle_command(task.taskId, "stop")
    assert task.resumeRequested is False
    assert task.paused is False
    assert runtime.store.load_task(task.taskId).resumeRequested is False
    runtime.redis_relay.set_stopping.assert_awaited_once_with(task.slot, task.crawlId)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exit_code", "fail_reason", "expected_reason"),
    [
        (14, None, "size-limit"),
        (15, None, "time-limit"),
        (14, "custom-fail", "custom-fail"),
        (137, None, "exit_137"),
    ],
)
async def test_monitor_maps_exit_codes_14_and_15_to_limit_reasons(
    tmp_path, monkeypatch, exit_code, fail_reason, expected_reason
):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=False, container_id="cid-1")
    runtime._tasks[task.taskId] = task
    runtime._used_slots[task.slot] = task.taskId
    runtime.store.save_task(task)
    monkeypatch.setattr(main, "RELAY_INTERVAL_SECONDS", 0)
    runtime.redis_relay.drain_progress.return_value = ProgressSnapshot(
        "running", {"done": 4}, fail_reason=fail_reason
    )
    runtime.docker_ctl.inspect_container.return_value = SimpleNamespace(
        running=False, exit_code=exit_code
    )

    runtime._start_monitor(task)
    async with asyncio.timeout(2):
        await runtime._monitors[task.taskId]

    runtime.control_plane.report_finished.assert_awaited_once()
    kwargs = runtime.control_plane.report_finished.await_args.kwargs
    assert kwargs["exit_code"] == exit_code
    assert kwargs["reason"] == expected_reason
    assert not runtime._tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_on_report", [False, True])
async def test_cancel_reports_finished_immediately_before_abort(tmp_path, raise_on_report):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=True, container_id="cid-1")
    task.resumeRequested = True
    runtime._tasks[task.taskId] = task
    runtime._used_slots[task.slot] = task.taskId
    runtime.seq_counter.set_seq(task.taskId, 5)
    runtime.store.save_task(task)

    order: list[str] = []

    async def _set_canceled(*args, **kwargs):
        order.append("set_canceled")

    async def _report_finished(*args, **kwargs):
        order.append("report_finished")
        if raise_on_report:
            raise LeaseRevokedError("already revoked")

    async def _remove_container(*args, **kwargs):
        order.append("remove_container")

    runtime.redis_relay.set_canceled.side_effect = _set_canceled
    runtime.control_plane.report_finished.side_effect = _report_finished
    runtime.docker_ctl.remove_container.side_effect = _remove_container

    await runtime.handle_command(task.taskId, "cancel")

    runtime.control_plane.report_finished.assert_awaited_once_with(
        task.taskId,
        task.leaseId,
        6,
        exit_code=0,
        reason="canceled",
    )
    assert order == ["set_canceled", "report_finished", "remove_container"]
    assert not runtime._tasks
    assert not runtime._used_slots
    assert runtime.store.load_task(task.taskId) is None


def _monitored(tmp_path, monkeypatch, *, lease_seconds):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=False, container_id="cid-1")
    runtime._tasks[task.taskId] = task
    runtime._used_slots[task.slot] = task.taskId
    runtime._deadlines[task.taskId] = main.time.monotonic() + lease_seconds
    runtime.store.save_task(task)
    monkeypatch.setattr(main, "RELAY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(main, "REPORT_RETRY_SECONDS", 0.01)
    runtime.redis_relay.drain_progress.side_effect = [
        ProgressSnapshot("running", {"done": 1}, pages=[{"id": "p1"}]),
        ProgressSnapshot("running", {"done": 1}),
    ]
    runtime.docker_ctl.inspect_container.return_value = SimpleNamespace(running=False, exit_code=0)
    return runtime, task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [main.aiohttp.ClientConnectionError("down"), main.ControlPlaneError(502, "bad gateway")],
)
async def test_control_plane_outage_keeps_crawl_and_drained_pages(tmp_path, monkeypatch, error):
    runtime, task = _monitored(tmp_path, monkeypatch, lease_seconds=30)
    cp = runtime.control_plane
    cp.report_progress.side_effect = [error, error, {"ok": True}]
    cp.report_finished.side_effect = [error, {"ok": True}]

    runtime._start_monitor(task)
    async with asyncio.timeout(5):
        await runtime._monitors[task.taskId]

    sent = cp.report_progress.await_args_list
    assert [c.args[3]["pages"] for c in sent] == [[{"id": "p1"}]] * 3
    finished = cp.report_finished.await_args_list
    assert [c.kwargs["reason"] for c in finished] == ["completed", "completed"]
    seqs = [c.args[2] for c in [*sent, *finished]]
    assert seqs == sorted(set(seqs)), "a reused sequence is dropped as a duplicate"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, lease_seconds",
    [
        (main.aiohttp.ClientConnectionError("down"), 0),
        (main.ControlPlaneError(400, "bad request"), 30),
        (LeaseRevokedError("lease_revoked"), 30),
    ],
)
async def test_report_gives_up_without_a_lease_or_on_rejection(
    tmp_path, monkeypatch, error, lease_seconds
):
    runtime, task = _monitored(tmp_path, monkeypatch, lease_seconds=lease_seconds)
    runtime.control_plane.report_progress.side_effect = error

    runtime._start_monitor(task)
    async with asyncio.timeout(5):
        await runtime._monitors[task.taskId]

    runtime.control_plane.report_progress.assert_awaited_once()
    assert not runtime._tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("reached, found", [(False, 0), (True, 0), (False, 3)])
async def test_crawl_that_cannot_reach_the_dedupe_port_starts_over_without_it(
    tmp_path, monkeypatch, reached, found
):
    runtime = make_runtime(tmp_path)
    task = _make_task("t1", paused=False, container_id="cid-1")
    task.gatewayCreds["dedupeToken"] = "secret"
    runtime._tasks[task.taskId] = task
    runtime._deadlines[task.taskId] = main.time.monotonic() + 30
    runtime._register_dedupe(task)
    runtime.dedupe._by_task[task.taskId].reached = reached
    monkeypatch.setattr(main, "RELAY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(main, "DEDUPE_CONNECT_SECONDS", 0)
    runtime.redis_relay.drain_progress.return_value = ProgressSnapshot("running", {"found": found})
    runtime.docker_ctl.create_and_start_crawler.return_value = "cid-2"
    seen: list[str] = []
    done = asyncio.Event()

    async def inspect(container_id):
        seen.append(container_id)
        if len(seen) == 4:
            done.set()
        return SimpleNamespace(running=True)

    runtime.docker_ctl.inspect_container.side_effect = inspect
    runtime._start_monitor(task)
    try:
        async with asyncio.timeout(2):
            await done.wait()
        create = runtime.docker_ctl.create_and_start_crawler
        if reached or found:
            assert set(seen) == {"cid-1"}
            create.assert_not_awaited()
            return
        assert seen[:2] == ["cid-1", "cid-2"]
        runtime.docker_ctl.remove_container.assert_awaited_once_with("cid-1", force=True)
        create.assert_awaited_once()
        assert create.await_args.kwargs["redis_dedupe_url"] is None
        assert "dedupeToken" not in runtime.store.load_task(task.taskId).gatewayCreds
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_dedupe_port_opens_before_recovery_talks_to_the_control_plane(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path)
    running, ended = _make_task("t1", paused=False), _make_task("t2", paused=False)
    ended.slot = 1
    for task in (running, ended):
        task.gatewayCreds["dedupeToken"] = f"secret-{task.taskId}"
        runtime.store.save_task(task)
    order: list[str] = []

    async def start():
        order.append("proxy")
        assert set(runtime.dedupe._by_task) == {"t1", "t2"}

    async def recover(*args, **kwargs):
        order.append("recovery")
        return SimpleNamespace(resumed=[], paused=[running])

    async def heartbeat():
        runtime._stop_event.set()

    monkeypatch.setattr(runtime.dedupe, "start", start)
    monkeypatch.setattr(runtime, "start_gateway", AsyncMock())
    monkeypatch.setattr(runtime, "ensure_registered", AsyncMock())
    monkeypatch.setattr(runtime, "heartbeat_once", heartbeat)
    monkeypatch.setattr(main, "recover_tasks", recover)
    try:
        async with asyncio.timeout(5):
            await runtime.run_forever()
        assert order == ["proxy", "recovery"]
        assert set(runtime.dedupe._by_task) == {"t1"}
    finally:
        await runtime.close()
