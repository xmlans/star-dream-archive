import pytest
from kubernetes_asyncio.client.exceptions import ApiException

from btrixcloud.models import S3Storage
from btrixcloud.sd.storage_k8s import StorageSecretSync
from btrixcloud.sd.storage_models import StorageBackend


class FakeCustomApi:
    def __init__(self, items_by_plural):
        self.items_by_plural = items_by_plural
        self.calls = []

    async def list_namespaced_custom_object(self, **kwargs):
        self.calls.append(kwargs)
        return {"items": self.items_by_plural.get(kwargs["plural"], [])}


class FakeCoreApi:
    def __init__(self, missing=False):
        self.missing = missing
        self.deleted = []

    async def delete_namespaced_secret(self, name, namespace):
        if self.missing:
            raise ApiException(status=404)
        self.deleted.append((name, namespace))


class FakeCrawlManager:
    def __init__(self, items_by_plural=None, missing=False):
        self.namespace = "crawlers"
        self.written = []
        self.custom_api = FakeCustomApi(items_by_plural or {})
        self.core_api = FakeCoreApi(missing)

    async def add_org_storage(self, storage, string_data, oid):
        self.written.append((storage.get_storage_secret_name(oid), dict(string_data)))


def backend():
    return StorageBackend(
        id="r2",
        name="R2",
        provider="r2",
        endpointUrl="https://x.test/",
        bucket="b",
        accessKeyEnc="v1:a",
        secretKeyEnc="v1:b",
    )


def s3(secret="SK"):
    return S3Storage(
        endpoint_url="https://x.test/b/",
        endpoint_no_bucket_url="https://x.test/",
        access_key="AK",
        secret_key=secret,
        access_endpoint_url="https://x.test/b/",
        region="auto",
    )


@pytest.mark.asyncio
async def test_secret_contents_match_helm_template():
    manager = FakeCrawlManager()
    await StorageSecretSync(manager).ensure(backend(), s3())
    name, data = manager.written[0]
    assert name == "storage-r2"
    assert data == {
        "TYPE": "s3",
        "STORE_ACCESS_KEY": "AK",
        "STORE_SECRET_KEY": "SK",
        "STORE_ENDPOINT_URL": "https://x.test/b/",
        "STORE_ENDPOINT_NO_BUCKET_URL": "https://x.test/",
        "STORE_REGION": "auto",
        "STORE_S3_PROVIDER": "Cloudflare",
    }


@pytest.mark.asyncio
async def test_writes_once_per_minute_unless_changed_or_forced():
    now = [0.0]
    manager = FakeCrawlManager()
    sync = StorageSecretSync(manager, clock=lambda: now[0])
    assert await sync.ensure(backend(), s3()) is True
    assert await sync.ensure(backend(), s3()) is False
    assert await sync.ensure(backend(), s3(secret="SK2")) is True
    assert await sync.ensure(backend(), s3(secret="SK2"), force=True) is True
    now[0] = 61
    assert await sync.ensure(backend(), s3(secret="SK2")) is True
    assert len(manager.written) == 4


@pytest.mark.asyncio
async def test_jobs_using():
    manager = FakeCrawlManager({"profilejobs": [{"metadata": {"name": "p"}}]})
    sync = StorageSecretSync(manager)
    assert await sync.jobs_using("r2") is True
    assert manager.custom_api.calls[0]["label_selector"] == "btrix.storage=r2"
    assert await StorageSecretSync(FakeCrawlManager()).jobs_using("r2") is False


@pytest.mark.asyncio
async def test_remove_ignores_missing():
    manager = FakeCrawlManager()
    await StorageSecretSync(manager).remove("r2")
    assert manager.core_api.deleted == [("storage-r2", "crawlers")]
    await StorageSecretSync(FakeCrawlManager(missing=True)).remove("r2")


@pytest.mark.asyncio
async def test_ensure_all_keeps_going_when_one_bucket_fails():
    class FlakyCrawlManager(FakeCrawlManager):
        async def add_org_storage(self, storage, string_data, oid):
            if storage.name == "bad":
                raise RuntimeError("api down")
            await super().add_org_storage(storage, string_data, oid)

    class Registry:
        def cached_backends(self):
            return [
                backend().model_copy(update={"id": "bad"}),
                backend().model_copy(update={"id": "good"}),
            ]

        def get_s3_storage(self, storage_id):
            return s3()

    manager = FlakyCrawlManager()
    written = await StorageSecretSync(manager).ensure_all(Registry())
    assert written == 1
    assert [name for name, _ in manager.written] == ["storage-good"]
