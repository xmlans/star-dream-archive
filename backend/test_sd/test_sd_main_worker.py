import asyncio
import base64
import os
import socket
from unittest.mock import AsyncMock

import pytest

from btrixcloud import main_worker
from btrixcloud.sd.secrets import SecretBox
from btrixcloud.sd.storage_jobs import storage_jobs
from btrixcloud.sd.worker_jobs import PeriodicJob, WorkerContext


def test_build_jobs_matches_storage_jobs():
    jobs = main_worker.build_jobs()
    assert [j.name for j in jobs] == [
        *(j.name for j in storage_jobs()),
        "portal-refresh",
        "agent-upload-cleanup",
        "agent-finish-recovery",
        "scheduler",
    ]
    scheduler_job = jobs[-1]
    assert scheduler_job.interval_seconds == 3
    assert scheduler_job.jitter_seconds == 0
    assert scheduler_job.run is main_worker.run_scheduler_tick


def test_worker_owner_unique():
    a, b = main_worker.worker_owner(), main_worker.worker_owner()
    assert a != b
    assert all(owner.startswith(socket.gethostname()) for owner in (a, b))


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_heartbeat_replaced_or_survives_write_error(tmp_path, missing):
    path = (tmp_path / "missing" if missing else tmp_path) / "beat"
    sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await main_worker.write_heartbeats(
            str(path), sleep=sleep, clock=iter([100, 130, 160]).__next__
        )
    assert sleep.await_count == 3
    assert not path.with_suffix(".tmp").exists()
    if not missing:
        assert path.read_text() == "160"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_leader_reencrypts_then_runs_even_if_rotation_fails(
    sd_ops, monkeypatch, failure
):
    registry = sd_ops.registry
    registry.box = SecretBox(
        os.urandom(32), previous=base64.b64decode(os.environ["SD_SECRETS_KEY"])
    )
    if failure:
        monkeypatch.setattr(
            registry, "reencrypt_all", AsyncMock(side_effect=RuntimeError())
        )
    ctx = WorkerContext(registry.mdb, sd_ops, None, None, None)
    calls = []

    async def run(actual):
        calls.append(actual)
        if not failure:
            assert (
                await ctx.mdb["sd_audit_log"].count_documents(
                    {"action": "secrets.reencrypt"}
                )
                == 1
            )
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(
            main_worker.leader_work(
                ctx, [PeriodicJob("probe", 3600, run, jitter_seconds=0)]
            ),
            3,
        )
    assert calls == [ctx]


@pytest.mark.asyncio
async def test_main_refuses_non_k8s_before_ops(monkeypatch):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(main_worker, "init_logging", lambda: None)
    assert await main_worker.main() == 1


def test_chart_probe_honors_heartbeat_override(tmp_path):
    import json
    import subprocess
    import sys
    import time
    from pathlib import Path

    template = (
        Path(__file__).resolve().parents[2] / "chart" / "templates" / "sd-worker.yaml"
    )
    line = next(
        line
        for line in template.read_text(encoding="utf-8").splitlines()
        if "sys.exit(0 if" in line
    )
    probe = json.loads(line.strip()[2:])
    heartbeat = tmp_path / "beat"
    env = {**os.environ, "SD_WORKER_HEARTBEAT": str(heartbeat)}

    def run_probe():
        return subprocess.run(
            [sys.executable, "-c", probe], env=env, capture_output=True, check=False
        ).returncode

    assert run_probe() != 0
    heartbeat.touch()
    assert run_probe() == 0
    old = time.time() - 181
    os.utime(heartbeat, (old, old))
    assert run_probe() != 0
