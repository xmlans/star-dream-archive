"""Run only inside the opt-in, network-disabled Browsertrix test container.

All HTTP requests stay on the container loopback. In gateway mode port 8112
forwards opaque TCP bytes over stdio to the single host-side test gateway.
Standalone mode retains the original local S3 recorder.
"""

import base64
import hashlib
import json
import os
import selectors
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UA = "Star Dream AI support@xmyun.org"
CRAWL = "offline-agent"
ORIGIN = "http://127.0.0.1:8111"


def gateway_pipe(listener, done):
    """Multiplex crawler keep-alive connections without touching signed headers."""
    peers = {}
    sequence = 0
    pending = b""
    with selectors.DefaultSelector() as events:
        events.register(listener, selectors.EVENT_READ)
        events.register(0, selectors.EVENT_READ)
        while not done.is_set():
            for event, _ in events.select(timeout=0.2):
                if event.fileobj is listener:
                    conn, _ = listener.accept()
                    sequence += 1
                    peers[sequence] = conn
                    events.register(conn, selectors.EVENT_READ, sequence)
                    continue
                if event.fd == 0:
                    chunk = os.read(0, 65536)
                    if not chunk:
                        return
                    pending += chunk
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        idx, data = json.loads(line)
                        if idx not in peers:
                            continue
                        if data:
                            peers[idx].sendall(base64.b64decode(data))
                        else:
                            peers[idx].shutdown(socket.SHUT_WR)
                    continue
                data = event.fileobj.recv(16384)
                sys.stdout.write(
                    json.dumps([event.data, base64.b64encode(data).decode()]) + "\n"
                )
                sys.stdout.flush()
                if not data:
                    events.unregister(event.fileobj)
                    peers.pop(event.data).close()
    for conn in peers.values():
        conn.close()


def redis(*args):
    return subprocess.check_output(["redis-cli", "--raw", *args], text=True).strip()


class Site(BaseHTTPRequestHandler):
    archive = b""
    notification = None
    visited = []
    captures = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path not in ("/one", "/two"):
            self.send_error(404)
            return
        assert self.headers["User-Agent"] == UA
        if not self.visited:
            redis("SET", CRAWL + ":paused", "1")
        self.visited.append(self.path)
        body = f"<title>Offline</title><p>archive-test-{self.path[1:]}</p>".encode()
        if os.environ.get("SD_CAPTURE_PREVIEW") == "1":
            title, text = {
                "/one": (
                    "星梦档案 · 开馆手记",
                    "保存一张网页，也保存它被阅读的那个时刻。这里是第一段抓取，暂停前写入。",
                ),
                "/two": (
                    "星梦档案 · 回放指南",
                    "这一页来自恢复抓取后生成的第二段 WACZ。原站已关闭，仍能从本地归档读到正文。",
                ),
            }[self.path]
            body = (
                '<!doctype html><meta charset="utf-8">'
                f"<title>{title}</title><style>body{{margin:10% auto;width:80%;max-width:720px;"
                "color:#17364b;font:19px/1.9 sans-serif;background:#f5faf9}h1{font-size:32px}"
                f"</style><small>Star Dream Archive / 本地合成样本</small><h1>{title}</h1><p>{text}</p>"
            ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        assert self.path.startswith("/sd/") and self.path.split("?")[0].endswith(
            ".wacz"
        )
        length = int(self.headers["Content-Length"])
        assert 0 < length < 4_000_000
        Site.archive = self.rfile.read(length)
        self.send_response(200)
        self.send_header("ETag", '"offline-test"')
        self.end_headers()

    def do_POST(self):
        assert self.path == "/_hook/test"
        Site.notification = json.loads(
            self.rfile.read(int(self.headers["Content-Length"]))
        )
        Site.captures.append(
            {
                "notification": Site.notification,
                "archive": base64.b64encode(Site.archive).decode(),
            }
        )
        self.send_response(200)
        self.end_headers()


def crawl():
    result = subprocess.run(sys.argv[3:], capture_output=True, text=True, timeout=65)
    if result.returncode:
        raise RuntimeError(
            (result.returncode, result.stdout[-1600:], result.stderr[-600:])
        )


def main():
    assert Path("/.dockerenv").exists() and os.getcwd() == "/crawls"
    subprocess.run(
        ["redis-server", "--bind", "127.0.0.1", "--daemonize", "yes"], check=True
    )
    config = {
        "seeds": [ORIGIN + "/one", ORIGIN + "/two"],
        "scopeType": "page",
        "userAgent": UA,
        "behaviors": "",
        "collection": "local-test",
    }
    Path("crawl-config.json").write_text(json.dumps(config))
    direct = sys.argv[1] == "--gateway"
    os.environ.update(
        CRAWL_ID=CRAWL,
        STORE_ENDPOINT_URL=ORIGIN + "/sd/",
        STORE_PATH=sys.argv[1],
        STORE_FILENAME=sys.argv[2],
        STORE_ACCESS_KEY="offline-test-key",
        STORE_SECRET_KEY="offline-test-only",
        WEBHOOK_URL=ORIGIN + "/_hook/test",
    )
    if direct:
        # Fresh task credentials are sent through stdin, never Docker argv.
        keys = json.loads(sys.stdin.buffer.readline())
        os.environ.update(
            STORE_ENDPOINT_URL="http://127.0.0.1:8112/sd/",
            STORE_PATH=keys["prefix"],
            STORE_ACCESS_KEY=keys["access"],
            STORE_SECRET_KEY=keys["secret"],
            WEBHOOK_URL="http://127.0.0.1:8112/_hook/" + keys["token"],
        )
        listener = socket.create_server(("127.0.0.1", 8112))
        done = threading.Event()
        bridge = threading.Thread(
            target=gateway_pipe, args=(listener, done), daemon=True
        )
        bridge.start()
    with ThreadingHTTPServer(("127.0.0.1", 8111), Site) as site:
        threading.Thread(target=site.serve_forever, daemon=True).start()
        crawl()
        assert len(set(Site.visited)) == 1, Site.visited
        assert redis("DEL", CRAWL + ":paused") == "1"
        crawl()
        assert sorted(set(Site.visited)) == ["/one", "/two"], Site.visited
        if direct:
            done.set()
            bridge.join(timeout=3)
            listener.close()
            assert not bridge.is_alive()
            assert not Site.captures
        else:
            assert Site.notification, "missing crawler webhook"
            assert Site.notification["size"] == len(Site.archive)
            assert Site.notification["hash"] == hashlib.sha256(Site.archive).hexdigest()
        assert redis("GET", CRAWL + ":d") == "2"
        pages = [
            json.loads(row)
            for row in redis("LRANGE", CRAWL + ":pages", "0", "-1").splitlines()
        ]
        assert len(pages) == 2, pages
        sys.stdout.write(
            json.dumps(
                {
                    "pages": pages,
                    "captures": Site.captures,
                }
            )
            + "\n"
        )


if __name__ == "__main__":
    main()
