"""Install the real Compose stack with a local node, crawl a page and check replay.

Follows deploy/docker/README.md: gen-env.sh, built-in MinIO, register a node, start
the local-node profile. Then backs up, deletes the database, restores it and replays. Uses its own Compose project, ports and a temporary copy of
the project directory, and removes its containers and volumes at the end.

Build stardream-{backend,frontend,agent}:latest first. Needs Internet access.
"""

import base64
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "sd-compose-crawl"
PORT = 18082
BASE = f"http://127.0.0.1:{PORT}"
API = BASE + "/api"
UA = "Star Dream AI support@xmyun.org"
SEED = os.environ.get("SD_TEST_SEED", "https://example.com/")
BASH = os.environ.get("SD_TEST_BASH", "bash")
CONTROL_PLANE = ("mongo", "backend", "worker", "frontend")
MEMORY_LIMIT = 2.5 * 1024**3
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9"
    "awAAAABJRU5ErkJggg=="
)


def check(cond, msg):
    print(("OK   " if cond else "FAIL ") + msg, flush=True)  # noqa: T201
    if not cond:
        raise AssertionError(msg)


def set_env(path: Path, **values):
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.split("=", 1)[0] not in values
    ]
    lines += [f"{key}={value}" for key, value in values.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def read_env(path: Path) -> dict[str, str]:
    return dict(
        line.split("=", 1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )


class Stack:
    def __init__(self, tmp: Path):
        # the same layout, so relative paths in the Compose file resolve
        self.dir = tmp / "deploy" / "docker"
        shutil.copytree(
            ROOT / "deploy/docker", self.dir, ignore=shutil.ignore_patterns(".env")
        )
        (tmp / "frontend").mkdir()
        shutil.copy(ROOT / "frontend/frontend.docker.conf.template", tmp / "frontend")
        self.env = self.dir / ".env"

    def compose(self, *args, timeout=300, check_rc=True):
        proc = subprocess.run(
            ["docker", "compose", "-p", PROJECT, *args],
            cwd=self.dir,
            capture_output=True,
            timeout=timeout,
        )
        if check_rc and proc.returncode:
            raise RuntimeError(proc.stderr.decode(errors="replace")[-1500:])
        return proc.stdout.decode(errors="replace")

    def memory(self) -> float:
        ids = self.compose("ps", "-q", *CONTROL_PLANE).split()
        raw = subprocess.check_output(
            ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", *ids],
            text=True,
        )
        units = {"KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
        used = [line.split("/")[0].strip() for line in raw.splitlines()]
        return sum(float(value[:-3]) * units[value[-3:]] for value in used)


def wait_for(probe, label, timeout, interval=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := probe():
            check(True, label)
            return value
        time.sleep(interval)
    check(False, label)


def call(session, method, path, expected=200, **kwargs):
    resp = session.request(method, API + path, timeout=30, **kwargs)
    if resp.status_code != expected:
        raise AssertionError(f"{method} {path}: {resp.status_code} {resp.text[:300]}")
    return resp.json() if resp.content else None


def lose_and_restore_database(stack: Stack):
    """docs/ops/sd-upgrade: stop writers, back up, lose Mongo, restore, start."""
    backup = stack.dir.parent / "backup"
    writers = ("sd-agent", "worker", "backend", "frontend")
    profiles = ("--profile", "minio", "--profile", "local-node")

    def script(name, folder):
        context = subprocess.check_output(["docker", "context", "show"], text=True)
        mongo = stack.compose("ps", "-q", "mongo").strip()
        subprocess.run(
            [BASH, f"scripts/{name}", folder.as_posix(), "browsertrixcloud"]
            + ["docker", context.strip(), mongo],
            cwd=ROOT,
            check=True,
            timeout=120,
        )

    stack.compose(*profiles, "stop", *writers)
    script("sd-backup.sh", backup)
    # migrate is a finished container, and it is recreated below
    stack.compose(*profiles, "rm", "-sfv", "mongo", "migrate")
    subprocess.run(
        ["docker", "volume", "rm", f"{PROJECT}_sd_mongo_data"],
        check=True,
        capture_output=True,
    )
    check(True, "database volume removed")
    stack.compose("up", "-d", "--no-build", "--wait", "mongo")
    script("sd-restore.sh", backup)
    stack.compose(*profiles, "up", "-d", "--no-build", timeout=600)
    check(True, "restored into an empty database and restarted")


def check_archive(crawl):
    """Download every WACZ like a visitor and compare it with the record."""
    pages = b""
    records = b""
    for resource in crawl["resources"]:
        url = resource["path"]
        url = url if url.startswith("http") else BASE + url
        # visitors fetch archives without credentials and with range requests
        part = requests.get(
            url, headers={"Range": "bytes=0-3", "User-Agent": UA}, timeout=30
        )
        check(
            part.status_code == 206 and part.content == b"PK\x03\x04",
            "signed URL serves ranges through nginx",
        )
        body = requests.get(url, headers={"User-Agent": UA}, timeout=60).content
        check(
            len(body) == resource["size"]
            and hashlib.sha256(body).hexdigest() == resource["hash"].split(":")[-1],
            "archive bytes match the recorded SHA-256",
        )
        with zipfile.ZipFile(io.BytesIO(body)) as wacz:
            pages += wacz.read("pages/pages.jsonl")
            for name in wacz.namelist():
                if name.startswith("indexes/") and not name.endswith(".idx"):
                    index = wacz.read(name)
                    records += gzip.decompress(index) if name.endswith("gz") else index
    check(SEED.encode() in pages, "seed page is in the archive")
    for kind in ("thumbnail", "text"):
        check(
            f"urn:{kind}:{SEED}".encode() in records, f"page {kind} is in the archive"
        )


def check_visitor_files(session, visitor, oid, coll_id):
    """The backend reads these files itself, through the internal address."""
    call(
        session,
        "PUT",
        f"/orgs/{oid}/collections/{coll_id}/thumbnail",
        params={"filename": "cover.png"},
        data=PNG,
    )
    call(
        session,
        "PUT",
        f"/orgs/{oid}/collections/{coll_id}/thumbnail",
        400,
        params={"filename": "cover.png"},
        data=b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    )
    card = visitor.get(API + "/sd/public/portal", timeout=10).json()
    card = next(c for c in card["recentCollections"] if c["id"] == coll_id)
    base = f"{API}/public/orgs/{card['orgSlug']}/collections/{card['slug']}"
    cover = visitor.get(base + "/thumbnail", timeout=20)
    check(card["hasThumbnail"] and cover.content == PNG, "visitors get the cover image")
    host = SEED.split("/")[2]
    for path in ("/download", f"/download-site?host={host}"):
        body = visitor.get(base + path, timeout=60).content
        with zipfile.ZipFile(io.BytesIO(body)) as wacz:
            check(
                wacz.testzip() is None and len(wacz.namelist()) > 0,
                f"visitors download a complete archive: {path}",
            )


def run(stack: Stack):
    subprocess.run([BASH, "scripts/gen-env.sh"], cwd=stack.dir, check=True)
    env = read_env(stack.env)
    set_env(
        stack.env,
        SD_HTTP_PORT=PORT,
        APP_ORIGIN=BASE,
        MINIO_API_PORT=19010,
        MINIO_CONSOLE_PORT=19011,
        LOCAL_MINIO_HOST="minio:9000",
        SD_SSRF_ALLOWLIST="minio",
        SD_AGENT_ALLOW_INSECURE=1,
        SD_INIT_STORAGE_NAME="local-minio",
        SD_INIT_STORAGE_ENDPOINT="http://minio:9000/",
        SD_INIT_STORAGE_BUCKET="btrix-data",
        SD_INIT_STORAGE_ACCESS_KEY=env["MINIO_ROOT_USER"],
        SD_INIT_STORAGE_SECRET_KEY=env["MINIO_ROOT_PASSWORD"],
        SD_INIT_STORAGE_PROVIDER="MinIO",
        SD_INIT_STORAGE_ACCESS_ENDPOINT_URL="/data/",
    )
    stack.compose("--profile", "minio", "up", "-d", "--no-build")
    check(True, "fresh install started")

    session = requests.Session()
    session.trust_env = False
    session.headers["User-Agent"] = UA

    def login():
        try:
            resp = session.post(
                API + "/auth/jwt/login",
                data={
                    "username": env["SUPERUSER_EMAIL"],
                    "password": env["SUPERUSER_PASSWORD"],
                    "grant_type": "password",
                },
                timeout=5,
            )
        except requests.RequestException:
            return None
        return resp.json().get("access_token") if resp.ok else None

    token = wait_for(login, "superuser login through nginx", 60)
    session.headers["Authorization"] = "Bearer " + token
    oid = call(session, "GET", "/orgs")["items"][0]["id"]
    storages = call(session, "GET", "/sd/storages")
    check([s["name"] for s in storages] == ["local-minio"], "first bucket bootstrapped")
    check(env["MINIO_ROOT_PASSWORD"] not in json.dumps(storages), "no secret returned")

    node = call(session, "POST", "/sd/nodes", 200, json={"name": "local"})
    set_env(stack.env, SD_LOCAL_NODE_REGISTRATION_CODE=node["registrationCode"])
    stack.compose(
        *("--profile", "minio", "--profile", "local-node"),
        *("up", "-d", "--no-build"),
        timeout=600,
    )

    def node_online():
        # the new .env also restarts the backend, so allow a moment of 502
        resp = session.get(API + "/sd/nodes", timeout=10)
        return resp.ok and any(n["online"] for n in resp.json())

    wait_for(node_online, "local node online after the backend restart", 90)

    config = {
        "runNow": True,
        "name": "Compose crawl check",
        "config": {"seeds": [{"url": SEED}], "scopeType": "page", "limit": 1},
    }
    crawl_id = call(session, "POST", f"/orgs/{oid}/crawlconfigs/", json=config)[
        "run_now_job"
    ]
    path = f"/orgs/{oid}/crawls/{crawl_id}"
    seen = set()
    peak = 0.0

    def finished():
        nonlocal peak
        crawl = call(session, "GET", path + "/replay.json")
        if crawl["state"] not in seen:
            seen.add(crawl["state"])
            print("     state:", crawl["state"], flush=True)  # noqa: T201
        peak = max(peak, stack.memory())
        return crawl if crawl.get("finished") else None

    crawl = wait_for(finished, "crawl finished", 240)
    check(crawl["state"] == "complete", f"crawl state {crawl['state']}")
    check(crawl["sdExecutor"] == "agent", "crawled by the local node")
    check(len(crawl["resources"]) >= 1, "archive recorded")

    check_archive(crawl)

    coll = call(
        session,
        "POST",
        f"/orgs/{oid}/collections",
        json={"name": "Compose check", "crawlIds": [crawl_id], "access": "public"},
    )
    visitor = requests.Session()
    visitor.trust_env = False
    visitor.headers["User-Agent"] = UA

    def captured():
        resp = visitor.get(
            API + "/sd/public/captures", params={"url": SEED}, timeout=10
        )
        return resp.ok and resp.json()["items"]

    wait_for(captured, "visitors find the page by URL", 120, 5)
    check_visitor_files(session, visitor, oid, coll["id"])
    call(
        session,
        "PATCH",
        f"/orgs/{oid}/collections/{coll['id']}",
        json={"access": "private"},
    )
    check(not captured(), "a private collection disappears immediately")

    leftovers = subprocess.check_output(
        ["docker", "ps", "-aq", "--filter", "network=sd-crawl"]
        + ["--filter", "ancestor=webrecorder/browsertrix-crawler:latest"],
        text=True,
    ).split()
    check(not leftovers, "crawler container removed")
    check(peak <= MEMORY_LIMIT, f"control plane peak {peak / 1024**2:.0f} MiB")

    before = {
        "orgs": call(session, "GET", "/orgs")["total"],
        "crawls": call(session, "GET", f"/orgs/{oid}/all-crawls")["total"],
        "storages": len(call(session, "GET", "/sd/storages")),
        "nodes": [n["id"] for n in call(session, "GET", "/sd/nodes")],
    }
    lose_and_restore_database(stack)
    session.headers["Authorization"] = "Bearer " + wait_for(
        login, "login works after the restore", 60
    )
    after = {
        "orgs": call(session, "GET", "/orgs")["total"],
        "crawls": call(session, "GET", f"/orgs/{oid}/all-crawls")["total"],
        "storages": len(call(session, "GET", "/sd/storages")),
        "nodes": [n["id"] for n in call(session, "GET", "/sd/nodes")],
    }
    check(after == before, f"restored records match: {after}")
    check_archive(call(session, "GET", path + "/replay.json"))
    wait_for(node_online, "node reconnects with its old token", 90)


def main():
    # Installs on one machine share the crawl network and the gateway's name, so
    # crawls would upload to the wrong one.
    others = subprocess.run(
        ["docker", "network", "inspect", "sd-crawl"]
        + ["-f", "{{range .Containers}}{{.Name}} {{end}}"],
        capture_output=True,
        text=True,
    ).stdout.split()
    check(not others, f"no other install is using sd-crawl {others}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        stack = Stack(Path(tmp))
        profiles = ("--profile", "minio", "--profile", "local-node")
        try:
            run(stack)
        except BaseException:
            # One service at a time, so a busy backend cannot push out the others
            for service in ("backend", "worker", "sd-agent", "minio"):
                logs = stack.compose(
                    *(*profiles, "logs", "--tail=60", "--no-color", service),
                    check_rc=False,
                )
                print(logs[-9000:], file=sys.stderr)  # noqa: T201
            raise
        finally:
            stack.compose(*profiles, "down", "-v", "--remove-orphans", check_rc=False)
    print("Compose crawl checks passed")  # noqa: T201


if __name__ == "__main__":
    main()
