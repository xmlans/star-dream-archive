"""Fixtures for Star Dream unit tests.

DB tests need a MongoDB at SD_TEST_MONGO_URL (default mongodb://127.0.0.1:27018).
S3 tests need a MinIO at SD_TEST_S3_ENDPOINT (default http://127.0.0.1:19000/).
Start them with:
    bash scripts/sd-dev/test-mongo.sh start
    bash scripts/sd-dev/test-minio.sh start
"""

import base64
import json
import os
import random
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace

import aiobotocore.session
import pytest_asyncio
from aiobotocore.config import AioConfig
from motor.motor_asyncio import AsyncIOMotorClient

from btrixcloud.models import S3Storage, StorageRef
from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.secrets import SecretBox
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.storage_models import StorageBackendIn
from btrixcloud.sd.storage_registry import StorageRegistry
from btrixcloud.storages import StorageOps

SD_TEST_MONGO_URL = os.environ.get("SD_TEST_MONGO_URL", "mongodb://127.0.0.1:27018")
SD_TEST_S3_ENDPOINT = os.environ.get("SD_TEST_S3_ENDPOINT", "http://127.0.0.1:19000/")
SD_TEST_S3_ACCESS_KEY = os.environ.get("SD_TEST_S3_ACCESS_KEY", "sdtest")
SD_TEST_S3_SECRET_KEY = os.environ.get("SD_TEST_S3_SECRET_KEY", "sdtest-secret-key")


@pytest_asyncio.fixture
async def mdb():
    """A fresh, empty database per test, dropped afterwards."""
    client = AsyncIOMotorClient(
        SD_TEST_MONGO_URL,
        tz_aware=True,
        uuidRepresentation="standard",
        serverSelectionTimeoutMS=3000,
    )
    try:
        await client.admin.command("ping")
    except Exception as exc:  # pylint: disable=broad-exception-caught
        client.close()
        raise RuntimeError(
            f"MongoDB not reachable at {SD_TEST_MONGO_URL}. "
            "Run: bash scripts/sd-dev/test-mongo.sh start"
        ) from exc

    name = f"sdtest_{uuid.uuid4().hex[:12]}"
    db = client[name]
    try:
        yield db
    finally:
        await client.drop_database(name)
        client.close()


@dataclass
class S3Bucket:
    """A real, empty MinIO bucket that exists for one test."""

    endpoint_url: str
    bucket: str
    access_key: str
    secret_key: str


@asynccontextmanager
async def s3_client():
    """aiobotocore client for the test MinIO."""
    session = aiobotocore.session.get_session()
    async with session.create_client(
        "s3",
        region_name="us-east-1",
        endpoint_url=SD_TEST_S3_ENDPOINT.rstrip("/"),
        aws_access_key_id=SD_TEST_S3_ACCESS_KEY,
        aws_secret_access_key=SD_TEST_S3_SECRET_KEY,
        config=AioConfig(user_agent="Star Dream AI support@xmyun.org"),
    ) as client:
        yield client


async def _create_bucket() -> S3Bucket:
    name = f"sdtest-{uuid.uuid4().hex[:12]}"
    try:
        async with s3_client() as client:
            await client.create_bucket(Bucket=name)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise RuntimeError(
            f"MinIO not reachable at {SD_TEST_S3_ENDPOINT}. "
            "Run: bash scripts/sd-dev/test-minio.sh start"
        ) from exc
    return S3Bucket(
        SD_TEST_S3_ENDPOINT, name, SD_TEST_S3_ACCESS_KEY, SD_TEST_S3_SECRET_KEY
    )


async def _drop_bucket(name: str) -> None:
    async with s3_client() as client:
        paginator = client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(Bucket=name):
            for obj in page.get("Contents", []):
                await client.delete_object(Bucket=name, Key=obj["Key"])
        await client.delete_bucket(Bucket=name)


@pytest_asyncio.fixture
async def s3_bucket():
    """One empty bucket, removed with its objects afterwards."""
    bucket = await _create_bucket()
    try:
        yield bucket
    finally:
        await _drop_bucket(bucket.bucket)


@pytest_asyncio.fixture
async def s3_bucket_factory():
    """Call to get more empty buckets; all are removed afterwards."""
    created: list[S3Bucket] = []

    async def make() -> S3Bucket:
        bucket = await _create_bucket()
        created.append(bucket)
        return bucket

    yield make
    for bucket in created:
        await _drop_bucket(bucket.bucket)


@pytest_asyncio.fixture
async def registry(mdb):
    """Registry with a random key, uncached settings and a seeded rng."""
    return StorageRegistry(
        mdb,
        SecretBox(os.urandom(32)),
        SettingsStore(mdb, ttl=0),
        AuditLog(mdb),
        rng=random.Random(7),
        cache_ttl=0,
    )


def s3_storage(bucket: S3Bucket, prefix: str = "") -> S3Storage:
    """Upstream S3Storage for a test bucket, keys under ``prefix``."""
    endpoint = bucket.endpoint_url.rstrip("/") + "/"
    url = f"{endpoint}{bucket.bucket}/{prefix}"
    return S3Storage(
        endpoint_url=url,
        endpoint_no_bucket_url=endpoint,
        access_key=bucket.access_key,
        secret_key=bucket.secret_key,
        access_endpoint_url=url,
        access_addressing_style="path",
        region="",
    )


async def put_bytes(bucket: S3Bucket, key: str, data: bytes) -> None:
    """Write an object straight into a test bucket."""
    async with s3_client() as client:
        await client.put_object(Bucket=bucket.bucket, Key=key, Body=data)


async def get_bytes(bucket: S3Bucket, key: str) -> bytes | None:
    """Object content, or None if it does not exist."""
    async with s3_client() as client:
        try:
            resp = await client.get_object(Bucket=bucket.bucket, Key=key)
        except client.exceptions.NoSuchKey:
            return None
        async with resp["Body"] as body:
            return await body.read()


async def register_bucket(registry, storage_id: str, bucket: S3Bucket, **overrides):
    """Add a registry record for a test bucket (no connection test)."""
    data = {
        "name": storage_id,
        "endpointUrl": bucket.endpoint_url,
        "bucket": bucket.bucket,
        "accessKey": bucket.access_key,
        "secretKey": bucket.secret_key,
        **overrides,
    }
    return await registry.create(StorageBackendIn(**data), storage_id=storage_id)


@pytest_asyncio.fixture
async def sd_ops(mdb, s3_bucket, tmp_path, monkeypatch):
    """StorageOps as the worker sees it: registry initialised with bucket
    ``default`` on ``s3_bucket``, caches without TTL."""
    monkeypatch.setenv("SD_SECRETS_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("DEPLOY_MODE", "docker")
    # upstream keeps these on the class; isolate tests from each other
    monkeypatch.setattr(StorageOps, "default_storages", {})
    monkeypatch.setattr(StorageOps, "default_replicas", [])
    path = tmp_path / "storages.json"
    path.write_text(
        json.dumps(
            [
                {
                    "name": "default",
                    "type": "s3",
                    "access_key": s3_bucket.access_key,
                    "secret_key": s3_bucket.secret_key,
                    "bucket_name": s3_bucket.bucket,
                    "endpoint_url": s3_bucket.endpoint_url,
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("STORAGES_JSON", str(path))
    ops = StorageOps(
        SimpleNamespace(set_default_primary_storage=lambda ref: None), None, mdb
    )
    ops.registry.cache_ttl = 0
    ops.sd_settings.ttl = 0
    await register_bucket(ops.registry, "default", s3_bucket)
    return ops


@pytest_asyncio.fixture
async def sd_org(mdb):
    """An organization document plus the fields StorageOps reads."""
    oid = uuid.uuid4()
    await mdb["organizations"].insert_one({"_id": oid, "name": "sd-test"})
    return SimpleNamespace(
        id=oid,
        storage=StorageRef(name="default"),
        customStorages={},
        storageReplicas=[],
    )
