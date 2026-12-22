"""Minimal ASGI client for API tests (httpx is not a test dependency)."""

import json
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, FastAPI


class Resp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = body.decode()

    def json(self):
        return json.loads(self.text)


class AsgiClient:
    def __init__(self, app):
        self.app = app

    async def request(
        self, method, url, body=None, *, token=None, scheme="http", headers=None
    ):
        parts = urlsplit(url)
        raw = json.dumps(body).encode() if body is not None else b""
        sent, out = [False], {"status": 0, "body": b""}

        async def receive():
            if not sent[0]:
                sent[0] = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                out["status"] = message["status"]
            elif message["type"] == "http.response.body":
                out["body"] += message.get("body", b"")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "path": parts.path,
            "raw_path": parts.path.encode(),
            "query_string": parts.query.encode(),
            "headers": [(b"content-type", b"application/json")],
            "server": ("t", 80),
            "client": ("c", 1),
            "scheme": scheme,
        }
        for name, value in (headers or {}).items():
            scope["headers"].append((name.lower().encode(), value.encode()))
        if token:
            scope["headers"].append((b"authorization", f"Bearer {token}".encode()))
        await self.app(scope, receive, send)
        return Resp(out["status"], out["body"])

    async def get(self, url, headers=None):
        return await self.request("GET", url, headers=headers)

    async def post(self, url, body=None):
        return await self.request("POST", url, body)


def make_client(init_api, *args, superuser=True, email="admin@example.com", **kwargs):
    """Mount ``init_api(router, *args, user_dep)`` under /api."""
    user = SimpleNamespace(id=uuid4(), email=email, is_superuser=superuser)

    async def user_dep():
        yield user

    router = APIRouter()
    init_api(router, *args, user_dep, **kwargs)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return AsgiClient(app)
