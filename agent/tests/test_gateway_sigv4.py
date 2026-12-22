"""Black-box tests for the agent local SigV4 gateway and webhook proxy."""

from __future__ import annotations

import hashlib
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from sd_agent.gateway import (
    AiohttpS3Transport,
    GatewayCreds,
    GatewayServer,
    LeaseRevokedError,
    SeqCounter,
    derive_signing_key,
    sign_sigv4_headers,
)


@dataclass
class MockS3State:
    objects: dict[str, bytes] = field(default_factory=dict)
    parts: dict[tuple[str, int], bytes] = field(default_factory=dict)


class FakeControlPlane:
    def __init__(self, s3_base_url: str) -> None:
        self.s3_base_url = s3_base_url.rstrip("/")
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.revoke_next = False
        self.upload_counter = 0
        self.max_bytes: int | None = None

    def _maybe_revoke(self) -> None:
        if self.revoke_next:
            self.revoke_next = False
            raise LeaseRevokedError("lease_revoked")

    async def request_upload(
        self, task_id: str, lease_id: str, seq: int, key: str, *, multipart: bool
    ) -> dict[str, Any]:
        self._maybe_revoke()
        self.calls.append(
            (
                "request_upload",
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "seq": seq,
                    "key": key,
                    "multipart": multipart,
                },
            )
        )
        self.upload_counter += 1
        if multipart:
            out: dict[str, Any] = {
                "sessionId": f"sess-{self.upload_counter}",
                "uploadId": f"up-{self.upload_counter}",
            }
            if self.max_bytes is not None:
                out["maxBytes"] = self.max_bytes
            return out
        encoded_key = urllib.parse.quote(key, safe="/")
        out = {"uploadUrl": f"{self.s3_base_url}/single/{encoded_key}"}
        if self.max_bytes is not None:
            out["maxBytes"] = self.max_bytes
        return out

    async def request_upload_parts(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        session_id: str,
        part_numbers: list[int],
    ) -> dict[str, Any]:
        self._maybe_revoke()
        self.calls.append(
            (
                "request_upload_parts",
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "seq": seq,
                    "session_id": session_id,
                    "part_numbers": list(part_numbers),
                },
            )
        )
        return {"urls": {str(n): f"{self.s3_base_url}/part/{session_id}/{n}" for n in part_numbers}}

    async def complete_upload(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        session_id: str,
        parts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self._maybe_revoke()
        self.calls.append(
            (
                "complete_upload",
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "seq": seq,
                    "session_id": session_id,
                    "parts": list(parts),
                },
            )
        )
        return {"etag": '"combined-etag-123"'}

    async def request_download(
        self, task_id: str, lease_id: str, seq: int, key: str
    ) -> dict[str, Any]:
        self._maybe_revoke()
        self.calls.append(
            (
                "request_download",
                {"task_id": task_id, "lease_id": lease_id, "seq": seq, "key": key},
            )
        )
        encoded_key = urllib.parse.quote(key, safe="/")
        return {"url": f"{self.s3_base_url}/profile/{encoded_key}"}

    async def report_file(
        self, task_id: str, lease_id: str, seq: int, payload: dict[str, Any]
    ) -> dict[str, Any]:
        self._maybe_revoke()
        self.calls.append(
            (
                "report_file",
                {
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "seq": seq,
                    "payload": dict(payload),
                },
            )
        )
        return {"ok": True}


def _build_mock_s3_app(state: MockS3State) -> web.Application:
    async def put_single(request: web.Request) -> web.Response:
        key = request.match_info["key"]
        body = await request.read()
        state.objects[key] = body
        return web.Response(status=200, headers={"ETag": '"single-etag-1"'})

    async def put_part(request: web.Request) -> web.Response:
        session_id = request.match_info["session_id"]
        part_num = int(request.match_info["part_num"])
        body = await request.read()
        state.parts[(session_id, part_num)] = body
        return web.Response(status=200, headers={"ETag": f'"part-etag-{part_num}"'})

    async def get_profile(request: web.Request) -> web.Response:
        key = request.match_info["key"]
        if key not in state.objects:
            return web.Response(status=404, text="NotFound")
        return web.Response(
            status=200,
            body=state.objects[key],
            headers={"Content-Type": "application/gzip", "ETag": '"prof-etag"'},
        )

    app = web.Application(client_max_size=0)
    app.router.add_put("/single/{key:.*}", put_single)
    app.router.add_put("/part/{session_id}/{part_num}", put_part)
    app.router.add_get("/profile/{key:.*}", get_profile)
    return app


@pytest_asyncio.fixture
async def gateway_env():
    s3_state = MockS3State()
    s3_app = _build_mock_s3_app(s3_state)
    s3_server = TestServer(s3_app)
    await s3_server.start_server()

    s3_base = str(s3_server.make_url("")).rstrip("/")
    cp = FakeControlPlane(s3_base)
    revoked_tasks: list[str] = []

    async def _on_revoked(task_id: str) -> None:
        revoked_tasks.append(task_id)

    client_session = aiohttp.ClientSession(
        headers={"User-Agent": "Star Dream AI support@xmyun.org"}
    )
    gateway = GatewayServer(
        cp,
        AiohttpS3Transport(client_session),
        seq_counter=SeqCounter(),
        on_lease_revoked=_on_revoked,
    )
    creds = GatewayCreds(
        task_id="task-1",
        lease_id="lease-1",
        access_key="AK_TEST_1",
        secret_key="SK_TEST_SECRET_1",
        webhook_token="hook-secret-token",
        allowed_profile_key="org-1/profiles/prof.tar.gz",
        store_path="org-1/crawls/c1",
    )
    gateway.register_task(creds)

    gw_server = TestServer(gateway.build_app())
    await gw_server.start_server()

    try:
        yield {
            "gateway": gateway,
            "gw_server": gw_server,
            "s3_state": s3_state,
            "cp": cp,
            "creds": creds,
            "session": client_session,
            "revoked_tasks": revoked_tasks,
        }
    finally:
        await gw_server.close()
        await client_session.close()
        await s3_server.close()


@pytest.mark.asyncio
async def test_valid_sigv4_single_put_streams_to_mock_s3(gateway_env: dict[str, Any]) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]
    s3_state: MockS3State = gateway_env["s3_state"]
    cp: FakeControlPlane = gateway_env["cp"]

    key = "org-1/crawls/c1/archive.wacz"
    payload = b"WACZ-binary-payload-" * 5000  # ~100 KiB streamed across chunks
    url = str(gw_server.make_url(f"/sd/{key}"))
    headers = sign_sigv4_headers(
        "PUT",
        url,
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        headers={"Content-Type": "application/octet-stream"},
        body=payload,
    )

    async with session.put(url, headers=headers, data=payload) as resp:
        assert resp.status == 200
        assert resp.headers.get("ETag") == '"single-etag-1"'

    assert s3_state.objects[key] == payload
    assert len(cp.calls) == 1
    call_name, call_args = cp.calls[0]
    assert call_name == "request_upload"
    assert call_args["task_id"] == "task-1"
    assert call_args["lease_id"] == "lease-1"
    assert call_args["key"] == key
    assert call_args["multipart"] is False


@pytest.mark.asyncio
async def test_put_sha256_mismatch_returns_400(gateway_env: dict[str, Any]) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]

    url = str(gw_server.make_url("/sd/org-1/crawls/c1/bad.wacz"))
    signed_body = b"expected-body"
    headers = sign_sigv4_headers(
        "PUT",
        url,
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        body=signed_body,
    )

    async with session.put(url, headers=headers, data=b"tampered-body") as resp:
        assert resp.status == 400
        text = await resp.text()
        assert "XAmzContentSHA256Mismatch" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tamper_mode",
    [
        "missing_auth",
        "unknown_access_key",
        "tampered_signature",
        "tampered_uri",
        "tampered_header",
        "mismatched_amz_date",
        "tampered_presigned_query",
    ],
)
async def test_invalid_or_tampered_sigv4_rejected_403(
    gateway_env: dict[str, Any], tamper_mode: str
) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]
    cp: FakeControlPlane = gateway_env["cp"]

    key = "org-1/crawls/c1/test.wacz"
    url = str(gw_server.make_url(f"/sd/{key}"))
    body = b"sample"

    if tamper_mode == "missing_auth":
        headers: dict[str, str] = {}
        req_url = url
    elif tamper_mode == "unknown_access_key":
        headers = sign_sigv4_headers(
            "PUT", url, access_key="AK_UNKNOWN", secret_key=creds.secret_key, body=body
        )
        req_url = url
    elif tamper_mode == "tampered_signature":
        headers = sign_sigv4_headers(
            "PUT", url, access_key=creds.access_key, secret_key=creds.secret_key, body=body
        )
        auth = headers["authorization"]
        sig_pos = auth.rfind("Signature=") + len("Signature=")
        flipped = ("0" if auth[sig_pos] != "0" else "1") + auth[sig_pos + 1 :]
        headers["authorization"] = auth[:sig_pos] + flipped
        req_url = url
    elif tamper_mode == "tampered_uri":
        headers = sign_sigv4_headers(
            "PUT", url, access_key=creds.access_key, secret_key=creds.secret_key, body=body
        )
        req_url = str(gw_server.make_url("/sd/org-1/crawls/c1/other.wacz"))
    elif tamper_mode == "tampered_header":
        headers = sign_sigv4_headers(
            "PUT",
            url,
            access_key=creds.access_key,
            secret_key=creds.secret_key,
            headers={"x-amz-meta-tag": "original"},
            body=body,
        )
        headers["x-amz-meta-tag"] = "tampered"
        req_url = url
    elif tamper_mode == "mismatched_amz_date":
        headers = sign_sigv4_headers(
            "PUT",
            url,
            access_key=creds.access_key,
            secret_key=creds.secret_key,
            body=body,
            amz_date="20261220T120000Z",
        )
        headers["x-amz-date"] = "20261221T120000Z"
        req_url = url
    else:  # tampered_presigned_query
        amz_date = "20261220T120000Z"
        scope = "20261220/us-east-1/s3/aws4_request"
        signing_key = derive_signing_key(creds.secret_key, "20261220", "us-east-1", "s3")
        _ = signing_key  # ensure key derivation exercised; supply wrong sig
        qs = urllib.parse.urlencode(
            {
                "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
                "X-Amz-Credential": f"{creds.access_key}/{scope}",
                "X-Amz-Date": amz_date,
                "X-Amz-Expires": "300",
                "X-Amz-SignedHeaders": "host",
                "X-Amz-Signature": "a" * 64,
            }
        )
        headers = {}
        req_url = f"{url}?{qs}"

    async with session.put(req_url, headers=headers, data=body) as resp:
        assert resp.status == 403
    assert cp.calls == []


@pytest.mark.asyncio
async def test_multipart_upload_flow_and_xml_completion(gateway_env: dict[str, Any]) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]
    s3_state: MockS3State = gateway_env["s3_state"]
    cp: FakeControlPlane = gateway_env["cp"]

    key = "org-1/crawls/c1/large.wacz"

    # 1. Initiate multipart upload: POST ?uploads
    init_url = str(gw_server.make_url(f"/sd/{key}?uploads"))
    init_headers = sign_sigv4_headers(
        "POST", init_url, access_key=creds.access_key, secret_key=creds.secret_key, body=b""
    )
    async with session.post(init_url, headers=init_headers, data=b"") as resp:
        assert resp.status == 200
        init_xml = await resp.text()

    root = ET.fromstring(init_xml)
    ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
    upload_id = root.findtext("s3:UploadId", namespaces=ns)
    assert upload_id == "up-1"
    assert root.findtext("s3:Key", namespaces=ns) == key

    # 2. Upload parts 1 and 2 via PUT ?uploadId=...&partNumber=...
    part1_data = b"part-one-bytes-" * 100
    part2_data = b"part-two-bytes-" * 100
    etags: dict[int, str] = {}

    for part_num, part_body in [(1, part1_data), (2, part2_data)]:
        part_url = str(gw_server.make_url(f"/sd/{key}?uploadId={upload_id}&partNumber={part_num}"))
        part_headers = sign_sigv4_headers(
            "PUT",
            part_url,
            access_key=creds.access_key,
            secret_key=creds.secret_key,
            body=part_body,
        )
        async with session.put(part_url, headers=part_headers, data=part_body) as resp:
            assert resp.status == 200
            etag = resp.headers.get("ETag")
            assert etag == f'"part-etag-{part_num}"'
            etags[part_num] = etag

    assert s3_state.parts[("sess-1", 1)] == part1_data
    assert s3_state.parts[("sess-1", 2)] == part2_data

    # 3. Complete multipart upload: POST ?uploadId=... (intentionally out-of-order in XML)
    complete_xml_body = (
        "<CompleteMultipartUpload>"
        f"<Part><PartNumber>2</PartNumber><ETag>{etags[2]}</ETag></Part>"
        f"<Part><PartNumber>1</PartNumber><ETag>{etags[1]}</ETag></Part>"
        "</CompleteMultipartUpload>"
    ).encode("utf-8")
    complete_url = str(gw_server.make_url(f"/sd/{key}?uploadId={upload_id}"))
    complete_headers = sign_sigv4_headers(
        "POST",
        complete_url,
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        body=complete_xml_body,
    )
    async with session.post(complete_url, headers=complete_headers, data=complete_xml_body) as resp:
        assert resp.status == 200
        resp_xml = await resp.text()

    comp_root = ET.fromstring(resp_xml)
    assert comp_root.findtext("s3:ETag", namespaces=ns) == '"combined-etag-123"'
    assert comp_root.findtext("s3:Key", namespaces=ns) == key

    assert [c[0] for c in cp.calls] == [
        "request_upload",
        "request_upload_parts",
        "request_upload_parts",
        "complete_upload",
    ]
    assert cp.calls[0][1]["multipart"] is True
    assert cp.calls[3][1]["session_id"] == "sess-1"
    assert cp.calls[3][1]["parts"] == [
        {"n": 1, "etag": '"part-etag-1"'},
        {"n": 2, "etag": '"part-etag-2"'},
    ]


@pytest.mark.asyncio
async def test_multipart_malformed_xml_and_bad_part_number(gateway_env: dict[str, Any]) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]

    key = "org-1/crawls/c1/bad.wacz"
    bad_part_url = str(gw_server.make_url(f"/sd/{key}?uploadId=up-x&partNumber=0"))
    headers = sign_sigv4_headers(
        "PUT", bad_part_url, access_key=creds.access_key, secret_key=creds.secret_key, body=b"x"
    )
    async with session.put(bad_part_url, headers=headers, data=b"x") as resp:
        assert resp.status == 400

    bad_xml = b"<CompleteMultipartUpload></CompleteMultipartUpload>"
    comp_url = str(gw_server.make_url(f"/sd/{key}?uploadId=up-x"))
    comp_headers = sign_sigv4_headers(
        "POST", comp_url, access_key=creds.access_key, secret_key=creds.secret_key, body=bad_xml
    )
    async with session.post(comp_url, headers=comp_headers, data=bad_xml) as resp:
        assert resp.status == 400
        assert "MalformedXML" in await resp.text()


@pytest.mark.asyncio
async def test_get_only_allowed_for_profile_key_and_delete_list_denied(
    gateway_env: dict[str, Any],
) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]
    s3_state: MockS3State = gateway_env["s3_state"]
    cp: FakeControlPlane = gateway_env["cp"]

    assert creds.allowed_profile_key is not None
    s3_state.objects[creds.allowed_profile_key] = b"tar-gz-profile-bytes"
    s3_state.objects["org-1/profiles/other.tar.gz"] = b"secret-other-profile"

    # 1. GET allowed_profile_key succeeds
    allowed_url = str(gw_server.make_url(f"/sd/{creds.allowed_profile_key}"))
    allowed_headers = sign_sigv4_headers(
        "GET", allowed_url, access_key=creds.access_key, secret_key=creds.secret_key
    )
    async with session.get(allowed_url, headers=allowed_headers) as resp:
        assert resp.status == 200
        assert await resp.read() == b"tar-gz-profile-bytes"
    assert cp.calls[-1][0] == "request_download"

    # 2. GET any other key -> 403
    other_url = str(gw_server.make_url("/sd/org-1/profiles/other.tar.gz"))
    other_headers = sign_sigv4_headers(
        "GET", other_url, access_key=creds.access_key, secret_key=creds.secret_key
    )
    calls_before = len(cp.calls)
    async with session.get(other_url, headers=other_headers) as resp:
        assert resp.status == 403
    assert len(cp.calls) == calls_before

    # 3. DELETE on key (even profile key) -> 403
    del_headers = sign_sigv4_headers(
        "DELETE", allowed_url, access_key=creds.access_key, secret_key=creds.secret_key
    )
    async with session.delete(allowed_url, headers=del_headers) as resp:
        assert resp.status == 403

    # 4. ListBucket on /sd and /sd/ -> 403
    for list_path in ("/sd", "/sd?list-type=2", "/sd/"):
        list_url = str(gw_server.make_url(list_path))
        list_headers = sign_sigv4_headers(
            "GET", list_url, access_key=creds.access_key, secret_key=creds.secret_key
        )
        async with session.get(list_url, headers=list_headers) as resp:
            assert resp.status == 403

    # 5. Path traversal key -> 403
    trav_url = str(gw_server.make_url("/sd/org-1/../secret.wacz"))
    trav_headers = sign_sigv4_headers(
        "PUT", trav_url, access_key=creds.access_key, secret_key=creds.secret_key, body=b"x"
    )
    async with session.put(trav_url, headers=trav_headers, data=b"x") as resp:
        assert resp.status == 403


@pytest.mark.asyncio
async def test_webhook_validates_token_and_forwards_to_report_file(
    gateway_env: dict[str, Any],
) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]
    cp: FakeControlPlane = gateway_env["cp"]
    revoked_tasks: list[str] = gateway_env["revoked_tasks"]

    digest = hashlib.sha256(b"wacz-content").hexdigest()

    # Invalid token -> 403
    bad_hook = str(gw_server.make_url("/_hook/wrong-token"))
    async with session.post(
        bad_hook, json={"key": "org-1/crawls/c1/a.wacz", "size": 12, "hash": digest}
    ) as resp:
        assert resp.status == 403

    # Valid token with explicit key -> forwards to control_plane.report_file
    good_hook = str(gw_server.make_url(f"/_hook/{creds.webhook_token}"))
    async with session.post(
        good_hook,
        json={"key": "org-1/crawls/c1/a.wacz", "size": 1234, "hash": digest.upper()},
    ) as resp:
        assert resp.status == 200
        assert await resp.json() == {"ok": True}

    assert cp.calls[-1][0] == "report_file"
    assert cp.calls[-1][1]["task_id"] == "task-1"
    assert cp.calls[-1][1]["lease_id"] == "lease-1"
    assert cp.calls[-1][1]["payload"] == {
        "key": "org-1/crawls/c1/a.wacz",
        "size": 1234,
        "hash": digest,
    }

    # Valid token with filename resolved against store_path
    async with session.post(
        good_hook,
        json={"filename": "b.wacz", "size": 56, "hash": digest},
    ) as resp:
        assert resp.status == 200
    assert cp.calls[-1][1]["payload"]["key"] == "org-1/crawls/c1/b.wacz"

    # Browsertrix 1.15 sends the full endpoint URL and a relative resource path.
    async with session.post(
        good_hook,
        json={
            "filename": "http://agent:9000/sd/org-1/crawls/c1/archive.wacz",
            "path": "archive.wacz",
            "size": 56,
            "hash": digest,
        },
    ) as resp:
        assert resp.status == 200
    assert cp.calls[-1][1]["payload"]["key"] == "org-1/crawls/c1/archive.wacz"

    # Invalid payload fields -> 400
    prior_calls = len(cp.calls)
    for bad_body in (
        {"filename": "http://[invalid/sd/org-1/crawls/c1/a.wacz", "size": 1, "hash": digest},
        {"filename": "http://agent:bad/sd/org-1/crawls/c1/a.wacz", "size": 1, "hash": digest},
        {"filename": "http://agent/sd/org-1/crawls/c1/%FF.wacz", "size": 1, "hash": digest},
        {"filename": "b.wacz", "size": True, "hash": digest},
        {"filename": "b.wacz", "size": 1.5, "hash": digest},
        {"filename": "http://agent:9000/sd/other/a.wacz", "size": 1, "hash": digest},
        {"filename": "http://agent:9000/elsewhere/a.wacz", "size": 1, "hash": digest},
        {"filename": "http://agent:9000/sd/org-1/crawls/c1/../a.wacz", "size": 1, "hash": digest},
        {"filename": "///sd/other/a.wacz", "size": 1, "hash": digest},
        {"filename": "///sd/org-1/crawls/c1/a.wacz", "size": 1, "hash": digest},
        {"filename": "http://agent:9000/sd/org-1/crawls/c1/%5ca.wacz", "size": 1, "hash": digest},
        {"filename": "%5ca.wacz", "size": 1, "hash": digest},
        {"key": "org-1/crawls/c1/%5ca.wacz", "size": 1, "hash": digest},
        {"key": "org-1/crawls/c1/sub\\a.wacz", "size": 1, "hash": digest},
        {"key": "org-2/b.wacz", "size": 1, "hash": digest},
        {"key": "org-1/crawls/c1/a.wacz", "size": -1, "hash": digest},
        {"key": "org-1/crawls/c1/a.wacz", "size": 10, "hash": "not-sha256"},
        {"key": "../escape.wacz", "size": 10, "hash": digest},
    ):
        async with session.post(good_hook, json=bad_body) as resp:
            assert resp.status == 400
    assert len(cp.calls) == prior_calls

    # Lease revoked on control plane -> 409 + on_lease_revoked invoked
    cp.revoke_next = True
    async with session.post(
        good_hook,
        json={"key": "org-1/crawls/c1/c.wacz", "size": 10, "hash": digest},
    ) as resp:
        assert resp.status == 409
    assert revoked_tasks == ["task-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_path",
    [
        "/sd/org-1/crawls/c1/%5ca.wacz",
        "/sd/org-1/crawls/c1/dir%5Cfile.wacz",
    ],
)
async def test_s3_put_rejects_encoded_backslash_key(
    gateway_env: dict[str, Any], raw_path: str
) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]
    cp: FakeControlPlane = gateway_env["cp"]

    url = str(gw_server.make_url(raw_path))
    headers = sign_sigv4_headers(
        "PUT",
        url,
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        body=b"data",
    )
    async with session.put(url, headers=headers, data=b"data") as resp:
        assert resp.status == 403
    assert cp.calls == []


@pytest.mark.asyncio
async def test_put_enforces_max_bytes_content_length_and_streaming(
    gateway_env: dict[str, Any],
) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]
    s3_state: MockS3State = gateway_env["s3_state"]
    cp: FakeControlPlane = gateway_env["cp"]

    cp.max_bytes = 100

    # 1. Content-Length > maxBytes -> 400 EntityTooLarge before upstream PUT
    over_key = "org-1/crawls/c1/over.wacz"
    over_url = str(gw_server.make_url(f"/sd/{over_key}"))
    over_payload = b"x" * 101
    over_headers = sign_sigv4_headers(
        "PUT",
        over_url,
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        body=over_payload,
    )
    async with session.put(over_url, headers=over_headers, data=over_payload) as resp:
        assert resp.status == 400
        assert "EntityTooLarge" in await resp.text()
    assert over_key not in s3_state.objects

    # 2. Chunked streaming (no Content-Length) > maxBytes -> 400 EntityTooLarge, upstream aborted
    stream_key = "org-1/crawls/c1/stream-over.wacz"
    stream_url = str(gw_server.make_url(f"/sd/{stream_key}"))
    stream_headers = sign_sigv4_headers(
        "PUT",
        stream_url,
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        unsigned_payload=True,
    )

    async def _chunked_over():
        yield b"a" * 60
        yield b"b" * 41

    async with session.put(stream_url, headers=stream_headers, data=_chunked_over()) as resp:
        assert resp.status == 400
        assert "EntityTooLarge" in await resp.text()
    assert stream_key not in s3_state.objects

    # 3. Payload <= maxBytes succeeds
    ok_key = "org-1/crawls/c1/ok.wacz"
    ok_url = str(gw_server.make_url(f"/sd/{ok_key}"))
    ok_payload = b"y" * 100
    ok_headers = sign_sigv4_headers(
        "PUT",
        ok_url,
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        body=ok_payload,
    )
    async with session.put(ok_url, headers=ok_headers, data=ok_payload) as resp:
        assert resp.status == 200
    assert s3_state.objects[ok_key] == ok_payload


@pytest.mark.asyncio
async def test_multipart_part_put_enforces_max_bytes(gateway_env: dict[str, Any]) -> None:
    gw_server: TestServer = gateway_env["gw_server"]
    session: aiohttp.ClientSession = gateway_env["session"]
    creds: GatewayCreds = gateway_env["creds"]
    s3_state: MockS3State = gateway_env["s3_state"]
    cp: FakeControlPlane = gateway_env["cp"]

    cp.max_bytes = 100
    key = "org-1/crawls/c1/mp-limit.wacz"

    init_url = str(gw_server.make_url(f"/sd/{key}?uploads"))
    init_headers = sign_sigv4_headers(
        "POST", init_url, access_key=creds.access_key, secret_key=creds.secret_key, body=b""
    )
    async with session.post(init_url, headers=init_headers, data=b"") as resp:
        assert resp.status == 200
        init_xml = await resp.text()
    ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
    upload_id = ET.fromstring(init_xml).findtext("s3:UploadId", namespaces=ns)
    assert upload_id is not None

    # Part 1 within budget (60 bytes) succeeds
    p1_url = str(gw_server.make_url(f"/sd/{key}?uploadId={upload_id}&partNumber=1"))
    p1_body = b"1" * 60
    p1_headers = sign_sigv4_headers(
        "PUT", p1_url, access_key=creds.access_key, secret_key=creds.secret_key, body=p1_body
    )
    async with session.put(p1_url, headers=p1_headers, data=p1_body) as resp:
        assert resp.status == 200
    assert s3_state.parts[("sess-1", 1)] == p1_body

    # Part 2 pushing cumulative size to 101 > 100 is rejected
    p2_url = str(gw_server.make_url(f"/sd/{key}?uploadId={upload_id}&partNumber=2"))
    p2_body = b"2" * 41
    p2_headers = sign_sigv4_headers(
        "PUT", p2_url, access_key=creds.access_key, secret_key=creds.secret_key, body=p2_body
    )
    async with session.put(p2_url, headers=p2_headers, data=p2_body) as resp:
        assert resp.status == 400
        assert "EntityTooLarge" in await resp.text()
    assert ("sess-1", 2) not in s3_state.parts
