"""Docker-mode dedupe with the real Compose stack, a local node and real crawls.

Crawls a small site twice, once more while the index is unreachable, replays the
results in a browser, checks single-site downloads and deletion protection.
Needs the same images as verify_compose_crawl.py, but no Internet access.
"""

import base64
import gzip
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

import requests
from verify_compose_crawl import (
    API,
    BASE,
    BASH,
    ROOT,
    UA,
    Stack,
    call,
    check,
    read_env,
    set_env,
    wait_for,
)

SITE = "sd-dedupe-site"
SITE_A, SITE_B = "http://a.dedupe.test/", "http://b.dedupe.test/"
CRAWLER = "webrecorder/browsertrix-crawler:latest"
PROFILES = ("--profile", "minio", "--profile", "local-node")
BLOCK = "location ~ ^/api/agent/tasks/[^/]+/dedupe$ { return 503; }"


def docker(*args, data: bytes | None = None, timeout=60) -> bytes:
    done = subprocess.run(
        ["docker", *args], input=data, capture_output=True, timeout=timeout
    )
    if done.returncode:
        raise RuntimeError(done.stderr.decode(errors="replace")[-2500:])
    return done.stdout


def noise_png(side: int = 256) -> bytes:
    """An image that cannot be compressed, about 200 KB."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    rows = b"".join(b"\0" + os.urandom(side * 3) for _ in range(side))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def page(title: str, *images: str) -> str:
    tags = "".join(f'<img src="{name}">' for name in images)
    return f"<!doctype html><title>{title}</title><h1>{title}</h1>{tags}"


class Site:
    """Two host names on the crawl network, served from one folder."""

    def __init__(self, folder: Path):
        self.root = folder / "site"
        self.root.mkdir()
        self.shared = noise_png()
        (self.root / "one.png").write_bytes(self.shared)
        (self.root / "two.png").write_bytes(noise_png())
        (self.root / "copy.png").write_bytes(self.shared)
        self.write("first")
        conf = "".join(
            f"server {{ listen 80; server_name {host}; root /site; index {index}; }}\n"
            for host, index in (
                ("a.dedupe.test", "a.html"),
                ("b.dedupe.test", "b.html"),
            )
        )
        self.conf = folder / "site.conf"
        self.conf.write_text(conf, encoding="utf-8", newline="\n")

    def write(self, version: str):
        # Host A changes between crawls. Host B shows the same image elsewhere.
        (self.root / "a.html").write_text(
            page(f"A {version}", "one.png", "two.png"), encoding="utf-8"
        )
        (self.root / "b.html").write_text(page("B", "copy.png"), encoding="utf-8")

    def start(self):
        docker(
            *("create", "--name", SITE, "--network", "sd-crawl"),
            *("--network-alias", "a.dedupe.test", "--network-alias", "b.dedupe.test"),
            "nginx:stable-alpine",
        )
        docker("cp", str(self.conf), f"{SITE}:/etc/nginx/conf.d/default.conf")
        self.publish()
        docker("start", SITE)

    def publish(self):
        docker("cp", str(self.root), f"{SITE}:/")


def replay(archives: dict[str, bytes], url: str, ts: str, title: str, images: int):
    script = Path(__file__).with_name("dedupe_replay.cjs").read_text(encoding="utf-8")
    data = {
        "names": list(archives),
        "archives": [base64.b64encode(raw).decode() for raw in archives.values()],
        "page": url,
        "ts": ts,
        "title": title,
        "images": images,
    }
    docker(
        *("run", "--rm", "-i", "--network", "none", "--entrypoint", "node", CRAWLER),
        *("-e", script),
        data=json.dumps(data).encode(),
        timeout=90,
    )


def rows(archive: bytes) -> list[dict]:
    found = []
    with zipfile.ZipFile(io.BytesIO(archive)) as wacz:
        for name in wacz.namelist():
            if not name.endswith((".cdx.gz", ".cdxj")):
                continue
            raw = wacz.read(name)
            text = gzip.decompress(raw) if name.endswith(".gz") else raw
            for line in text.decode().splitlines():
                _, ts, entry = line.split(" ", 2)
                found.append({**json.loads(entry), "ts": ts})
    return found


def download(resource: dict) -> bytes:
    url = resource["path"]
    url = url if url.startswith("http") else BASE + url
    body = requests.get(url, headers={"User-Agent": UA}, timeout=60).content
    assert len(body) == resource["size"]
    return body


def run(stack: Stack, site: Site):
    subprocess.run([BASH, "scripts/gen-env.sh"], cwd=stack.dir, check=True)
    env = read_env(stack.env)
    set_env(
        stack.env,
        SD_HTTP_PORT=BASE.rsplit(":", 1)[1],
        APP_ORIGIN=BASE,
        MINIO_API_PORT=19010,
        MINIO_CONSOLE_PORT=19011,
        LOCAL_MINIO_HOST="minio:9000",
        SD_SSRF_ALLOWLIST="minio",
        SD_AGENT_ALLOW_INSECURE=1,
        # Through nginx, so that single paths can be made to fail
        SD_LOCAL_NODE_MAIN_URL="http://frontend",
        SD_INIT_STORAGE_NAME="local-minio",
        SD_INIT_STORAGE_ENDPOINT="http://minio:9000/",
        SD_INIT_STORAGE_BUCKET="btrix-data",
        SD_INIT_STORAGE_ACCESS_KEY=env["MINIO_ROOT_USER"],
        SD_INIT_STORAGE_SECRET_KEY=env["MINIO_ROOT_PASSWORD"],
        SD_INIT_STORAGE_PROVIDER="MinIO",
        SD_INIT_STORAGE_ACCESS_ENDPOINT_URL="/data/",
    )
    stack.compose("--profile", "minio", "up", "-d", "--no-build")

    session = requests.Session()
    session.trust_env = False
    session.headers["User-Agent"] = UA

    def login():
        form = {"username": env["SUPERUSER_EMAIL"], "grant_type": "password"}
        form["password"] = env["SUPERUSER_PASSWORD"]
        try:
            resp = session.post(API + "/auth/jwt/login", data=form, timeout=5)
        except requests.RequestException:
            return None
        return resp.json().get("access_token") if resp.ok else None

    token = wait_for(login, "installed", 60)
    session.headers["Authorization"] = "Bearer " + token
    org = call(session, "GET", "/orgs")["items"][0]
    oid = org["id"]
    check(org["featureFlags"]["dedupeEnabled"], "dedupe is offered to organizations")
    node = call(session, "POST", "/sd/nodes", 200, json={"name": "local"})
    set_env(stack.env, SD_LOCAL_NODE_REGISTRATION_CODE=node["registrationCode"])
    stack.compose(*PROFILES, "up", "-d", "--no-build", timeout=600)
    site.start()

    def node_online():
        try:
            resp = session.get(API + "/sd/nodes", timeout=10)
        except requests.RequestException:
            return False
        return resp.ok and any(n["online"] for n in resp.json())

    wait_for(node_online, "node online", 90)

    coll_id = call(
        session,
        "POST",
        f"/orgs/{oid}/collections",
        json={"name": "Dedupe check", "access": "public"},
    )["id"]
    coll_path = f"/orgs/{oid}/collections/{coll_id}"
    config = {
        "runNow": False,
        "name": "Dedupe check",
        "dedupeCollId": coll_id,
        "config": {
            "seeds": [{"url": SITE_A}, {"url": SITE_B}],
            "scopeType": "page",
            "limit": 2,
        },
    }
    cid = call(session, "POST", f"/orgs/{oid}/crawlconfigs/", json=config)["id"]

    def item(crawl_id, dependencies=False):
        query = "?withDependencies=1" if dependencies else ""
        return call(session, "GET", f"/orgs/{oid}/crawls/{crawl_id}/replay.json{query}")

    def crawl(label):
        crawl_id = call(session, "POST", f"/orgs/{oid}/crawlconfigs/{cid}/run")[
            "started"
        ]

        def done():
            current = item(crawl_id)
            return current if current.get("finished") else None

        result = wait_for(done, f"{label}: finished", 150)
        check(result["state"] == "complete", f"{label}: {result['state']}")
        return result

    def index(count):
        def ready():
            coll = call(session, "GET", coll_path)
            stats = coll.get("indexStats") or {}
            if coll["indexState"] == "ready" and stats.get("totalCrawls") == count:
                return stats
            return None

        return wait_for(ready, f"index holds {count} archives", 60)

    first = crawl("first crawl")
    stats = index(1)
    check(stats["uniqueHashes"] >= 2, f"index filled {stats}")
    check(not first["requiresCrawls"], "the first archive needs no other")

    site.write("second")
    site.publish()
    second = crawl("second crawl")
    stats = index(2)
    saved = 1 - second["fileSize"] / first["fileSize"]
    check(
        saved > 0.6, f"{first['fileSize']} -> {second['fileSize']} ({saved:.0%} less)"
    )
    check(second["requiresCrawls"] == [first["id"]], "dependency recorded")
    check(item(first["id"])["requiredByCrawls"] == [second["id"]], "and the reverse")
    second = item(second["id"])
    check(second["dedupeStats"]["conservedSize"] > 350_000, str(second["dedupeStats"]))
    check(stats["conservedSize"] >= second["dedupeStats"]["conservedSize"], str(stats))

    both = item(second["id"], True)["resources"]
    archives = {resource["name"]: download(resource) for resource in both}
    check(len(archives) == 2, "replay gets the archive it depends on")
    own = archives[second["resources"][0]["name"]]
    entry = next(row for row in rows(own) if row["url"] == SITE_A)
    check(entry["mime"] == "text/html", "the changed page was stored again")
    images = [row for row in rows(own) if row["url"].endswith(".png")]
    check(
        len(images) == 3 and all(row["mime"] == "warc/revisit" for row in images),
        "the images were not",
    )
    replay(archives, SITE_A, entry["ts"], "A second", 2)
    check(True, "second archive replays with both images")

    call(session, "POST", coll_path + "/dedupeIndex/purge")
    time.sleep(1)
    check(index(2) == stats, "a rebuilt index has the same numbers")

    visitor = requests.Session()
    visitor.trust_env = False
    visitor.headers["User-Agent"] = UA
    slug = call(session, "GET", coll_path)["slug"]
    for url, title, count in ((SITE_A, "A second", 2), (SITE_B, "B", 1)):
        host = url.split("/")[2]
        reply = visitor.get(
            f"{API}/public/orgs/{org['slug']}/collections/{slug}/download-site",
            params={"host": host},
            timeout=60,
        )
        check(reply.status_code == 200, f"site download {host} {reply.text[:80]!r}")
        lines = rows(reply.content)
        latest = max(row["ts"] for row in lines if row["url"] == url)
        replay({"site.wacz": reply.content}, url, latest, title, count)
        check(True, f"{host} replays from its single file")

    template = stack.dir.parent.parent / "frontend/frontend.docker.conf.template"
    original = template.read_text(encoding="utf-8")
    anchor = "    merge_slashes off;\n"
    assert original.count(anchor) == 1
    template.write_text(
        original.replace(anchor, f"{anchor}    {BLOCK}\n"),
        encoding="utf-8",
        newline="\n",
    )
    stack.compose("restart", "frontend")
    wait_for(node_online, "nginx restarted with the index blocked", 60)
    blocked = visitor.post(f"{API}/agent/tasks/x/dedupe", timeout=10).status_code
    check(blocked == 503, "index requests fail")
    third = crawl("crawl without the index")
    index(3)
    third = item(third["id"])
    check(not third["requiresCrawls"], "stored without references to other archives")
    check(third["fileSize"] > 0.9 * first["fileSize"], "and complete")

    def delete(*ids, expected=200):
        return call(
            session,
            "POST",
            f"/orgs/{oid}/all-crawls/delete",
            expected,
            json={"crawl_ids": list(ids)},
        )

    refused = delete(first["id"], expected=400)
    check(refused["detail"] == "archived_item_required_by_others", "deletion refused")
    check(item(first["id"])["resources"], "the needed archive is untouched")
    delete(second["id"])
    check(not item(first["id"])["requiredByCrawls"], "no longer needed")
    delete(first["id"])
    index(1)
    left = docker(
        *("ps", "-aq", "--filter", "network=sd-crawl"),
        *("--filter", f"ancestor={CRAWLER}"),
    )
    check(not left.strip(), "crawler containers removed")


def main():
    others = docker(
        *("network", "ls", "-q", "--filter", "name=^sd-crawl$"),
    )
    if others:
        used = docker(
            *("network", "inspect", "sd-crawl", "-f"),
            "{{range .Containers}}{{.Name}} {{end}}",
        ).split()
        check(not used, f"no other install is using sd-crawl {used}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        stack = Stack(Path(tmp))
        try:
            run(stack, Site(Path(tmp)))
        except BaseException:
            for service in ("backend", "worker", "sd-agent"):
                logs = stack.compose(
                    *(*PROFILES, "logs", "--tail=60", "--no-color", service),
                    check_rc=False,
                )
                print(logs[-9000:], file=sys.stderr)  # noqa: T201
            raise
        finally:
            subprocess.run(["docker", "rm", "-f", SITE], capture_output=True)
            stack.compose(*PROFILES, "down", "-v", "--remove-orphans", check_rc=False)
    print("Dedupe crawl checks passed")  # noqa: T201


if __name__ == "__main__":
    main()
