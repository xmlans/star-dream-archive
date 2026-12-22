"""Local S3 SigV4 upload/download proxy and crawler webhook gateway."""

from __future__ import annotations

import hashlib
import hmac
import re
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from xml.sax.saxutils import escape as xml_escape

import aiohttp
from aiohttp import web

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
STREAMING_PAYLOAD = "STREAMING-AWS4-HMAC-SHA256-PAYLOAD"
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
AMZ_DATE_RE = re.compile(r"^\d{8}T\d{6}Z$")

_AUTH_HEADER_RE = re.compile(
    r"^AWS4-HMAC-SHA256\s+"
    r"Credential=(?P<cred>[^,\s]+),\s*"
    r"SignedHeaders=(?P<signed>[^,\s]+),\s*"
    r"Signature=(?P<sig>[0-9a-fA-F]{64})\s*$"
)


class GatewayError(Exception):
    """Base gateway error."""


class LeaseRevokedError(GatewayError):
    """Control plane rejected the lease (HTTP 409)."""


class ControlPlaneGatewayClient(Protocol):
    """Subset of control-plane calls used by the gateway."""

    async def request_upload(
        self, task_id: str, lease_id: str, seq: int, key: str, *, multipart: bool
    ) -> dict[str, Any]: ...

    async def request_upload_parts(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        session_id: str,
        part_numbers: list[int],
    ) -> dict[str, Any]: ...

    async def complete_upload(
        self,
        task_id: str,
        lease_id: str,
        seq: int,
        session_id: str,
        parts: list[dict[str, Any]],
    ) -> dict[str, Any]: ...

    async def request_download(
        self, task_id: str, lease_id: str, seq: int, key: str
    ) -> dict[str, Any]: ...

    async def report_file(
        self, task_id: str, lease_id: str, seq: int, payload: dict[str, Any]
    ) -> dict[str, Any]: ...


class S3StreamTransport(Protocol):
    """Streaming HTTP transport to presigned S3 URLs."""

    async def put_stream(
        self,
        url: str,
        chunks: AsyncIterator[bytes],
        *,
        content_length: int | None = None,
        content_type: str | None = None,
    ) -> tuple[int, str]:
        """Stream request body to presigned PUT URL; returns (status, etag)."""
        ...

    async def get_stream(self, url: str) -> tuple[int, Mapping[str, str], AsyncIterator[bytes]]:
        """Stream GET response from presigned URL; returns (status, headers, chunks)."""
        ...


class AiohttpS3Transport:
    """Default S3 streaming transport backed by aiohttp.ClientSession."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session

    async def put_stream(
        self,
        url: str,
        chunks: AsyncIterator[bytes],
        *,
        content_length: int | None = None,
        content_type: str | None = None,
    ) -> tuple[int, str]:
        headers: dict[str, str] = {}
        if content_length is not None:
            headers["Content-Length"] = str(content_length)
        if content_type:
            headers["Content-Type"] = content_type
        async with self.session.put(url, data=chunks, headers=headers) as resp:
            if resp.status >= 400:
                body = await resp.text()
                raise web.HTTPBadGateway(
                    text=f"Upstream S3 PUT failed ({resp.status}): {body[:200]}"
                )
            etag = resp.headers.get("ETag", "")
            return resp.status, etag

    async def get_stream(self, url: str) -> tuple[int, Mapping[str, str], AsyncIterator[bytes]]:
        resp = await self.session.get(url)
        if resp.status >= 400:
            body = await resp.text()
            await resp.release()
            raise web.HTTPBadGateway(text=f"Upstream S3 GET failed ({resp.status}): {body[:200]}")

        async def _iter() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.content.iter_chunked(65536):
                    yield chunk
            finally:
                await resp.release()

        headers = {
            k: v
            for k, v in resp.headers.items()
            if k.lower() in ("content-length", "content-type", "etag")
        }
        return resp.status, headers, _iter()


@dataclass
class GatewayCreds:
    """Per-task ephemeral credentials and constraints."""

    task_id: str
    lease_id: str
    access_key: str
    secret_key: str
    webhook_token: str
    allowed_profile_key: str | None = None
    store_path: str = ""


class SeqCounter:
    """Monotonically increasing sequence counter per task."""

    def __init__(
        self, initial: int = 0, *, on_next: Callable[[str, int], None] | None = None
    ) -> None:
        self._seqs: dict[str, int] = {}
        self._default = initial
        self._on_next = on_next

    def set_seq(self, task_id: str, seq: int) -> None:
        cur = self._seqs.get(task_id, self._default)
        if seq > cur:
            self._seqs[task_id] = seq

    def get_seq(self, task_id: str) -> int:
        return self._seqs.get(task_id, self._default)

    def next_seq(self, task_id: str) -> int:
        nxt = self._seqs.get(task_id, self._default) + 1
        self._seqs[task_id] = nxt
        if self._on_next is not None:
            self._on_next(task_id, nxt)
        return nxt

    def clear(self, task_id: str) -> None:
        self._seqs.pop(task_id, None)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def derive_signing_key(secret_key: str, date_stamp: str, region: str, service: str) -> bytes:
    """Derive AWS SigV4 signing key."""
    k_date = _hmac_sha256(f"AWS4{secret_key}".encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def canonicalize_uri(raw_path: str) -> str:
    """Normalize URI path for SigV4 canonical request."""
    path_only = raw_path.split("?", 1)[0] or "/"
    unquoted = urllib.parse.unquote(path_only)
    return urllib.parse.quote(unquoted, safe="/~-._")


def canonicalize_query(raw_query: str, *, exclude_keys: frozenset[str] = frozenset()) -> str:
    """Build sorted SigV4 canonical query string."""
    if not raw_query:
        return ""
    pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True)
    encoded: list[tuple[str, str]] = []
    for k, v in pairs:
        if k in exclude_keys:
            continue
        ek = urllib.parse.quote(k, safe="-_.~")
        ev = urllib.parse.quote(v, safe="-_.~")
        encoded.append((ek, ev))
    encoded.sort(key=lambda item: (item[0], item[1]))
    return "&".join(f"{k}={v}" for k, v in encoded)


@dataclass(frozen=True)
class SigV4Parts:
    """Parsed SigV4 auth parameters from header or query string."""

    access_key: str
    date_stamp: str
    region: str
    service: str
    amz_date: str
    signed_headers: tuple[str, ...]
    signature: str
    is_presigned_query: bool = False


def parse_sigv4_auth(request: web.Request) -> SigV4Parts | None:
    """Extract SigV4 parameters from Authorization header or query parameters."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header:
        match = _AUTH_HEADER_RE.match(auth_header)
        if not match:
            return None
        cred_parts = match.group("cred").split("/")
        if len(cred_parts) != 5 or cred_parts[4] != "aws4_request":
            return None
        access_key, date_stamp, region, service, _ = cred_parts
        amz_date = request.headers.get("x-amz-date", "")
        if not AMZ_DATE_RE.match(amz_date) or amz_date[:8] != date_stamp:
            return None
        signed_raw = match.group("signed").lower()
        signed_headers = tuple(h for h in signed_raw.split(";") if h)
        if not signed_headers:
            return None
        return SigV4Parts(
            access_key=access_key,
            date_stamp=date_stamp,
            region=region,
            service=service,
            amz_date=amz_date,
            signed_headers=signed_headers,
            signature=match.group("sig").lower(),
            is_presigned_query=False,
        )

    query = request.query
    if query.get("X-Amz-Algorithm") == "AWS4-HMAC-SHA256":
        cred = query.get("X-Amz-Credential", "")
        cred_parts = cred.split("/")
        if len(cred_parts) != 5 or cred_parts[4] != "aws4_request":
            return None
        access_key, date_stamp, region, service, _ = cred_parts
        amz_date = query.get("X-Amz-Date", "")
        if not AMZ_DATE_RE.match(amz_date) or amz_date[:8] != date_stamp:
            return None
        signed_raw = query.get("X-Amz-SignedHeaders", "").lower()
        signed_headers = tuple(h for h in signed_raw.split(";") if h)
        sig = query.get("X-Amz-Signature", "").lower()
        if not signed_headers or not SHA256_HEX_RE.match(sig):
            return None
        return SigV4Parts(
            access_key=access_key,
            date_stamp=date_stamp,
            region=region,
            service=service,
            amz_date=amz_date,
            signed_headers=signed_headers,
            signature=sig,
            is_presigned_query=True,
        )

    return None


def verify_sigv4_request(
    request: web.Request,
    parts: SigV4Parts,
    secret_key: str,
    *,
    payload_sha256: str | None = None,
) -> bool:
    """Verify an AWS4-HMAC-SHA256 signature against ``secret_key``."""
    raw_path = request.raw_path
    raw_query = raw_path.split("?", 1)[1] if "?" in raw_path else request.query_string

    exclude = frozenset({"X-Amz-Signature"}) if parts.is_presigned_query else frozenset()
    canonical_uri = canonicalize_uri(raw_path)
    canonical_query = canonicalize_query(raw_query, exclude_keys=exclude)

    sorted_headers = sorted(set(parts.signed_headers))
    if "host" not in sorted_headers:
        return False

    header_lines: list[str] = []
    lower_headers: dict[str, list[str]] = {}
    for k, v in request.headers.items():
        lower_headers.setdefault(k.lower(), []).append(re.sub(r"\s+", " ", v.strip()))
    if "host" not in lower_headers and request.host:
        lower_headers["host"] = [request.host]

    for hname in sorted_headers:
        vals = lower_headers.get(hname)
        if not vals:
            return False
        header_lines.append(f"{hname}:{','.join(vals)}\n")

    canonical_headers = "".join(header_lines)
    signed_headers_str = ";".join(sorted_headers)

    if payload_sha256 is not None:
        hashed_payload = payload_sha256
    elif "x-amz-content-sha256" in lower_headers:
        hashed_payload = lower_headers["x-amz-content-sha256"][0]
    elif parts.is_presigned_query:
        hashed_payload = UNSIGNED_PAYLOAD
    else:
        hashed_payload = EMPTY_SHA256

    canonical_request = "\n".join(
        [
            request.method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers_str,
            hashed_payload,
        ]
    )
    scope = f"{parts.date_stamp}/{parts.region}/{parts.service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            parts.amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signing_key = derive_signing_key(secret_key, parts.date_stamp, parts.region, parts.service)
    expected_sig = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_sig, parts.signature)


def sign_sigv4_headers(
    method: str,
    url: str,
    *,
    access_key: str,
    secret_key: str,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    region: str = "us-east-1",
    service: str = "s3",
    amz_date: str | None = None,
    unsigned_payload: bool = False,
) -> dict[str, str]:
    """Build signed AWS4-HMAC-SHA256 headers for tests and S3 clients."""
    parsed = urllib.parse.urlsplit(url)
    now_dt = datetime.now(UTC)
    amz_ts = amz_date or now_dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_ts[:8]

    payload_hash = UNSIGNED_PAYLOAD if unsigned_payload else hashlib.sha256(body).hexdigest()
    hdrs: dict[str, str] = {k.lower(): v for k, v in (headers or {}).items()}
    hdrs.setdefault("host", parsed.netloc)
    hdrs["x-amz-date"] = amz_ts
    hdrs["x-amz-content-sha256"] = payload_hash

    signed_names = sorted(hdrs.keys())
    canonical_headers = "".join(
        f"{name}:{re.sub(r'\\s+', ' ', hdrs[name].strip())}\n" for name in signed_names
    )
    signed_headers_str = ";".join(signed_names)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonicalize_uri(parsed.path or "/"),
            canonicalize_query(parsed.query),
            canonical_headers,
            signed_headers_str,
            payload_hash,
        ]
    )
    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_ts,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signing_key = derive_signing_key(secret_key, date_stamp, region, service)
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out = dict(hdrs)
    out["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers_str}, Signature={signature}"
    )
    return out


def _s3_error(status: int, code: str, message: str) -> web.Response:
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Error><Code>{xml_escape(code)}</Code>"
        f"<Message>{xml_escape(message)}</Message></Error>"
    )
    return web.Response(status=status, text=body, content_type="application/xml")


def _sanitize_s3_key(raw_key: str) -> str | None:
    if "\\" in raw_key or "\\" in urllib.parse.unquote(raw_key):
        return None
    key = raw_key.lstrip("/")
    if not key or "\x00" in key:
        return None
    segments = key.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None
    return key


def _parse_complete_multipart_xml(body: bytes) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError("Invalid XML body") from exc

    parts: list[dict[str, Any]] = []
    for elem in root:
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag != "Part":
            continue
        part_num: int | None = None
        etag: str | None = None
        for child in elem:
            ctag = child.tag.rsplit("}", 1)[-1]
            if ctag == "PartNumber" and child.text:
                part_num = int(child.text.strip())
            elif ctag == "ETag" and child.text:
                etag = child.text.strip()
        if part_num is None or part_num < 1 or not etag:
            raise ValueError("Incomplete Part element")
        parts.append({"n": part_num, "etag": etag})
    if not parts:
        raise ValueError("No parts in CompleteMultipartUpload")
    parts.sort(key=lambda p: p["n"])
    return parts


class GatewayServer:
    """HTTP upload/download gateway & webhook receiver for crawler containers."""

    def __init__(
        self,
        control_plane: ControlPlaneGatewayClient,
        s3_transport: S3StreamTransport,
        *,
        seq_counter: SeqCounter | None = None,
        on_lease_revoked: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.control_plane = control_plane
        self.s3_transport = s3_transport
        self.seq_counter = seq_counter or SeqCounter()
        self.on_lease_revoked = on_lease_revoked
        self._by_access_key: dict[str, GatewayCreds] = {}
        self._by_task_id: dict[str, GatewayCreds] = {}
        self._by_webhook: dict[str, GatewayCreds] = {}
        # (task_id, upload_id) -> session_id
        self._multipart_sessions: dict[tuple[str, str], str] = {}
        # (task_id, upload_id) -> maxBytes from request_upload
        self._multipart_max_bytes: dict[tuple[str, str], int] = {}
        # (task_id, upload_id) -> {part_num: bytes_uploaded}
        self._multipart_part_bytes: dict[tuple[str, str], dict[int, int]] = {}

    def register_task(self, creds: GatewayCreds) -> None:
        """Register or update ephemeral credentials for an active task."""
        old = self._by_task_id.get(creds.task_id)
        if old is not None:
            self._by_access_key.pop(old.access_key, None)
            self._by_webhook.pop(old.webhook_token, None)
        self._by_task_id[creds.task_id] = creds
        self._by_access_key[creds.access_key] = creds
        self._by_webhook[creds.webhook_token] = creds

    def unregister_task(self, task_id: str) -> None:
        """Remove ephemeral credentials and multipart state for a task."""
        creds = self._by_task_id.pop(task_id, None)
        if creds is not None:
            self._by_access_key.pop(creds.access_key, None)
            self._by_webhook.pop(creds.webhook_token, None)
        stale = [k for k in self._multipart_sessions if k[0] == task_id]
        for k in stale:
            self._multipart_sessions.pop(k, None)
        for k in [k for k in self._multipart_max_bytes if k[0] == task_id]:
            self._multipart_max_bytes.pop(k, None)
        for k in [k for k in self._multipart_part_bytes if k[0] == task_id]:
            self._multipart_part_bytes.pop(k, None)

    def get_creds_for_task(self, task_id: str) -> GatewayCreds | None:
        return self._by_task_id.get(task_id)

    def build_app(self) -> web.Application:
        """Create the aiohttp web application."""
        app = web.Application(client_max_size=0)
        app.router.add_route("*", "/sd", self._handle_s3_root)
        app.router.add_route("*", "/sd/{key:.*}", self._handle_s3)
        app.router.add_post("/_hook/{task_token}", self._handle_webhook)
        return app

    async def _handle_s3_root(self, request: web.Request) -> web.Response:
        creds = await self._authenticate_s3(request)
        if isinstance(creds, web.Response):
            return creds
        return _s3_error(403, "AccessDenied", "ListBucket is not permitted")

    async def _authenticate_s3(
        self, request: web.Request, *, body_for_hash: bytes | None = None
    ) -> GatewayCreds | web.Response:
        parts = parse_sigv4_auth(request)
        if parts is None:
            return _s3_error(403, "AccessDenied", "Missing or malformed SigV4 auth")
        creds = self._by_access_key.get(parts.access_key)
        if creds is None:
            return _s3_error(403, "InvalidAccessKeyId", "Unknown access key")

        payload_sha256: str | None = None
        if (
            body_for_hash is not None
            and "x-amz-content-sha256" not in {k.lower() for k in request.headers}
            and not parts.is_presigned_query
        ):
            payload_sha256 = hashlib.sha256(body_for_hash).hexdigest()

        if not verify_sigv4_request(
            request, parts, creds.secret_key, payload_sha256=payload_sha256
        ):
            return _s3_error(403, "SignatureDoesNotMatch", "Request signature does not match")
        return creds

    async def _handle_s3(self, request: web.Request) -> web.StreamResponse:
        key = _sanitize_s3_key(request.match_info.get("key", ""))
        method = request.method.upper()

        # For small POST bodies (CompleteMultipartUpload), read body before verifying
        # if client omitted x-amz-content-sha256.
        body_bytes: bytes | None = None
        if method == "POST":
            body_bytes = await request.read()

        auth = await self._authenticate_s3(request, body_for_hash=body_bytes)
        if isinstance(auth, web.Response):
            return auth
        creds = auth

        if key is None:
            return _s3_error(403, "AccessDenied", "Operation not permitted on bucket root")
        prefix = creds.store_path.strip("/")
        if method in ("PUT", "POST") and (not prefix or not key.startswith(prefix + "/")):
            return _s3_error(403, "AccessDenied", "Outside task storage path")

        try:
            if method == "PUT":
                return await self._handle_put(request, creds, key)
            if method == "POST":
                assert body_bytes is not None
                return await self._handle_post(request, creds, key, body_bytes)
            if method == "GET":
                return await self._handle_get(request, creds, key)
        except LeaseRevokedError:
            if (
                self.on_lease_revoked is not None
                and self.get_creds_for_task(creds.task_id) is creds
            ):
                await self.on_lease_revoked(creds.task_id)
            return _s3_error(403, "AccessDenied", "Task lease revoked")

        return _s3_error(403, "AccessDenied", f"Method {method} is not permitted")

    async def _handle_put(
        self, request: web.Request, creds: GatewayCreds, key: str
    ) -> web.Response:
        upload_id = request.query.get("uploadId")
        part_num_raw = request.query.get("partNumber")
        declared_sha = request.headers.get("x-amz-content-sha256", "").lower()
        verify_sha = declared_sha if SHA256_HEX_RE.match(declared_sha) else None

        seq = self.seq_counter.next_seq(creds.task_id)
        part_num: int | None = None
        if upload_id is not None and part_num_raw is not None:
            try:
                part_num = int(part_num_raw)
                if part_num < 1:
                    raise ValueError("partNumber < 1")
            except ValueError:
                return _s3_error(400, "InvalidArgument", "Invalid partNumber")
            session_id = self._multipart_sessions.get((creds.task_id, upload_id), upload_id)
            resp = await self.control_plane.request_upload_parts(
                creds.task_id, creds.lease_id, seq, session_id, [part_num]
            )
            presigned_url = _extract_part_url(resp, part_num)
        elif upload_id is not None or part_num_raw is not None:
            return _s3_error(
                400, "InvalidArgument", "uploadId and partNumber must be supplied together"
            )
        else:
            resp = await self.control_plane.request_upload(
                creds.task_id, creds.lease_id, seq, key, multipart=False
            )
            presigned_url = str(resp.get("uploadUrl") or resp.get("url") or "")

        if not presigned_url:
            return _s3_error(500, "InternalError", "Missing presigned upload URL")

        raw_max_bytes = resp.get("maxBytes")
        if raw_max_bytes is None and upload_id is not None:
            raw_max_bytes = self._multipart_max_bytes.get((creds.task_id, upload_id))
        max_bytes = (
            raw_max_bytes
            if isinstance(raw_max_bytes, int)
            and not isinstance(raw_max_bytes, bool)
            and raw_max_bytes > 0
            else None
        )
        effective_max: int | None = max_bytes
        if max_bytes is not None and upload_id is not None and part_num is not None:
            part_sizes = self._multipart_part_bytes.get((creds.task_id, upload_id), {})
            other_bytes = sum(sz for p, sz in part_sizes.items() if p != part_num)
            effective_max = max_bytes - other_bytes
            if effective_max <= 0:
                return _s3_error(400, "EntityTooLarge", "Payload exceeds maxBytes")
        if (
            effective_max is not None
            and request.content_length is not None
            and request.content_length > effective_max
        ):
            return _s3_error(400, "EntityTooLarge", "Payload exceeds maxBytes")

        hasher = hashlib.sha256() if verify_sha else None
        mismatch = False
        too_large = False
        total_bytes = 0

        async def _stream_body() -> AsyncIterator[bytes]:
            nonlocal mismatch, too_large, total_bytes
            # Hold the last chunk until verified so a rejected body cannot
            # complete a Content-Length PUT on the upstream connection.
            pending = b""
            async for chunk in request.content.iter_chunked(65536):
                total_bytes += len(chunk)
                if effective_max is not None and total_bytes > effective_max:
                    too_large = True
                    raise ValueError("Payload exceeds maxBytes")
                if hasher is None and effective_max is None:
                    yield chunk
                    continue
                if hasher is not None:
                    hasher.update(chunk)
                if pending:
                    yield pending
                pending = chunk
            if hasher is not None and hasher.hexdigest() != verify_sha:
                mismatch = True
                raise ValueError("x-amz-content-sha256 mismatch")
            if pending:
                yield pending

        try:
            _, etag = await self.s3_transport.put_stream(
                presigned_url,
                _stream_body(),
                content_length=request.content_length,
                content_type=request.headers.get("Content-Type"),
            )
        except (ValueError, aiohttp.ClientConnectionError) as exc:
            if too_large:
                return _s3_error(400, "EntityTooLarge", "Payload exceeds maxBytes")
            if mismatch:
                return _s3_error(400, "XAmzContentSHA256Mismatch", "Streamed payload hash mismatch")
            raise web.HTTPBadGateway(text="Upstream upload failed") from exc

        if upload_id is not None and part_num is not None:
            self._multipart_part_bytes.setdefault((creds.task_id, upload_id), {})[part_num] = (
                total_bytes
            )

        headers = {"ETag": etag} if etag else {}
        return web.Response(status=200, headers=headers)

    async def _handle_post(
        self, request: web.Request, creds: GatewayCreds, key: str, body: bytes
    ) -> web.Response:
        if "uploads" in request.query:
            seq = self.seq_counter.next_seq(creds.task_id)
            resp = await self.control_plane.request_upload(
                creds.task_id, creds.lease_id, seq, key, multipart=True
            )
            session_id = str(resp.get("sessionId") or "")
            upload_id = str(resp.get("uploadId") or session_id)
            if not upload_id:
                return _s3_error(500, "InternalError", "Missing UploadId")
            if session_id:
                self._multipart_sessions[(creds.task_id, upload_id)] = session_id
            raw_max_bytes = resp.get("maxBytes")
            if (
                isinstance(raw_max_bytes, int)
                and not isinstance(raw_max_bytes, bool)
                and raw_max_bytes > 0
            ):
                self._multipart_max_bytes[(creds.task_id, upload_id)] = raw_max_bytes
            xml_body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<InitiateMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                "<Bucket>sd</Bucket>"
                f"<Key>{xml_escape(key)}</Key>"
                f"<UploadId>{xml_escape(upload_id)}</UploadId>"
                "</InitiateMultipartUploadResult>"
            )
            return web.Response(status=200, text=xml_body, content_type="application/xml")

        complete_upload_id = request.query.get("uploadId")
        if complete_upload_id:
            try:
                parts = _parse_complete_multipart_xml(body)
            except ValueError as exc:
                return _s3_error(400, "MalformedXML", str(exc))
            session_id = self._multipart_sessions.get(
                (creds.task_id, complete_upload_id), complete_upload_id
            )
            seq = self.seq_counter.next_seq(creds.task_id)
            resp = await self.control_plane.complete_upload(
                creds.task_id, creds.lease_id, seq, session_id, parts
            )
            self._multipart_sessions.pop((creds.task_id, complete_upload_id), None)
            self._multipart_max_bytes.pop((creds.task_id, complete_upload_id), None)
            self._multipart_part_bytes.pop((creds.task_id, complete_upload_id), None)
            etag = str(resp.get("etag") or resp.get("ETag") or "")
            xml_body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<CompleteMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                f"<Location>/sd/{xml_escape(key)}</Location>"
                "<Bucket>sd</Bucket>"
                f"<Key>{xml_escape(key)}</Key>"
                f"<ETag>{xml_escape(etag)}</ETag>"
                "</CompleteMultipartUploadResult>"
            )
            return web.Response(status=200, text=xml_body, content_type="application/xml")

        return _s3_error(403, "AccessDenied", "Unsupported POST operation")

    async def _handle_get(
        self, request: web.Request, creds: GatewayCreds, key: str
    ) -> web.StreamResponse:
        if not creds.allowed_profile_key or key != creds.allowed_profile_key:
            return _s3_error(403, "AccessDenied", "GET is only permitted for task profileKey")
        seq = self.seq_counter.next_seq(creds.task_id)
        resp = await self.control_plane.request_download(creds.task_id, creds.lease_id, seq, key)
        presigned_url = str(resp.get("url") or "")
        if not presigned_url:
            return _s3_error(404, "NoSuchKey", "Profile object unavailable")

        status, upstream_headers, chunks = await self.s3_transport.get_stream(presigned_url)
        response = web.StreamResponse(status=status, headers=upstream_headers)
        await response.prepare(request)
        async for chunk in chunks:
            await response.write(chunk)
        await response.write_eof()
        return response

    async def _handle_webhook(self, request: web.Request) -> web.Response:
        token = request.match_info.get("task_token", "")
        creds = self._by_webhook.get(token)
        if creds is None:
            return web.json_response({"detail": "invalid_webhook_token"}, status=403)
        try:
            data = await request.json()
        except Exception:  # pylint: disable=broad-except
            return web.json_response({"detail": "invalid_json"}, status=400)
        if not isinstance(data, dict):
            return web.json_response({"detail": "invalid_payload"}, status=400)

        prefix = creds.store_path.strip("/")
        raw_key: str | None = None
        raw_key_field = data.get("key")
        raw_filename_field = data.get("filename")
        raw_path_field = data.get("path")
        if isinstance(raw_key_field, str) and raw_key_field:
            raw_key = raw_key_field
        elif isinstance(raw_filename_field, str) and raw_filename_field:
            try:
                parsed = urllib.parse.urlsplit(raw_filename_field)
                if parsed.scheme or parsed.netloc:
                    # urlsplit validates the port only when the property is read.
                    _ = parsed.port
                    if (
                        parsed.scheme in ("http", "https")
                        and parsed.hostname
                        and parsed.path.startswith("/sd/")
                    ):
                        raw_key = urllib.parse.unquote(
                            parsed.path.removeprefix("/sd/"), errors="strict"
                        )
            except ValueError:
                return web.json_response({"detail": "invalid_key"}, status=400)
            if not parsed.scheme and not parsed.netloc:
                if raw_filename_field.startswith("//"):
                    return web.json_response({"detail": "invalid_key"}, status=400)
                fname = raw_filename_field.lstrip("/")
                if prefix and not fname.startswith(prefix + "/"):
                    raw_key = f"{prefix}/{fname}"
                else:
                    raw_key = fname
        elif isinstance(raw_path_field, str) and raw_path_field:
            path_rel = raw_path_field.lstrip("/")
            if prefix and not path_rel.startswith(prefix + "/"):
                raw_key = f"{prefix}/{path_rel}"
            else:
                raw_key = path_rel

        key = _sanitize_s3_key(str(raw_key or ""))
        if not key or (prefix and not key.startswith(prefix + "/")):
            return web.json_response({"detail": "invalid_key"}, status=400)

        try:
            value = data["size"]
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError("expected integer byte count")
            size = int(value)
            if size < 0:
                raise ValueError("negative size")
        except (KeyError, TypeError, ValueError):
            return web.json_response({"detail": "invalid_size"}, status=400)

        file_hash = str(data.get("hash") or "").strip().lower()
        if not SHA256_HEX_RE.match(file_hash):
            return web.json_response({"detail": "invalid_hash"}, status=400)

        seq = self.seq_counter.next_seq(creds.task_id)
        try:
            await self.control_plane.report_file(
                creds.task_id,
                creds.lease_id,
                seq,
                {"key": key, "size": size, "hash": file_hash},
            )
        except LeaseRevokedError:
            if (
                self.on_lease_revoked is not None
                and self.get_creds_for_task(creds.task_id) is creds
            ):
                await self.on_lease_revoked(creds.task_id)
            return web.json_response({"detail": "lease_revoked"}, status=409)
        return web.json_response({"ok": True})


def _extract_part_url(resp: Mapping[str, Any], part_num: int) -> str:
    urls = resp.get("urls") or resp.get("parts")
    if isinstance(urls, Mapping):
        return str(urls.get(str(part_num)) or urls.get(part_num) or "")
    if isinstance(urls, list):
        for item in urls:
            if isinstance(item, Mapping) and (
                item.get("partNumber") == part_num or item.get("n") == part_num
            ):
                return str(item.get("url") or "")
    return str(resp.get("url") or resp.get("uploadUrl") or "")
