import asyncio

import pytest

from btrixcloud.sd import storage_probe
from btrixcloud.sd.ssrf import EndpointPolicy
from btrixcloud.sd.storage_probe import ProbeTarget, probe_storage
from test_sd.conftest import s3_client

LOCAL = EndpointPolicy(["127.0.0.1"])


def target(s3, **overrides):
    data = {
        "endpoint_url": s3.endpoint_url,
        "bucket": s3.bucket,
        "prefix": "pre/",
        "region": "",
        "access_key": s3.access_key,
        "secret_key": s3.secret_key,
    }
    data.update(overrides)
    return ProbeTarget(**data)


@pytest.mark.asyncio
async def test_write_probe_ok_and_cleans_up(s3_bucket):
    result = await probe_storage(target(s3_bucket), LOCAL)
    assert result.ok, result
    assert [s.step for s in result.steps] == ["address", "write", "read", "delete"]

    async with s3_client() as client:
        listed = await client.list_objects_v2(
            Bucket=s3_bucket.bucket, Prefix="pre/.sd-health/"
        )
    assert listed.get("KeyCount", 0) == 0


@pytest.mark.asyncio
async def test_readonly_probe(s3_bucket):
    result = await probe_storage(target(s3_bucket), LOCAL, write=False)
    assert result.ok
    assert [s.step for s in result.steps] == ["address", "read", "list"]


@pytest.mark.asyncio
async def test_wrong_secret(s3_bucket):
    result = await probe_storage(
        target(s3_bucket, secret_key="wrong-secret-key"), LOCAL
    )
    assert not result.ok and result.error == "auth_failed"
    assert "wrong-secret-key" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_missing_bucket(s3_bucket):
    result = await probe_storage(
        target(s3_bucket, bucket="sdtest-does-not-exist"), LOCAL
    )
    assert not result.ok and result.error == "bucket_not_found"


@pytest.mark.asyncio
async def test_private_endpoint_blocked_without_allowlist(s3_bucket):
    result = await probe_storage(target(s3_bucket), EndpointPolicy())
    assert not result.ok
    assert result.error.startswith("endpoint_not_allowed:")
    assert [s.step for s in result.steps] == ["address"]


@pytest.mark.asyncio
async def test_nothing_listening():
    dead = ProbeTarget("http://127.0.0.1:1/", "bucket-x", "", "", "a", "b")
    result = await probe_storage(dead, LOCAL)
    assert not result.ok and result.error == "connect_failed"


@pytest.mark.asyncio
async def test_target_repr_hides_keys(s3_bucket):
    text = repr(target(s3_bucket))
    assert s3_bucket.secret_key not in text
    assert "access_key" not in text and "secret_key" not in text


@pytest.mark.asyncio
async def test_probe_object_deleted_even_when_read_fails(s3_bucket, monkeypatch):
    """A failing HEAD must not leave the probe object behind."""
    real = storage_probe._client

    def broken_head(tgt):
        cm = real(tgt)

        class Wrapper:
            async def __aenter__(self):
                client = await cm.__aenter__()

                async def boom(**_kw):
                    raise RuntimeError("head failed")

                client.head_object = boom
                return client

            async def __aexit__(self, *exc):
                return await cm.__aexit__(*exc)

        return Wrapper()

    monkeypatch.setattr(storage_probe, "_client", broken_head)
    result = await probe_storage(target(s3_bucket), LOCAL)
    assert not result.ok and result.error == "error:RuntimeError"
    assert [s.step for s in result.steps] == ["address", "write", "read", "delete"]
    assert result.steps[-1].ok

    async with s3_client() as client:
        listed = await client.list_objects_v2(
            Bucket=s3_bucket.bucket, Prefix="pre/.sd-health/"
        )
    assert listed.get("KeyCount", 0) == 0


@pytest.mark.asyncio
async def test_overall_timeout_is_bounded(s3_bucket, monkeypatch):
    monkeypatch.setattr(storage_probe, "TOTAL_TIMEOUT_SECONDS", 0.2)

    def slow(_tgt):
        class Wrapper:
            async def __aenter__(self):
                await asyncio.sleep(5)
                return None

            async def __aexit__(self, *exc):
                return None

        return Wrapper()

    monkeypatch.setattr(storage_probe, "_client", slow)
    result = await asyncio.wait_for(probe_storage(target(s3_bucket), LOCAL), 3)
    assert not result.ok and result.error == "timeout"


def test_s3_error_code_is_bounded_and_safe():
    from botocore.exceptions import ClientError

    from btrixcloud.sd.storage_probe import classify_error

    exc = ClientError(
        {
            "Error": {"Code": "Weird<script>" + "x" * 200},
            "ResponseMetadata": {"HTTPStatusCode": 500},
        },
        "PutObject",
    )
    code = classify_error(exc)
    assert code.startswith("s3_error:Weird")
    assert "<" not in code and len(code) <= len("s3_error:") + 64


@pytest.mark.asyncio
async def test_private_access_endpoint_blocked(s3_bucket):
    # the S3 endpoint itself is allowlisted, the signed-link host is not
    result = await probe_storage(
        target(s3_bucket, access_endpoint_url="https://169.254.169.254/files/"),
        LOCAL,
    )
    assert not result.ok
    assert result.error == "endpoint_not_allowed:address_not_allowed"
    assert [s.step for s in result.steps] == ["address"]


@pytest.mark.asyncio
async def test_access_endpoint_path_and_allowlisted_host_pass(s3_bucket):
    assert (
        await probe_storage(target(s3_bucket, access_endpoint_url="/data/"), LOCAL)
    ).ok
    policy = EndpointPolicy(["127.0.0.1", "169.254.169.254"])
    result = await probe_storage(
        target(s3_bucket, access_endpoint_url="https://169.254.169.254/files/"),
        policy,
    )
    assert result.ok
