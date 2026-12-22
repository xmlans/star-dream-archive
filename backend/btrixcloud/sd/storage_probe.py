"""Connection test for a bucket (design 2.6, 2.12).

Write mode: address check, put 16 bytes under ``<prefix>.sd-health/``, HEAD to
compare the size, delete. Read-only mode (readonly buckets): address check,
HEAD bucket, list at most one object.
"""

import asyncio
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiobotocore.session
from aiobotocore.config import AioConfig
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from .ssrf import EndpointPolicy, Resolver, UnsafeUrlError, check_url
from .storage_models import ProbeResult, ProbeStep

PROBE_DIR = ".sd-health/"
PROBE_BODY = b"stardream-probe!"  # 16 bytes
TIMEOUT_SECONDS = 10
TOTAL_TIMEOUT_SECONDS = 30  # hard cap for the whole S3 part of one probe


@dataclass
class ProbeTarget:
    """Connection parameters in plain text (never logged or returned)."""

    endpoint_url: str
    bucket: str
    prefix: str
    region: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    # public base URL for signed links; only an absolute one is checked
    access_endpoint_url: str | None = None


def classify_error(exc: BaseException) -> str:  # pylint: disable=too-many-return-statements
    """Short, user-facing error code."""
    if isinstance(exc, UnsafeUrlError):
        return f"endpoint_not_allowed:{exc.code}"
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        code = str(error.get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if (
            code
            in ("InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied", "403")
            or status == 403
        ):
            return "auth_failed"
        if code in ("NoSuchBucket", "404") or status == 404:
            return "bucket_not_found"
        # the code comes from the server: keep it short and printable
        safe = re.sub(r"[^A-Za-z0-9_.-]", "", code)[:64]
        return f"s3_error:{safe or status}"
    if isinstance(exc, (ConnectTimeoutError, ReadTimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(exc, EndpointConnectionError):
        return "connect_failed"
    return f"error:{type(exc).__name__}"


def _client(target: ProbeTarget) -> Any:
    session = aiobotocore.session.get_session()
    config = AioConfig(
        connect_timeout=TIMEOUT_SECONDS,
        read_timeout=TIMEOUT_SECONDS,
        retries={"max_attempts": 1},
        request_checksum_calculation="WHEN_REQUIRED",
        response_checksum_validation="WHEN_REQUIRED",
    )
    return session.create_client(
        "s3",
        region_name=target.region or "us-east-1",
        endpoint_url=target.endpoint_url.rstrip("/"),
        aws_access_key_id=target.access_key,
        aws_secret_access_key=target.secret_key,
        config=config,
    )


async def probe_storage(
    target: ProbeTarget,
    policy: EndpointPolicy,
    *,
    write: bool = True,
    resolver: Resolver | None = None,
) -> ProbeResult:
    """Run the probe; never raises for connection problems."""
    steps: list[ProbeStep] = []

    async def step(name: str, action: Callable[[], Awaitable[Any]]) -> bool:
        start = time.monotonic()
        try:
            await action()
            ok, error = True, None
        except Exception as exc:  # pylint: disable=broad-exception-caught
            ok, error = False, classify_error(exc)
        steps.append(
            ProbeStep(
                step=name, ok=ok, ms=int((time.monotonic() - start) * 1000), error=error
            )  # type: ignore[arg-type]
        )
        return ok

    async def check_addresses() -> None:
        await check_url(
            target.endpoint_url, policy, require_https=True, resolver=resolver
        )
        access = target.access_endpoint_url
        if access and not access.startswith("/"):
            await check_url(access, policy, require_https=True, resolver=resolver)

    if not await step("address", check_addresses):
        return _result(steps)

    key = f"{target.prefix}{PROBE_DIR}probe-{uuid.uuid4().hex}"
    expected = ["write", "read", "delete"] if write else ["read", "list"]

    async def run() -> None:
        async with _client(target) as client:
            if write:
                if await step(
                    "write",
                    lambda: client.put_object(
                        Bucket=target.bucket, Key=key, Body=PROBE_BODY
                    ),
                ):

                    async def read() -> None:
                        head = await client.head_object(Bucket=target.bucket, Key=key)
                        if head["ContentLength"] != len(PROBE_BODY):
                            raise ValueError("size mismatch")

                    # delete runs whether or not the read check passed
                    await step("read", read)
                    await step(
                        "delete",
                        lambda: client.delete_object(Bucket=target.bucket, Key=key),
                    )
            else:
                if await step("read", lambda: client.head_bucket(Bucket=target.bucket)):
                    await step(
                        "list",
                        lambda: client.list_objects_v2(
                            Bucket=target.bucket, Prefix=target.prefix, MaxKeys=1
                        ),
                    )

    try:
        await asyncio.wait_for(run(), TOTAL_TIMEOUT_SECONDS)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # timeout, or creating the client itself failed (malformed endpoint...)
        done = {s.step for s in steps}
        name = next((n for n in expected if n not in done), expected[-1])
        failed = ProbeStep(
            step=name,  # type: ignore[arg-type]
            ok=False,
            ms=0,
            error=classify_error(exc),
        )
        steps.append(failed)

    return _result(steps)


def _result(steps: list[ProbeStep]) -> ProbeResult:
    failed = next((s for s in steps if not s.ok), None)
    return ProbeResult(
        ok=failed is None, steps=steps, error=failed.error if failed else None
    )
