"""Async Docker Engine HTTP client talking to docker-socket-proxy via aiohttp."""

from __future__ import annotations

import io
import json
import re
import tarfile
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import aiohttp

from .config import sanitize_task_env, validate_and_build_crawler_args, validate_crawler_image

_MEM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(Ki|Mi|Gi|Ti|K|M|G|T|B)?\s*$", re.IGNORECASE)
_MEM_FACTORS = {
    "": 1,
    "b": 1,
    "k": 1000,
    "m": 1000**2,
    "g": 1000**3,
    "t": 1000**4,
    "ki": 1024,
    "mi": 1024**2,
    "gi": 1024**3,
    "ti": 1024**4,
}


class DockerError(RuntimeError):
    """Error returned by the Docker Engine API."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Docker API error ({status}): {message}")
        self.status = status
        self.message = message


def parse_memory_bytes(value: int | float | str | None) -> int | None:
    """Parse Kubernetes/Docker memory quantity into bytes."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    match = _MEM_RE.match(str(value))
    if not match:
        raise ValueError(f"Invalid memory limit: {value!r}")
    num = float(match.group(1))
    unit = (match.group(2) or "").lower()
    return int(num * _MEM_FACTORS[unit])


def parse_nano_cpus(value: int | float | str | None) -> int | None:
    """Parse CPU quantity (cores or millicores like '500m') into NanoCPUs."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, int(float(value) * 1_000_000_000))
    raw = str(value).strip()
    if raw.endswith("m"):
        cores = float(raw[:-1]) / 1000.0
    else:
        cores = float(raw)
    return max(0, int(cores * 1_000_000_000))


def build_tar_bytes(filename: str, content: bytes, mode: int = 0o644) -> bytes:
    """Create a single-file in-memory tar archive for Docker PUT /archive."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name=filename)
        info.size = len(content)
        info.mode = mode
        tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


@dataclass(frozen=True)
class ContainerInfo:
    """Normalized container metadata from Docker Engine inspect/list."""

    id: str
    name: str
    status: str
    running: bool
    exit_code: int | None
    oom_killed: bool
    labels: dict[str, str]
    finished_at: str | None = None

    @property
    def task_id(self) -> str | None:
        return self.labels.get("sd.task_id")

    @property
    def lease_id(self) -> str | None:
        return self.labels.get("sd.lease_id")

    @property
    def crawl_id(self) -> str | None:
        return self.labels.get("sd.crawl_id")


class DockerController(Protocol):
    """Protocol for container lifecycle operations (implemented by DockerHttpClient)."""

    async def create_volume(self, name: str, labels: Mapping[str, str] | None = None) -> str: ...

    async def remove_volume(self, name: str, force: bool = True) -> None: ...

    async def create_and_start_crawler(
        self,
        *,
        task_id: str,
        lease_id: str,
        crawl_id: str,
        crawler_image: str,
        image_allowlist: Sequence[str],
        crawl_config: Mapping[str, Any],
        args: Mapping[str, Any] | None,
        task_env: Mapping[str, Any] | None,
        volume_name: str,
        redis_store_url: str,
        gateway_host: str,
        access_key: str,
        secret_key: str,
        webhook_token: str,
        crawl_network: str,
        redis_dedupe_url: str | None = None,
        profile_key: str | None = None,
        cpu_limit: int | float | str | None = None,
        memory_limit: int | float | str | None = None,
    ) -> str: ...

    async def inspect_container(self, container_id: str) -> ContainerInfo | None: ...

    async def stop_container(self, container_id: str, timeout: int = 30) -> None: ...

    async def remove_container(self, container_id: str, force: bool = True) -> None: ...

    async def list_sd_containers(self, all_containers: bool = True) -> list[ContainerInfo]: ...

    async def list_images(self) -> list[str]: ...

    async def get_docker_version(self) -> str | None: ...


class DockerHttpClient:
    """Direct async HTTP client for Docker Engine via socket-proxy or unix socket."""

    def __init__(
        self,
        socket_url: str = "http://socket-proxy:2375",
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.socket_url = socket_url.strip()
        self._owns_session = session is None
        self._session = session
        self._base_url = self._compute_base_url(self.socket_url)

    @staticmethod
    def _compute_base_url(socket_url: str) -> str:
        if socket_url.startswith("unix://"):
            return "http://localhost"
        return socket_url.rstrip("/")

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            if self.socket_url.startswith("unix://"):
                sock_path = self.socket_url[len("unix://") :]
                connector: aiohttp.BaseConnector = aiohttp.UnixConnector(path=sock_path)
            else:
                connector = aiohttp.TCPConnector()
            self._session = aiohttp.ClientSession(connector=connector)
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Any = None,
        raw_body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        allow_404: bool = False,
    ) -> tuple[int, Any]:
        session = self._get_session()
        url = f"{self._base_url}{path}"
        req_headers = dict(headers or {})
        kwargs: dict[str, Any] = {"params": params, "headers": req_headers}
        if json_body is not None:
            kwargs["json"] = json_body
        elif raw_body is not None:
            kwargs["data"] = raw_body
        async with session.request(method, url, **kwargs) as resp:
            text = await resp.text()
            if resp.status == 404 and allow_404:
                return 404, None
            if resp.status >= 400:
                raise DockerError(resp.status, text)
            if not text:
                return resp.status, None
            ct = resp.headers.get("Content-Type", "")
            if "json" in ct or text.lstrip().startswith(("{", "[")):
                return resp.status, json.loads(text)
            return resp.status, text

    async def create_volume(self, name: str, labels: Mapping[str, str] | None = None) -> str:
        payload: dict[str, Any] = {"Name": name}
        if labels:
            payload["Labels"] = dict(labels)
        _, data = await self._request("POST", "/volumes/create", json_body=payload)
        return str((data or {}).get("Name") or name)

    async def remove_volume(self, name: str, force: bool = True) -> None:
        await self._request(
            "DELETE",
            f"/volumes/{urllib.parse.quote(name, safe='')}",
            params={"force": "1" if force else "0"},
            allow_404=True,
        )

    async def create_and_start_crawler(
        self,
        *,
        task_id: str,
        lease_id: str,
        crawl_id: str,
        crawler_image: str,
        image_allowlist: Sequence[str],
        crawl_config: Mapping[str, Any],
        args: Mapping[str, Any] | None,
        task_env: Mapping[str, Any] | None,
        volume_name: str,
        redis_store_url: str,
        gateway_host: str,
        access_key: str,
        secret_key: str,
        webhook_token: str,
        crawl_network: str,
        redis_dedupe_url: str | None = None,
        profile_key: str | None = None,
        cpu_limit: int | float | str | None = None,
        memory_limit: int | float | str | None = None,
    ) -> str:
        validated_image = validate_crawler_image(crawler_image, image_allowlist)
        safe_env = sanitize_task_env(task_env)
        cmd = validate_and_build_crawler_args(
            args,
            config_path="/crawls/crawl-config.json",
            redis_store_url=redis_store_url,
            redis_dedupe_url=redis_dedupe_url,
            profile_key=profile_key,
            store_path=safe_env.get("STORE_PATH"),
        )
        safe_env["HOME"] = "/crawls/home"
        safe_env["CRAWL_ID"] = crawl_id
        safe_env["STORE_ENDPOINT_URL"] = f"{gateway_host.rstrip('/')}/sd/"
        safe_env["STORE_ACCESS_KEY"] = access_key
        safe_env["STORE_SECRET_KEY"] = secret_key
        safe_env["WEBHOOK_URL"] = f"{gateway_host.rstrip('/')}/_hook/{webhook_token}"

        host_config: dict[str, Any] = {
            "NetworkMode": crawl_network,
            "SecurityOpt": ["no-new-privileges:true"],
            "Mounts": [
                {
                    "Type": "volume",
                    "Source": volume_name,
                    "Target": "/crawls",
                }
            ],
        }
        nano_cpus = parse_nano_cpus(cpu_limit)
        if nano_cpus:
            host_config["NanoCpus"] = nano_cpus
        mem_bytes = parse_memory_bytes(memory_limit)
        if mem_bytes:
            host_config["Memory"] = mem_bytes

        container_name = re.sub(r"[^A-Za-z0-9_.-]", "-", f"sd-crawler-{task_id}-{lease_id}")
        labels = {
            "sd.managed": "1",
            "sd.task_id": task_id,
            "sd.lease_id": lease_id,
            "sd.crawl_id": crawl_id,
        }
        body = {
            "Image": validated_image,
            "Cmd": cmd,
            "Env": [f"{k}={v}" for k, v in safe_env.items()],
            "Labels": labels,
            "HostConfig": host_config,
        }

        # A name can be reused between inspection and deletion. Only remove
        # a stopped container of this lease by its immutable Docker ID.
        previous = await self.inspect_container(container_name)
        if previous is not None:
            if previous.task_id != task_id or previous.lease_id != lease_id or previous.running:
                raise DockerError(409, "container name is already in use")
            await self.remove_container(previous.id, force=False)

        _, created = await self._request(
            "POST",
            "/containers/create",
            params={"name": container_name},
            json_body=body,
        )
        container_id = str(created["Id"])

        config_bytes = json.dumps(crawl_config, separators=(",", ":")).encode("utf-8")
        tar_data = build_tar_bytes("crawl-config.json", config_bytes)
        await self._request(
            "PUT",
            f"/containers/{container_id}/archive",
            params={"path": "/crawls"},
            raw_body=tar_data,
            headers={"Content-Type": "application/x-tar"},
        )

        await self._request("POST", f"/containers/{container_id}/start")
        return container_id

    async def inspect_container(self, container_id: str) -> ContainerInfo | None:
        status, data = await self._request(
            "GET",
            f"/containers/{urllib.parse.quote(container_id, safe='')}/json",
            allow_404=True,
        )
        if status == 404 or not data:
            return None
        state = data.get("State") or {}
        config = data.get("Config") or {}
        return ContainerInfo(
            id=str(data.get("Id") or container_id),
            name=str(data.get("Name") or "").lstrip("/"),
            status=str(state.get("Status") or "unknown"),
            running=bool(state.get("Running", False)),
            exit_code=state.get("ExitCode"),
            oom_killed=bool(state.get("OOMKilled", False)),
            labels=dict(config.get("Labels") or {}),
            finished_at=state.get("FinishedAt"),
        )

    async def stop_container(self, container_id: str, timeout: int = 30) -> None:
        await self._request(
            "POST",
            f"/containers/{urllib.parse.quote(container_id, safe='')}/stop",
            params={"t": str(timeout)},
            allow_404=True,
        )

    async def remove_container(self, container_id: str, force: bool = True) -> None:
        await self._request(
            "DELETE",
            f"/containers/{urllib.parse.quote(container_id, safe='')}",
            params={"force": "1" if force else "0"},
            allow_404=True,
        )

    async def list_sd_containers(self, all_containers: bool = True) -> list[ContainerInfo]:
        filters = json.dumps({"label": ["sd.managed=1"]})
        _, data = await self._request(
            "GET",
            "/containers/json",
            params={"all": "1" if all_containers else "0", "filters": filters},
        )
        results: list[ContainerInfo] = []
        for item in data or []:
            names = item.get("Names") or []
            name = str(names[0]).lstrip("/") if names else ""
            state_str = str(item.get("State") or "")
            results.append(
                ContainerInfo(
                    id=str(item.get("Id") or ""),
                    name=name,
                    status=state_str,
                    running=state_str.lower() == "running",
                    exit_code=None,
                    oom_killed=False,
                    labels=dict(item.get("Labels") or {}),
                )
            )
        return results

    async def list_images(self) -> list[str]:
        _, data = await self._request("GET", "/images/json")
        tags: list[str] = []
        for item in data or []:
            for tag in item.get("RepoTags") or []:
                if tag and tag != "<none>:<none>":
                    tags.append(str(tag))
        return sorted(set(tags))

    async def get_docker_version(self) -> str | None:
        try:
            _, data = await self._request("GET", "/version")
        except DockerError:
            return None
        if isinstance(data, dict):
            return str(data.get("Version") or "") or None
        return None
