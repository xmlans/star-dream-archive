import socket
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiohttp import web

from btrixcloud.webhooks import EventWebhookOps


class Body:
    def dict(self):
        return {"event": "crawlStarted"}


@pytest.mark.asyncio
async def test_private_target_needs_allowlist(mdb, monkeypatch):
    received = []

    async def handler(request):
        received.append(await request.json())
        return web.json_response({})

    app = web.Application()
    app.router.add_post("/hook", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    await web.SockSite(runner, sock).start()

    try:
        ops = EventWebhookOps(mdb, None)
        notification = SimpleNamespace(id=uuid4(), event="crawlStarted", body=Body())
        await mdb["webhooks"].insert_one(
            {"_id": notification.id, "attempts": 0, "success": False}
        )
        org = SimpleNamespace(
            id=uuid4(),
            webhookUrls=SimpleNamespace(crawlStarted=f"http://127.0.0.1:{port}/hook"),
        )

        monkeypatch.delenv("SD_SSRF_ALLOWLIST", raising=False)
        await ops.send_notification(org, notification)
        assert received == []
        doc = await mdb["webhooks"].find_one({"_id": notification.id})
        assert (
            doc["attempts"] == 1
            and doc["success"] is False
            and doc.get("lastAttempted")
        )

        # hosts trusted for S3 storage must not open webhooks to them
        await ops.sd_settings.add_to_storage_allowlist(["127.0.0.1"])
        await ops.send_notification(org, notification)
        assert received == []

        monkeypatch.setenv("SD_SSRF_ALLOWLIST", "127.0.0.1")
        await ops.send_notification(org, notification)
        assert received == [{"event": "crawlStarted"}]
        doc = await mdb["webhooks"].find_one({"_id": notification.id})
        assert doc["success"] is True and doc["attempts"] == 3
    finally:
        await runner.cleanup()
