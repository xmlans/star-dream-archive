"""Isolated Docker Compose E2E & headless browser verification for Media (R3).

Spins up a disposable Compose stack (`-p sd-e2e-18081`) bound strictly to
127.0.0.1:18081:80 using locally cached images and workspace overlays. Never
touches 127.0.0.1:18080, sd-portal-preview-*, archiveteam-warrior,
deploy/docker/.env, or sd-test-mongo / sd-test-minio.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "sd-e2e-18081"
HOST_PORT = 18081
BASE_URL = f"http://127.0.0.1:{HOST_PORT}"
UA = "Star Dream AI support@xmyun.org"

MONGO_IMAGE = "mongo:7.0"
MINIO_IMAGE = "webrecorder/minio:RELEASE.2022-10-24T18-35-07Z"
BACKEND_IMAGE = "stardream-backend:sdtest"
# The images above with the current code. Mounting thousands of files is slow.
BACKEND_TEST = "stardream-backend:e2e"
FRONTEND_TEST = "stardream-frontend:e2e"
FRONTEND_IMAGE = "webrecorder/browsertrix-frontend:latest"
CRAWLER_IMAGE = "webrecorder/browsertrix-crawler:latest"

# Valid minimal 0.55s silent CBR MP3 (8821 B, ID3v2 + MPEG-1 L3, zlib-compressed)
# and M4B (923 B, ftypM4B) verified to reach HAVE_ENOUGH_DATA in Chromium.
MINIMAL_MP3_ZLIB_B64 = (
    "eNrt0b0Jg1AUhuFPtHaG4ACiKAFLwVsIplIHsHEEa0cImcFBLO5Wt/CnkqSP1fs2hwOnOk9dZYHO"
    "oq5tzTFDyW+GaXymcRGnSaKrzb2t/FXeciwPKZ+loClfJjsPe/ru/s9s7mOLXyAgEEIIIYQQQggh"
    "hBBCCCGECCGEEEIIIYQQQgghhBBCiBBCCCGE6A/t3yc7qA=="
)
MINIMAL_M4B_B64 = (
    "AAAAHGZ0eXBNNEIgAAACAE00QiBpc28ybXA0MQAAAAhmcmVlAAAAQW1kYXTeAgBMYXZjNjEuMjEu"
    "MTAwAAIwQA4BGCAHARggBwEYIAcBGCAHARggBwEYIAcBGCAHARggBwEYIAcAAAM2bW9vdgAAAGxt"
    "dmhkAAAAAAAAAAAAAAAAAAAD6AAAAMgAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAB"
    "AAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAmF0cmFrAAAA"
    "XHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAAMgAAAAAAAAAAAAAAAEBAAAAAAEAAAAAAAAAAAAA"
    "AAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEA"
    "AADIAAAEAAABAAAAAAHZbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAACsRAAAJnRVxAAAAAAALWhk"
    "bHIAAAAAAAAAAHNvdW4AAAAAAAAAAAAAAABTb3VuZEhhbmRsZXIAAAABhG1pbmYAAAAQc21oZAAA"
    "AAAAAAAAAAAAJGRpbmYAAAAcZHJlZgAAAAAAAAABAAAADHVybCAAAAABAAABSHN0YmwAAAB+c3Rz"
    "ZAAAAAAAAAABAAAAbm1wNGEAAAAAAAAAAQAAAAAAAAAAAAEAEAAAAACsRAAAAAAANmVzZHMAAAAA"
    "A4CAgCUAAQAEgICAF0AVAAAAAAB9AAAAB/oFgICABRIIVuUABoCAgAECAAAAFGJ0cnQAAAAAAAB9"
    "AAAAB/oAAAAgc3R0cwAAAAAAAAACAAAACQAABAAAAAABAAACdAAAABxzdHNjAAAAAAAAAAEAAAAB"
    "AAAACgAAAAEAAAA8c3RzegAAAAAAAAAAAAAACgAAABUAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAA"
    "EAAAABAAAAAQAAAAUc3RjbwAAAAAAAAABAAAALAAAABpzZ3BkAQAAAHJvbGwAAAACAAAAAf//AAAA"
    "HHNiZ3AAAAAAcm9sbAAAAAEAAAAKAAAAAQAAAGF1ZHRhAAAAWW1ldGEAAAAAAAAAIWhkbHIAAAAA"
    "AAAAAAG1kaXJhcHBsAAAAAAAAAAAAAAAALGlsc3QAAAAkqXRvbwAAABxkYXRhAAAAAQAAAABMYXZm"
    "NjEuOS4xMDA="
)


def make_pdf(label: str) -> bytes:
    body = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n"
        + f"% {label} ".encode("ascii")
        + b"X" * 160
        + b"\n%%EOF\n"
    )
    return body


def make_epub(title: str, edition: str) -> bytes:
    """Three chapters. The first one tries what a hostile book would try."""
    attack = (
        "<script>top.pwned = window.pwned = 1</script>"
        '<img src="missing.png" alt="" onerror="top.pwned = 1"/>'
        '<img src="http://evil.test/pixel.png" alt=""/>'
        '<p><a id="bad" href="javascript:top.pwned=1">Bad link</a> '
        '<a href="http://evil.test/" target="_top">Elsewhere</a></p>'
    )
    parts = {
        "one": ("Chapter 1", f"<p>{edition}</p>{attack}"),
        "two": ("Chapter 2", "<p>Second part</p>"),
        "three": ("Chapter 3", "<p>Third part</p>"),
    }
    line = "The harbour lights went out one after another. Nobody said a word. "
    prose = f"<p>{line * 8}</p>" * 8
    head = '<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/xhtml"'
    files = {
        "META-INF/container.xml": '<?xml version="1.0"?><container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>',
        "OEBPS/book.css": "p { color: #000; text-indent: 1em }",
        "OEBPS/nav.xhtml": head + ' xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Contents</title></head><body><nav epub:type="toc"><ol>'
        + "".join(
            f'<li><a href="{name}.xhtml">{heading}</a></li>'
            for name, (heading, _) in parts.items()
        )
        + "</ol></nav></body></html>",
        "OEBPS/content.opf": '<?xml version="1.0"?><package '
        'xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:identifier id="id">e2e</dc:identifier><dc:title>{title}</dc:title>'
        "<dc:language>en</dc:language></metadata><manifest>"
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        '<item id="css" href="book.css" media-type="text/css"/>'
        + "".join(
            f'<item id="{name}" href="{name}.xhtml" media-type="application/xhtml+xml"/>'
            for name in parts
        )
        + "</manifest><spine>"
        + "".join(f'<itemref idref="{name}"/>' for name in parts)
        + "</spine></package>",
        **{
            f"OEBPS/{name}.xhtml": f"{head}><head><title>{heading}</title>"
            '<link rel="stylesheet" type="text/css" href="book.css"/></head>'
            f"<body><h1>{heading}</h1>{text}{prose}</body></html>"
            for name, (heading, text) in parts.items()
        },
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED
        )
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


def make_long_mp3() -> bytes:
    """About 20 minutes and 20 MB, so it needs more than one part."""
    short = zlib.decompress(base64.b64decode(MINIMAL_MP3_ZLIB_B64))
    start = 10 + sum((b & 0x7F) << (7 * (3 - i)) for i, b in enumerate(short[6:10]))
    assert short[start] == 0xFF
    # The first frame can hold the length of the short file
    second = short.index(short[start : start + 2], start + 100)
    return short[:start] + short[second:] * 2500


def check(cond: bool, msg: str) -> None:
    print(("OK   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        raise AssertionError(msg)


def docker(*args: str, input_bytes: bytes | None = None, timeout: int = 120) -> str:
    res = subprocess.run(
        ["docker", "--context", "desktop-linux", *args],
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        stderr = res.stderr.decode(errors="replace")[-2000:]
        stdout = res.stdout.decode(errors="replace")[-1000:]
        raise RuntimeError(
            f"docker {' '.join(args[:4])} failed ({res.returncode}):\n{stderr}\n{stdout}"
        )
    return res.stdout.decode(errors="replace")


def compose_cmd(compose_file: Path, env_file: Path, *args: str) -> list[str]:
    return [
        "compose",
        "-p",
        PROJECT,
        "-f",
        str(compose_file),
        "--env-file",
        str(env_file),
        *args,
    ]


def ensure_preflight() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        in_use = sock.connect_ex(("127.0.0.1", HOST_PORT)) == 0
    check(not in_use, f"127.0.0.1:{HOST_PORT} is free before stack start")
    check(
        (ROOT / "frontend/dist/index.html").is_file(),
        "frontend/dist/index.html built before E2E",
    )
    check(
        (ROOT / "backend/btrixcloud/sd/media_sync.py").is_file(),
        "backend/btrixcloud/sd/media_sync.py present before E2E",
    )
    for img in (MONGO_IMAGE, MINIO_IMAGE, BACKEND_IMAGE, FRONTEND_IMAGE, CRAWLER_IMAGE):
        docker("image", "inspect", img, timeout=15)
    check(True, "all required Docker images cached locally")


def build_test_images() -> None:
    for tag, base, source, target, clean in (
        (BACKEND_TEST, BACKEND_IMAGE, "backend/btrixcloud", "/app/btrixcloud", ""),
        (
            FRONTEND_TEST,
            FRONTEND_IMAGE,
            "frontend/dist",
            "/usr/share/nginx/html",
            "RUN find /usr/share/nginx/html -mindepth 1 -maxdepth 1 "
            "! -name docs ! -name docs-embed ! -name 50x.html -exec rm -rf {} +\n",
        ),
    ):
        docker(
            "build",
            "-q",
            "-t",
            tag,
            "-f",
            "-",
            str(ROOT / source),
            input_bytes=f"FROM {base}\n{clean}COPY . {target}\n".encode(),
            timeout=300,
        )
    check(True, "test images built from the current code")


def write_stack_files(tmp_dir: Path) -> tuple[Path, Path, dict[str, str]]:
    creds = {
        "MONGO_INITDB_ROOT_USERNAME": "e2e_mongo",
        "MONGO_INITDB_ROOT_PASSWORD": secrets.token_urlsafe(24),
        "SD_SECRETS_KEY": base64.b64encode(os.urandom(32)).decode("ascii"),
        "JWT_SECRET": secrets.token_urlsafe(32),
        "SUPERUSER_EMAIL": "e2e-admin@example.com",
        "SUPERUSER_PASSWORD": "E2e-Passw0rd-" + secrets.token_hex(6),
        "MINIO_ROOT_USER": "e2e_minio",
        "MINIO_ROOT_PASSWORD": secrets.token_urlsafe(24),
    }
    env_file = tmp_dir / ".env"
    env_lines = [
        "DEPLOY_MODE=docker",
        f"MONGO_INITDB_ROOT_USERNAME={creds['MONGO_INITDB_ROOT_USERNAME']}",
        f"MONGO_INITDB_ROOT_PASSWORD={creds['MONGO_INITDB_ROOT_PASSWORD']}",
        f"SD_SECRETS_KEY={creds['SD_SECRETS_KEY']}",
        f"JWT_SECRET={creds['JWT_SECRET']}",
        f"PASSWORD_SECRET={creds['JWT_SECRET']}",
        f"SUPERUSER_EMAIL={creds['SUPERUSER_EMAIL']}",
        f"SUPERUSER_PASSWORD={creds['SUPERUSER_PASSWORD']}",
        "DEFAULT_ORG=E2E Archive Org",
        "SD_SSRF_ALLOWLIST=minio-a,minio-b",
        f"MINIO_ROOT_USER={creds['MINIO_ROOT_USER']}",
        f"MINIO_ROOT_PASSWORD={creds['MINIO_ROOT_PASSWORD']}",
        "REGISTRATION_ENABLED=0",
        "BILLING_ENABLED=0",
        "RWP_BASE_URL=https://cdn.jsdelivr.net/npm/replaywebpage/",
    ]
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    fe_tpl = (ROOT / "frontend/frontend.docker.conf.template").resolve().as_posix()
    minio_init = (
        'mkdir -p "/data/btrix-data" /data/.minio.sys && '
        "if [ ! -f /data/.minio.sys/format.json ]; then "
        'echo \'{"version":"1","format":"fs","id":"btrix-data-fs","fs":{"version":"2"}}\' > /data/.minio.sys/format.json; fi && '
        "exec minio server /data --console-address :9001"
    )

    compose_yaml = f"""services:
  mongo:
    image: {MONGO_IMAGE}
    pull_policy: never
    command: ["mongod", "--wiredTigerCacheSizeGB", "0.25"]
    environment:
      MONGO_INITDB_ROOT_USERNAME: ${{MONGO_INITDB_ROOT_USERNAME}}
      MONGO_INITDB_ROOT_PASSWORD: ${{MONGO_INITDB_ROOT_PASSWORD}}
    volumes:
      - sd_e2e_mongo:/data/db
    networks:
      - sd-net
    mem_limit: 768m
    healthcheck:
      test: ["CMD", "mongosh", "--eval", "db.adminCommand('ping')", "--quiet"]
      interval: 5s
      timeout: 5s
      retries: 20
      start_period: 10s

  minio-a:
    image: {MINIO_IMAGE}
    pull_policy: never
    entrypoint: ["/bin/sh", "-c", {json.dumps(minio_init)}]
    environment:
      MINIO_ROOT_USER: ${{MINIO_ROOT_USER}}
      MINIO_ROOT_PASSWORD: ${{MINIO_ROOT_PASSWORD}}
    volumes:
      - sd_e2e_minio_a:/data
    networks:
      - sd-net
    mem_limit: 256m
    healthcheck:
      test: ["CMD", "curl", "-f", "http://127.0.0.1:9000/minio/health/live"]
      interval: 5s
      timeout: 5s
      retries: 15
      start_period: 5s

  minio-b:
    image: {MINIO_IMAGE}
    pull_policy: never
    entrypoint: ["/bin/sh", "-c", {json.dumps(minio_init)}]
    environment:
      MINIO_ROOT_USER: ${{MINIO_ROOT_USER}}
      MINIO_ROOT_PASSWORD: ${{MINIO_ROOT_PASSWORD}}
    volumes:
      - sd_e2e_minio_b:/data
    networks:
      - sd-net
    mem_limit: 256m
    healthcheck:
      test: ["CMD", "curl", "-f", "http://127.0.0.1:9000/minio/health/live"]
      interval: 5s
      timeout: 5s
      retries: 15
      start_period: 5s

  migrate:
    image: {BACKEND_TEST}
    pull_policy: never
    command: ["python", "-m", "btrixcloud.main_migrations"]
    env_file:
      - .env
    environment:
      DEPLOY_MODE: docker
      MONGO_HOST: mongo
    networks:
      - sd-net
    depends_on:
      mongo:
        condition: service_healthy
    restart: "no"

  backend:
    image: {BACKEND_TEST}
    pull_policy: never
    command: ["uvicorn", "btrixcloud.main:app_root", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
    env_file:
      - .env
    environment:
      DEPLOY_MODE: docker
      MONGO_HOST: mongo
    networks:
      - sd-net
    mem_limit: 512m
    depends_on:
      mongo:
        condition: service_healthy
      migrate:
        condition: service_completed_successfully
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthzStartup', timeout=5)"]
      interval: 5s
      timeout: 5s
      retries: 24
      start_period: 10s

  worker:
    image: {BACKEND_TEST}
    pull_policy: never
    command: ["python", "-m", "btrixcloud.main_worker"]
    env_file:
      - .env
    environment:
      DEPLOY_MODE: docker
      MONGO_HOST: mongo
      SD_WORKER_HEARTBEAT: /tmp/sd-worker-heartbeat
      SD_REPLICATION_RESCAN_SECONDS: "5"
    networks:
      - sd-net
    mem_limit: 512m
    depends_on:
      mongo:
        condition: service_healthy
      migrate:
        condition: service_completed_successfully
    healthcheck:
      test: ["CMD", "python", "-c", "import os,sys,time; sys.exit(0 if time.time() - os.path.getmtime('/tmp/sd-worker-heartbeat') < 180 else 1)"]
      interval: 10s
      timeout: 5s
      retries: 10
      start_period: 20s

  frontend:
    image: {FRONTEND_TEST}
    pull_policy: never
    environment:
      BACKEND_HOST: backend
      RWP_BASE_URL: https://cdn.jsdelivr.net/npm/replaywebpage/
      REGISTRATION_ENABLED: "0"
      BILLING_ENABLED: "0"
      DOCS_URL: ""
      SIGN_UP_URL: ""
      ROBOTS_DISALLOW: ""
      APP_ORIGIN: ""
      LOCAL_MINIO_HOST: ""
      NGINX_ENTRYPOINT_WORKER_PROCESSES_AUTOTUNE: "1"
    volumes:
      - {fe_tpl}:/etc/nginx/templates/frontend.conf.template:ro
    ports:
      - "127.0.0.1:{HOST_PORT}:80"
    networks:
      - sd-net
    mem_limit: 64m
    depends_on:
      backend:
        condition: service_healthy
    healthcheck:
      test: ["CMD-SHELL", "bash -c 'exec 3<>/dev/tcp/127.0.0.1/8880 && printf \\"GET /healthz HTTP/1.0\\\\r\\\\n\\\\r\\\\n\\" >&3 && head -n1 <&3 | grep -q \\" 200 \\"'"]
      interval: 5s
      timeout: 5s
      retries: 15
      start_period: 10s

networks:
  sd-net:
    driver: bridge

volumes:
  sd_e2e_mongo:
  sd_e2e_minio_a:
  sd_e2e_minio_b:
"""
    compose_file = tmp_dir / "docker-compose.yml"
    compose_file.write_text(compose_yaml, encoding="utf-8")
    return compose_file, env_file, creds


def wait_stack_ready(compose_file: Path, env_file: Path) -> None:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            r = requests.get(
                f"{BASE_URL}/api/settings", headers={"User-Agent": UA}, timeout=3
            )
            if r.status_code == 200:
                ps = docker(
                    *compose_cmd(compose_file, env_file, "ps", "--format", "json")
                )
                rows = [json.loads(line) for line in ps.splitlines() if line.strip()]
                healthy = {
                    row["Service"]: row.get("Health", "")
                    for row in rows
                    if row.get("Service")
                    in {"mongo", "minio-a", "minio-b", "backend", "frontend"}
                }
                if len(healthy) == 5 and all(v == "healthy" for v in healthy.values()):
                    check(True, "isolated stack services healthy on 127.0.0.1:18081")
                    return
        except Exception:
            pass
        time.sleep(2)
    raise TimeoutError("Timed out waiting for isolated stack readiness")


def parse_mem_mib(raw: str) -> float:
    used = raw.split("/", 1)[0].strip()
    m = re.fullmatch(r"([0-9.]+)\s*(B|KiB|MiB|GiB|kB|MB|GB)", used)
    if not m:
        raise ValueError(f"Unrecognized docker stats memory string: {raw!r}")
    val = float(m.group(1))
    unit = m.group(2)
    scale = {
        "B": 1 / (1024 * 1024),
        "KiB": 1 / 1024,
        "MiB": 1.0,
        "GiB": 1024.0,
        "kB": 1000 / (1024 * 1024),
        "MB": 1000 * 1000 / (1024 * 1024),
        "GB": 1000 * 1000 * 1000 / (1024 * 1024),
    }[unit]
    return val * scale


def check_control_plane_memory(compose_file: Path, env_file: Path) -> None:
    ps = docker(*compose_cmd(compose_file, env_file, "ps", "--format", "json"))
    rows = [json.loads(line) for line in ps.splitlines() if line.strip()]
    targets = {
        row["Name"]: row["Service"]
        for row in rows
        if row.get("Service") in {"mongo", "backend", "worker", "frontend"}
    }
    stats_out = docker(
        "stats",
        "--no-stream",
        "--format",
        "{{.Name}}\t{{.MemUsage}}",
        *targets.keys(),
        timeout=30,
    )
    total_mib = 0.0
    breakdown: list[str] = []
    for line in stats_out.splitlines():
        if not line.strip():
            continue
        name, mem = line.split("\t", 1)
        mib = parse_mem_mib(mem)
        total_mib += mib
        breakdown.append(f"{targets.get(name, name)}={mib:.1f}MiB")
    check(
        total_mib <= 2560.0,
        f"control-plane memory {total_mib:.1f} MiB <= 2560 MiB ({', '.join(breakdown)})",
    )


def login_api(session: requests.Session, email: str, password: str) -> str:
    r = session.post(
        f"{BASE_URL}/api/auth/jwt/login",
        data={"username": email, "password": password, "grant_type": "password"},
        timeout=30,
    )
    r.raise_for_status()
    session.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    orgs = session.get(f"{BASE_URL}/api/orgs", timeout=30).json()["items"]
    return next(o["id"] for o in orgs if o.get("default"))


def register_storages_and_replication(
    session: requests.Session, creds: dict[str, str]
) -> None:
    for name, role, endpoint in (
        ("minio-a", "pool", "http://minio-a:9000/"),
        ("minio-b", "replica", "http://minio-b:9000/"),
    ):
        r = session.post(
            f"{BASE_URL}/api/sd/storages",
            json={
                "name": name,
                "provider": "minio",
                "role": role,
                "endpointUrl": endpoint,
                "bucket": "btrix-data",
                "accessKey": creds["MINIO_ROOT_USER"],
                "secretKey": creds["MINIO_ROOT_PASSWORD"],
            },
            timeout=30,
        )
        check(r.status_code == 200, f"registered {name} ({role})")
        check(
            creds["MINIO_ROOT_PASSWORD"] not in r.text,
            f"{name} response redacts secrets",
        )

    r = session.put(
        f"{BASE_URL}/api/sd/settings",
        json={"storage": {"replicaCount": 1}},
        timeout=30,
    )
    check(
        r.status_code == 200 and r.json()["storage"]["replicaCount"] == 1,
        "replicaCount=1 set",
    )


def run_browser_e2e(
    compose_file: Path,
    env_file: Path,
    creds: dict[str, str],
    samples: dict[str, bytes],
    items_meta: dict[str, dict[str, Any]],
) -> dict[str, str]:
    frontend_cid = docker(
        *compose_cmd(compose_file, env_file, "ps", "-q", "frontend")
    ).strip()
    check(bool(frontend_cid), "resolved frontend container ID for browser container")
    script = Path(__file__).with_name("media_e2e_browser.cjs").as_posix()
    payload = {
        "baseUrl": "http://127.0.0.1",
        "email": creds["SUPERUSER_EMAIL"],
        "password": creds["SUPERUSER_PASSWORD"],
        "services": {
            "ebook": "https://books.example.test/",
            "audiobook": "https://audio.example.test/",
        },
        "samples": {
            "pdfB64": base64.b64encode(samples["pdf"]).decode("ascii"),
            "epubB64": base64.b64encode(samples["epub"]).decode("ascii"),
            "epubOldB64": base64.b64encode(
                make_epub("E2E Starlight Manual", "First edition")
            ).decode("ascii"),
            "mp3B64": base64.b64encode(samples["mp3"]).decode("ascii"),
            "m4bB64": base64.b64encode(samples["m4b"]).decode("ascii"),
        },
        "items": items_meta,
    }
    # A folder for screenshots, such as E:/shots
    shots = os.environ.get("SD_E2E_SHOTS")
    res = subprocess.run(
        [
            "docker",
            "--context",
            "desktop-linux",
            "run",
            "--rm",
            *(["-v", f"{shots}:/shots"] if shots else []),
            "-v",
            f"{script}:/e2e.cjs:ro",
            "-i",
            "--pull=never",
            "--network",
            f"container:{frontend_cid}",
            "--security-opt",
            "no-new-privileges:true",
            "--entrypoint",
            "node",
            CRAWLER_IMAGE,
            "/e2e.cjs",
        ],
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        timeout=180,
    )
    if res.returncode != 0:
        raise RuntimeError(
            "Browser E2E failed:\n"
            + res.stderr.decode(errors="replace")[-3000:]
            + "\n"
            + res.stdout.decode(errors="replace")[-1000:]
        )
    out = json.loads(res.stdout.decode("utf-8").strip().splitlines()[-1])
    check(out.get("ok") is True, "headless Chromium E2E checks passed")
    return out["ids"]


def verify_http_and_range(
    session: requests.Session,
    oid: str,
    ids: dict[str, str],
    samples: dict[str, bytes],
) -> None:
    # 1. Direct API upload + idempotency + fail-private
    extra_pdf = make_pdf("api-private-sample")
    r1 = session.post(
        f"{BASE_URL}/api/sd/media/{oid}/files?format=pdf",
        data=extra_pdf,
        headers={"Content-Type": "application/octet-stream"},
        timeout=30,
    )
    check(
        r1.status_code == 201 and r1.json()["existing"] is False,
        "API live PDF ingest 201",
    )
    extra_id = r1.json()["id"]
    r2 = session.post(
        f"{BASE_URL}/api/sd/media/{oid}/files?format=pdf",
        data=extra_pdf,
        headers={"Content-Type": "application/octet-stream"},
        timeout=30,
    )
    check(
        r2.status_code == 201
        and r2.json()["existing"] is True
        and r2.json()["id"] == extra_id,
        "API repeat upload idempotent",
    )

    with requests.Session() as anon:
        anon.trust_env = False
        anon.headers["User-Agent"] = UA

        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/media/{extra_id}/content", timeout=15
            ).status_code
            == 404,
            "unpublished API upload returns 404",
        )

        # 2. Full reads & download policy
        pdf_res = anon.get(
            f"{BASE_URL}/api/sd/public/media/{ids['pdf']}/content", timeout=15
        )
        check(
            pdf_res.status_code == 200 and pdf_res.content == samples["pdf"],
            "PDF content matches exact bytes",
        )

        epub_res = anon.get(
            f"{BASE_URL}/api/sd/public/media/{ids['epub']}/content", timeout=15
        )
        check(
            epub_res.status_code == 200 and epub_res.content == samples["epub"],
            "EPUB content matches exact bytes",
        )

        m4b_dl = anon.get(
            f"{BASE_URL}/api/sd/public/media/{ids['m4b']}/content?download=1",
            timeout=15,
        )
        check(
            m4b_dl.status_code == 403,
            "M4B with allowDownload=false rejects ?download=1 with 403",
        )

        # 3. HTTP Range playback (206 + 416) on MP3 and M4B
        for fmt, start, end in (("mp3", 0, 255), ("m4b", 100, 399)):
            raw = samples[fmt]
            rg = anon.get(
                f"{BASE_URL}/api/sd/public/media/{ids[fmt]}/content",
                headers={"Range": f"bytes={start}-{end}"},
                timeout=15,
            )
            check(
                rg.status_code == 206
                and rg.headers.get("Content-Range") == f"bytes {start}-{end}/{len(raw)}"
                and rg.content == raw[start : end + 1],
                f"{fmt.upper()} 206 Partial Content byte range {start}-{end}",
            )
            bad = anon.get(
                f"{BASE_URL}/api/sd/public/media/{ids[fmt]}/content",
                headers={"Range": f"bytes={len(raw) + 500}-"},
                timeout=15,
            )
            check(bad.status_code == 416, f"{fmt.upper()} invalid range returns 416")

        # 4. Cross-library search API
        sr = anon.get(f"{BASE_URL}/api/sd/public/library-search?q=E2E", timeout=15)
        check(sr.status_code == 200, "cross-library search 200")
        sdata = sr.json()
        check(
            sdata["ebook"]["total"] == 2
            and sdata["audiobook"]["total"] == 2
            and sdata["total"] >= 4,
            "cross-library search returns published ebooks & audiobooks only",
        )


def mongo_eval(
    compose_file: Path, env_file: Path, creds: dict[str, str], js: str
) -> Any:
    code = (
        f"db.getSiblingDB('admin').auth({json.dumps(creds['MONGO_INITDB_ROOT_USERNAME'])}, "
        f"{json.dumps(creds['MONGO_INITDB_ROOT_PASSWORD'])}); "
        "const d = db.getSiblingDB('browsertrixcloud'); "
        f"print(JSON.stringify({js}))"
    )
    out = docker(
        *compose_cmd(
            compose_file,
            env_file,
            "exec",
            "-T",
            "mongo",
            "mongosh",
            "--quiet",
            "--norc",
            "--eval",
            code,
        ),
        timeout=30,
    )
    return json.loads(out.strip().splitlines()[-1])


def verify_replica_fallback(
    compose_file: Path,
    env_file: Path,
    creds: dict[str, str],
    session: requests.Session,
    ids: dict[str, str],
    samples: dict[str, bytes],
) -> None:
    expected_files = len(ids) + 1  # 4 browser-uploaded + 1 API-uploaded
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        verified = mongo_eval(
            compose_file,
            env_file,
            creds,
            'd.sd_file_replicas.countDocuments({storageId:"minio-b",state:"verified",deleteAfter:null})',
        )
        if verified >= expected_files:
            break
        time.sleep(3)
    else:
        raise TimeoutError("Timed out waiting for sd-worker replication to minio-b")
    check(
        True, f"sd-worker replicated {expected_files} media files to minio-b (verified)"
    )

    # Stop minio-a and drive 3 health checks so backend marks minio-a failed
    docker(*compose_cmd(compose_file, env_file, "stop", "minio-a"), timeout=30)
    try:
        health = None
        for _ in range(3):
            hc = session.post(
                f"{BASE_URL}/api/sd/storages/minio-a/check-health", timeout=30
            )
            check(
                hc.status_code == 200, "health probe completed against stopped minio-a"
            )
            health = hc.json()["storage"]["health"]
        check(health == "failed", "minio-a marked failed after 3 failed health probes")

        with requests.Session() as anon:
            anon.trust_env = False
            anon.headers["User-Agent"] = UA
            pdf_res = anon.get(
                f"{BASE_URL}/api/sd/public/media/{ids['pdf']}/content", timeout=15
            )
            check(
                pdf_res.status_code == 200 and pdf_res.content == samples["pdf"],
                "PDF served from minio-b replica while minio-a stopped",
            )
            mp3_rg = anon.get(
                f"{BASE_URL}/api/sd/public/media/{ids['mp3']}/content",
                headers={"Range": "bytes=0-255"},
                timeout=15,
            )
            check(
                mp3_rg.status_code == 206 and mp3_rg.content == samples["mp3"][:256],
                "MP3 HTTP Range served from minio-b replica while minio-a stopped",
            )
            m4b_rg = anon.get(
                f"{BASE_URL}/api/sd/public/media/{ids['m4b']}/content",
                headers={"Range": "bytes=100-399"},
                timeout=15,
            )
            check(
                m4b_rg.status_code == 206 and m4b_rg.content == samples["m4b"][100:400],
                "M4B HTTP Range served from minio-b replica while minio-a stopped",
            )
    finally:
        docker(*compose_cmd(compose_file, env_file, "start", "minio-a"), timeout=30)
    # Wait for minio-a to become healthy again and restore health == "ok"
    deadline = time.monotonic() + 60
    recovered = False
    while time.monotonic() < deadline:
        hc = session.post(
            f"{BASE_URL}/api/sd/storages/minio-a/check-health", timeout=30
        )
        if hc.status_code == 200 and hc.json()["probe"]["ok"]:
            if hc.json()["storage"]["health"] == "ok":
                recovered = True
                break
        else:
            time.sleep(1)
    check(recovered, "minio-a recovered to health == ok")


def verify_withdrawal(
    compose_file: Path,
    env_file: Path,
    session: requests.Session,
    oid: str,
    ids: dict[str, str],
) -> None:
    snap_pdf = make_pdf("e2e-calibre-snapshot-book")
    setup_py = """
import base64, pathlib, sqlite3
root = pathlib.Path("/tmp/e2e_calibre_snap")
book_dir = root / "Author E2E" / "Snapshot Book (1)"
book_dir.mkdir(parents=True, exist_ok=True)
(book_dir / "snapshot-book.pdf").write_bytes(base64.b64decode(%(pdf_b64)r))
conn = sqlite3.connect(root / "metadata.db")
conn.executescript('''
  DROP TABLE IF EXISTS books_authors_link;
  DROP TABLE IF EXISTS data;
  DROP TABLE IF EXISTS authors;
  DROP TABLE IF EXISTS books;
  CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, path TEXT NOT NULL);
  CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
  CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, author INTEGER NOT NULL);
  CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT NOT NULL, name TEXT NOT NULL);
  INSERT INTO books VALUES (1, 'E2E Snapshot Withdrawal Book', 'Author E2E/Snapshot Book (1)');
  INSERT INTO authors VALUES (1, 'Sync Author');
  INSERT INTO books_authors_link VALUES (1, 1, 1);
  INSERT INTO data VALUES (1, 1, 'PDF', 'snapshot-book');
''')
conn.commit()
conn.close()
""" % {"pdf_b64": base64.b64encode(snap_pdf).decode("ascii")}
    docker(
        *compose_cmd(
            compose_file, env_file, "exec", "-T", "backend", "python", "-c", setup_py
        )
    )

    # Dry-run preflight
    dry_out = docker(
        *compose_cmd(
            compose_file,
            env_file,
            "exec",
            "-T",
            "backend",
            "python",
            "-m",
            "btrixcloud.sd.media_sync",
            "--org",
            oid,
            "--kind",
            "calibre",
            "--source",
            "/tmp/e2e_calibre_snap",
            "--source-id",
            "e2e-calibre",
            "--dry-run",
            "--json",
        )
    )
    dry_report = json.loads(dry_out.strip().splitlines()[-1])
    check(
        len(dry_report.get("created", dry_report.get("create", []))) == 1
        or dry_report.get("counts", {}).get("create") == 1,
        "media_sync dry-run planned 1 create",
    )

    # Live sync import (fail-private default)
    sync_out = docker(
        *compose_cmd(
            compose_file,
            env_file,
            "exec",
            "-T",
            "backend",
            "python",
            "-m",
            "btrixcloud.sd.media_sync",
            "--org",
            oid,
            "--kind",
            "calibre",
            "--source",
            "/tmp/e2e_calibre_snap",
            "--source-id",
            "e2e-calibre",
            "--json",
        )
    )
    _ = json.loads(sync_out.strip().splitlines()[-1])

    # Find imported item via admin API and confirm fail-private 404
    listed = session.get(
        f"{BASE_URL}/api/sd/media/{oid}/files?page=1", timeout=30
    ).json()["items"]
    snap_item = next(
        it
        for it in listed
        if (it.get("publication") or {}).get("title") == "E2E Snapshot Withdrawal Book"
    )
    snap_id = snap_item["id"]
    check(
        not snap_item["publication"]["public"],
        "media_sync ingested item is fail-private",
    )

    with requests.Session() as anon:
        anon.trust_env = False
        anon.headers["User-Agent"] = UA
        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/media/{snap_id}/content", timeout=15
            ).status_code
            == 404,
            "synced item 404 before publish",
        )

        # Publish synced item and verify visible
        pub = session.put(
            f"{BASE_URL}/api/sd/media/{oid}/files/{snap_id}",
            json={
                "title": "E2E Snapshot Withdrawal Book",
                "authors": ["Sync Author"],
                "description": "Synced book",
                "public": True,
                "allowDownload": True,
            },
            timeout=30,
        )
        check(pub.status_code == 200, "published synced item")
        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/media/{snap_id}/content", timeout=15
            ).status_code
            == 200,
            "published synced item 200",
        )
        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/library-search?q=Withdrawal", timeout=15
            ).json()["ebook"]["total"]
            == 1,
            "published synced item appears in library-search",
        )

        # Remove item from Calibre metadata.db and re-run media_sync (withdraws missing)
        remove_py = '''
import pathlib, sqlite3
root = pathlib.Path("/tmp/e2e_calibre_snap")
old = root / "Author E2E" / "Snapshot Book (1)" / "snapshot-book.pdf"
new = root / "Author E2E" / "Other Book (2)" / "other-book.pdf"
new.parent.mkdir(exist_ok=True)
new.write_bytes(old.read_bytes() + b"other")
conn = sqlite3.connect(root / "metadata.db")
# An empty library is refused, so another book takes the place of the old one
conn.executescript("""
  DELETE FROM data; DELETE FROM books_authors_link; DELETE FROM books;
  INSERT INTO books VALUES (2, 'E2E Other Book', 'Author E2E/Other Book (2)');
  INSERT INTO books_authors_link VALUES (2, 2, 1);
  INSERT INTO data VALUES (2, 2, 'PDF', 'other-book');
""")
conn.commit()
conn.close()
'''
        docker(
            *compose_cmd(
                compose_file,
                env_file,
                "exec",
                "-T",
                "backend",
                "python",
                "-c",
                remove_py,
            )
        )
        docker(
            *compose_cmd(
                compose_file,
                env_file,
                "exec",
                "-T",
                "backend",
                "python",
                "-m",
                "btrixcloud.sd.media_sync",
                "--org",
                oid,
                "--kind",
                "calibre",
                "--source",
                "/tmp/e2e_calibre_snap",
                "--source-id",
                "e2e-calibre",
                "--json",
            )
        )
        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/media/{snap_id}/content", timeout=15
            ).status_code
            == 404,
            "withdrawn synced item returns immediate 404",
        )
        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/media?kind=ebook&q=Withdrawal", timeout=15
            ).json()["total"]
            == 0,
            "withdrawn synced item removed from /library",
        )
        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/library-search?q=Withdrawal", timeout=15
            ).json()["ebook"]["total"]
            == 0,
            "withdrawn synced item removed from /library-search",
        )

        # Also verify API unpublish immediately hides a manually uploaded item
        unpub = session.put(
            f"{BASE_URL}/api/sd/media/{oid}/files/{ids['epub']}",
            json={
                "title": "E2E Starlight Manual",
                "authors": ["Grace Hopper"],
                "description": "Unpublished",
                "public": False,
                "allowDownload": False,
            },
            timeout=30,
        )
        check(unpub.status_code == 200, "unpublished EPUB via API")
        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/media/{ids['epub']}/content", timeout=15
            ).status_code
            == 404,
            "unpublished EPUB returns immediate 404",
        )
        check(
            anon.get(
                f"{BASE_URL}/api/sd/public/library-search?q=Starlight", timeout=15
            ).json()["ebook"]["total"]
            == 0,
            "unpublished EPUB omitted from library-search",
        )


def main() -> None:
    ensure_preflight()
    build_test_images()
    samples = {
        "pdf": make_pdf("e2e-nebula-atlas"),
        "epub": make_epub("E2E Starlight Manual", "Second edition"),
        "mp3": make_long_mp3(),
        "m4b": base64.b64decode(MINIMAL_M4B_B64),
    }
    items_meta = {
        "pdf": {
            "title": "E2E Nebula Atlas",
            "authors": ["Ada Lovelace"],
            "description": "E2E PDF verification sample",
            "public": True,
            "allowDownload": True,
        },
        "epub": {
            "title": "E2E Starlight Manual",
            "authors": ["Grace Hopper"],
            "description": "E2E EPUB verification sample",
            "public": True,
            "allowDownload": True,
        },
        "mp3": {
            "title": "E2E Orbital Echoes",
            "authors": ["Katherine Johnson"],
            "description": "E2E MP3 verification sample",
            "public": True,
            "allowDownload": True,
        },
        "m4b": {
            "title": "E2E Deep Space Chapter",
            "authors": ["Mary Jackson"],
            "description": "E2E M4B verification sample",
            "public": True,
            "allowDownload": False,
        },
    }

    with tempfile.TemporaryDirectory(prefix="sd-e2e-18081-") as tmp:
        compose_file, env_file, creds = write_stack_files(Path(tmp))
        try:
            try:
                docker(*compose_cmd(compose_file, env_file, "up", "-d"), timeout=420)
                wait_stack_ready(compose_file, env_file)
            except Exception:
                logs = subprocess.run(
                    [
                        "docker",
                        "--context",
                        "desktop-linux",
                        *compose_cmd(
                            compose_file,
                            env_file,
                            "logs",
                            "--tail=80",
                            "migrate",
                            "backend",
                            "worker",
                            "frontend",
                        ),
                    ],
                    capture_output=True,
                    timeout=30,
                )
                print(
                    logs.stdout.decode(errors="replace")[-4000:],
                    file=sys.stderr,
                )
                raise
            check_control_plane_memory(compose_file, env_file)

            with requests.Session() as session:
                session.trust_env = False
                session.headers["User-Agent"] = UA
                oid = login_api(
                    session, creds["SUPERUSER_EMAIL"], creds["SUPERUSER_PASSWORD"]
                )
                register_storages_and_replication(session, creds)
                ids = run_browser_e2e(
                    compose_file, env_file, creds, samples, items_meta
                )
                verify_http_and_range(session, oid, ids, samples)
                verify_replica_fallback(
                    compose_file, env_file, creds, session, ids, samples
                )
                verify_withdrawal(compose_file, env_file, session, oid, ids)
        finally:
            subprocess.run(
                [
                    "docker",
                    "--context",
                    "desktop-linux",
                    *compose_cmd(
                        compose_file, env_file, "down", "-v", "--remove-orphans"
                    ),
                ],
                capture_output=True,
                timeout=120,
            )


def test_media_e2e() -> None:
    main()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"FAIL {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
