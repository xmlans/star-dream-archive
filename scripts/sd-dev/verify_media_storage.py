"""Run Calibre-Web and Audiobookshelf on a main server with files on two storage servers.

Starts deploy/storage-node twice and deploy/docker with docker-compose.media.yml,
all from temporary copies on this Docker host. Uploads a book and an audiobook
through the two apps, checks the files are on the storage servers, imports both
into the public site, then stops a storage server and restarts the mount.

Build stardream-{backend,frontend}:latest first. Needs Docker with FUSE
(Docker Desktop works). Everything it creates is removed at the end.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[2]
BASH = os.environ.get("SD_TEST_BASH", "bash")
UA = "Star Dream AI support@xmyun.org"
HOST = "host.docker.internal"
VM = "/var/lib/sd-media-verify"  # on the Docker host, which must be Linux
SITE, BOOKS, AUDIO = 18190, 18193, 18194
STORES = {"books1": 18191, "audio1": 18192}
PDF = b"%PDF-1.4\n" + b"star dream " * 40_000 + b"\n%%EOF\n"
ENV = {**os.environ, "MSYS_NO_PATHCONV": "1"}
MEDIA = ("-f", "docker-compose.yml", "-f", "docker-compose.media.yml")


def check(cond, msg):
    print(("OK   " if cond else "FAIL ") + msg, flush=True)  # noqa: T201
    if not cond:
        raise AssertionError(msg)


def run(*cmd, cwd=None, ok=True, timeout=240):
    proc = subprocess.run(
        cmd, cwd=cwd, env=ENV, capture_output=True, timeout=timeout, check=False
    )
    out = (proc.stdout + proc.stderr).decode(errors="replace")
    if ok and proc.returncode:
        raise RuntimeError(f"{' '.join(cmd[:8])}: {out[-1500:]}")
    return out


def wait_for(probe, label, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if value := probe():
                check(True, label)
                return value
        except (requests.RequestException, KeyError):
            pass
        time.sleep(1)
    check(False, label)


def read_env(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    return dict(x.split("=", 1) for x in lines if "=" in x and x[0] != "#")


def session():
    http = requests.Session()
    http.headers["User-Agent"] = UA
    return http


class Store:
    """One storage server."""

    def __init__(self, tmp, name, port):
        self.name, self.port, self.dir = name, port, tmp / name
        self.project = f"sd-media-verify-{name}"
        shutil.copytree(
            ROOT / "deploy/storage-node",
            self.dir,
            ignore=shutil.ignore_patterns(".env", "data"),
        )
        (self.dir / ".env").write_text(
            f"COMPOSE_PROJECT_NAME={self.project}\nSD_STORAGE_HTTP_PORT={port}\n"
            f"SD_STORAGE_HTTPS_PORT={port + 100}\nSD_STORAGE_DATA_DIR={VM}/{name}\n",
            encoding="utf-8",
            newline="\n",
        )

    def setup(self):
        origin = f"http://127.0.0.1:{SITE}"
        run(BASH, "scripts/setup.sh", f"http://{HOST}", origin, cwd=self.dir)

    def compose(self, *args, ok=True):
        return run("docker", "compose", *args, cwd=self.dir, ok=ok)

    def objects(self, bucket):
        out = self.compose("exec", "-T", "garage", "/garage", "bucket", "info", bucket)
        return int(re.search(r"Objects:\s+(\d+)", out)[1])


class Main:
    """The main server with the media overlay."""

    def __init__(self, tmp):
        self.dir = tmp / "main/deploy/docker"
        shutil.copytree(
            ROOT / "deploy/docker",
            self.dir,
            ignore=shutil.ignore_patterns(".env", ".env.cloudtest", "rclone.conf"),
        )
        (tmp / "main/frontend").mkdir()
        shutil.copy(
            ROOT / "frontend/frontend.docker.conf.template", tmp / "main/frontend"
        )

    def compose(self, *args, ok=True, timeout=240):
        cmd = ("docker", "compose", "-p", "sd-media-verify", *MEDIA, *args)
        return run(*cmd, cwd=self.dir, ok=ok, timeout=timeout)

    def start(self, stores):
        run(BASH, "scripts/gen-env.sh", cwd=self.dir)
        archive = read_env(stores[0].dir / ".env")
        endpoint = f"http://{HOST}:{stores[0].port}/"
        values = {
            "SD_HTTP_PORT": SITE,
            "SD_BOOKS_PORT": BOOKS,
            "SD_AUDIO_PORT": AUDIO,
            "SD_MEDIA_MOUNT": f"{VM}/mount",
            "SD_CALIBRE_LIBRARY": f"{VM}/library",
            "SD_SSRF_ALLOWLIST": HOST,
            "SD_INIT_STORAGE_NAME": "garage",
            "SD_INIT_STORAGE_ENDPOINT": endpoint,
            "SD_INIT_STORAGE_BUCKET": "archive",
            "SD_INIT_STORAGE_REGION": "us-east-1",
            "SD_INIT_STORAGE_ACCESS_KEY": archive["SD_ARCHIVE_ACCESS_KEY"],
            "SD_INIT_STORAGE_SECRET_KEY": archive["SD_ARCHIVE_SECRET_KEY"],
        }
        env = self.dir / ".env"
        lines = [
            line
            for line in env.read_text(encoding="utf-8").splitlines()
            if line.split("=", 1)[0] not in values
        ]
        lines += [f"{key}={value}" for key, value in values.items()]
        env.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        # two servers in one library, as rclone.conf.example describes
        conf = ""
        for store in stores:
            keys = read_env(store.dir / ".env")
            conf += (
                f"[{store.name}]\ntype = s3\nprovider = Other\n"
                f"endpoint = http://{HOST}:{store.port}\nregion = us-east-1\n"
                f"access_key_id = {keys['SD_MEDIA_ACCESS_KEY']}\n"
                f"secret_access_key = {keys['SD_MEDIA_SECRET_KEY']}\n"
                "force_path_style = true\nno_check_bucket = true\n\n"
            )
        joined = " ".join(f"{s.name}={s.name}:media" for s in stores)
        conf += f"[library]\ntype = combine\nupstreams = {joined}\n"
        (self.dir / "rclone.conf").write_text(conf, encoding="utf-8", newline="\n")
        # media-setup.sh belongs on the Linux host itself, not on Windows
        image = "webrecorder/browsertrix-crawler:latest"
        host = ("--privileged", "-v", f"{VM}:{VM}", "-v", f"{self.dir}:/work")
        script = ("--entrypoint", "bash", image, "/work/scripts/media-setup.sh")
        check(
            "Ready." in run("docker", "run", "--rm", *host, *script),
            "media-setup.sh prepares the host",
        )
        self.compose("up", "-d", "--no-build", "--wait", timeout=400)


def calibre(main):
    """Set the split library in the admin pages, then upload and read a book."""
    http, base = session(), f"http://127.0.0.1:{BOOKS}"

    def token(path):
        page = http.get(base + path, timeout=20).text
        return re.search(r'name="csrf_token" value="([^"]+)"', page)[1]

    wait_for(lambda: http.get(base + "/login", timeout=5).ok, "Calibre-Web answers")
    login = {"username": "admin", "password": "admin123"}
    http.post(
        base + "/login", data={**login, "csrf_token": token("/login")}, timeout=20
    )
    main.compose(
        "exec",
        "-T",
        "-u",
        "1000",
        "calibre-web",
        "mkdir",
        "/media/storage/books1/calibre",
    )
    form = {
        "config_calibre_dir": "/library",
        "config_calibre_split": "on",
        "config_calibre_split_dir": "/media/storage/books1/calibre",
        "csrf_token": token("/admin/dbconfig"),
    }
    reply = http.post(base + "/admin/ajaxdbconfig", data=form, timeout=30)
    check(
        reply.ok and "danger" not in reply.text,
        "Calibre-Web takes a local database with books on the storage server",
    )
    form = {
        "config_uploading": "on",
        "config_upload_formats": "pdf,epub",
        "csrf_token": token("/admin/config"),
    }
    check(
        http.post(base + "/admin/ajaxconfig", data=form, timeout=30).ok,
        "uploads are enabled",
    )
    reply = http.post(
        base + "/upload",
        data={"csrf_token": token("/admin/config")},
        files={"btn-upload": ("star-dream.pdf", PDF, "application/pdf")},
        timeout=60,
    )
    check(reply.ok and "location" in reply.text, "a book uploads through Calibre-Web")
    ident = re.search(r"/(\d+)$", reply.json()["location"])[1]
    return http, f"{base}/download/{ident}/pdf/{ident}.pdf"


def audiobookshelf(main):
    """Create a library over both servers, add a book and play part of it."""
    http, base = session(), f"http://127.0.0.1:{AUDIO}"
    wait_for(
        lambda: http.get(base + "/healthcheck", timeout=5).ok, "Audiobookshelf answers"
    )
    user = {"username": "root", "password": "verify-only-pass"}
    http.post(base + "/init", json={"newRoot": user}, timeout=20).raise_for_status()
    login = http.post(base + "/login", json=user, timeout=20).json()["user"]
    http.headers["Authorization"] = "Bearer " + (
        login.get("accessToken") or login["token"]
    )
    folder = "/media/storage/audio1/audiobooks"
    main.compose("exec", "-T", "audiobookshelf", "sh", "-c",
        f"mkdir -p '{folder}/Star Dream' /media/storage/books1/audiobooks && ffmpeg -v error -f lavfi "
        f"-i sine=440:duration=20 '{folder}/Star Dream/star-dream.mp3'",
    )  # fmt: skip
    http.patch(
        base + "/api/settings", json={"storeMetadataWithItem": True}, timeout=20
    ).raise_for_status()
    library = http.post(
        base + "/api/libraries",
        json={
            "name": "Audio",
            "mediaType": "book",
            "folders": [
                {"fullPath": folder},
                {"fullPath": "/media/storage/books1/audiobooks"},
            ],
        },
        timeout=20,
    ).json()
    http.post(f"{base}/api/libraries/{library['id']}/scan", timeout=30)

    def items():
        url = f"{base}/api/libraries/{library['id']}/items"
        return http.get(url, timeout=20).json()["results"]

    item = wait_for(items, "Audiobookshelf finds the audiobook on the storage server")[
        0
    ]
    http.patch(
        f"{base}/api/items/{item['id']}/media",
        json={"metadata": {"title": "Star Dream Audio", "authors": [{"name": "Lan"}]}},
        timeout=30,
    ).raise_for_status()
    detail = http.get(f"{base}/api/items/{item['id']}?expanded=1", timeout=20).json()
    ino = detail["media"]["audioFiles"][0]["ino"]
    url = f"{base}/api/items/{item['id']}/file/{ino}"
    part = http.get(url, headers={"Range": "bytes=1000-1999"}, timeout=30)
    check(
        part.status_code == 206 and len(part.content) == 1000,
        "Audiobookshelf plays from any position",
    )
    return http, url


def portal(main, stores):
    """Import both libraries and read them as a visitor."""
    http, api = session(), f"http://127.0.0.1:{SITE}/api"
    env = read_env(main.dir / ".env")
    login = {
        "username": env["SUPERUSER_EMAIL"],
        "password": env["SUPERUSER_PASSWORD"],
    }
    reply = http.post(api + "/auth/jwt/login", data=login, timeout=20)
    http.headers["Authorization"] = "Bearer " + reply.json()["access_token"]
    org = http.get(api + "/orgs", timeout=20).json()["items"][0]
    before = stores[0].objects("archive")
    for args in (
        (
            "--kind",
            "calibre",
            "--source",
            "/library",
            "--books",
            "/media/storage/books1/calibre",
        ),
        ("--kind", "audiobookshelf", "--source", "/media/storage/audio1/audiobooks"),
    ):
        out = main.compose(
            "run", "--rm", "media-import", "--org", org["slug"], *args
        )  # fmt: skip
        check("'create': 1" in out, f"media-import takes one item from {args[1]}")
    check(
        stores[0].objects("archive") == before + 2,
        "both files are in the site's own bucket",
    )
    files = f"{api}/sd/media/{org['id']}/files"
    visitor = session()
    for doc in http.get(files, timeout=20).json()["items"]:
        kind, ident = doc["kind"], doc["id"]
        found = visitor.get(f"{api}/sd/public/media?kind={kind}", timeout=20).json()
        check(not found["items"], f"the imported {kind} starts private")
        body = {**doc["publication"], "public": True}
        http.put(f"{files}/{ident}", json=body, timeout=20).raise_for_status()
        part = visitor.get(
            f"{api}/sd/public/media/{ident}/content",
            headers={"Range": "bytes=100-299"},
            timeout=20,
        )
        check(
            part.status_code == 206 and len(part.content) == 200,
            f"a visitor can open the published {kind}",
        )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="sd-media-"))
    stores = [Store(tmp, name, port) for name, port in STORES.items()]
    server = Main(tmp)
    try:
        for store in stores:
            store.setup()
        check(True, "two storage servers are running")
        server.start(stores)
        check(True, "the main server is running with the shared mount")
        books, books_url = calibre(server)
        audio, audio_url = audiobookshelf(server)

        def stored():
            return stores[0].objects("media") >= 1 and stores[1].objects("media") >= 2

        wait_for(stored, "book and audio files are on their own storage servers")
        listing = run(
            "docker", "run", "--rm", "-v", f"{VM}/library:/l", "alpine",
            "find", "/l", "-type", "f",
        )  # fmt: skip
        check(".pdf" not in listing, "the main server keeps only the Calibre database")

        def book():
            reply = books.get(books_url, timeout=30)
            return reply.ok and reply.content.startswith(b"%PDF") and len(reply.content)

        check(book() >= len(PDF), "the book downloads through Calibre-Web")
        portal(server, stores)

        stores[1].compose("stop")
        check(book(), "books still open while the audio server is down")
        stores[1].compose("start")
        server.compose("restart", "media-mount")
        wait_for(book, "books open again after the mount restarts")

        def play():
            return audio.get(audio_url, timeout=20).status_code == 200

        wait_for(play, "audio plays again without restarting Audiobookshelf")

        # a crash leaves a dead mount on the host
        pid = "{{.State.Pid}}"
        crashed = server.compose("ps", "-q", "media-mount").strip()
        pid = run("docker", "inspect", "-f", pid, crashed).strip()
        run(
            "docker", "run", "--rm", "--privileged", "--pid=host", "alpine",
            "kill", "-9", pid,
        )  # fmt: skip
        wait_for(lambda: book() and play(), "both apps recover after rclone crashes")
    except Exception:
        logs = server.compose("logs", "--tail", "25", ok=False)
        print(logs[-6000:])  # noqa: T201
        raise
    finally:
        if os.environ.get("SD_TEST_KEEP"):
            print(f"Kept: {tmp}")  # noqa: T201
            return
        server.compose("--profile", "media-import", "down", "-v", ok=False)
        for store in stores:
            store.compose("down", "-v", ok=False)
        # rmdir, not rm: never delete through a mount that is still there
        clean = (
            "umount -l /var/lib/sd-media-verify/mount/storage;"
            "chattr -i /var/lib/sd-media-verify/mount/storage;"
            "rmdir /var/lib/sd-media-verify/mount/storage /var/lib/sd-media-verify/mount;"
            "rm -rf /var/lib/sd-media-verify/library"
            " /var/lib/sd-media-verify/books1 /var/lib/sd-media-verify/audio1"
        )
        run(
            "docker", "run", "--rm", "--privileged", "-v", f"{VM}:{VM}:rshared",
            "alpine", "sh", "-c", clean, ok=False,
        )  # fmt: skip
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL PASSED")  # noqa: T201


if __name__ == "__main__":
    sys.exit(main())
