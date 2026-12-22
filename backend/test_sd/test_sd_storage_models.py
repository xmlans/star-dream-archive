import pytest
from pydantic import ValidationError

from btrixcloud.sd.storage_models import (
    OrgStoragePolicy,
    StorageBackend,
    StorageBackendIn,
    StorageBackendUpdate,
    StorageProvider,
    guess_provider,
    split_legacy_endpoint,
)


def make_in(**overrides):
    data = {
        "name": "R2 main",
        "endpointUrl": "https://acct.r2.cloudflarestorage.com",
        "bucket": "archive",
        "accessKey": "AK",
        "secretKey": "SK",
    }
    data.update(overrides)
    return StorageBackendIn(**data)


def test_normalizes_endpoint_and_prefix():
    item = make_in(prefix="/a/b", endpointUrl="https://acct.r2.cloudflarestorage.com/")
    assert item.endpointUrl == "https://acct.r2.cloudflarestorage.com/"
    assert item.prefix == "a/b/"
    assert make_in(prefix="").prefix == ""


@pytest.mark.parametrize(
    "url",
    [
        "ftp://x.test/",
        "https://u:p@x.test/",
        "https://x.test/bucket/",
        "https://x.test/?a=1",
        "notaurl",
    ],
)
def test_bad_endpoint(url):
    with pytest.raises(ValidationError):
        make_in(endpointUrl=url)


@pytest.mark.parametrize("bucket", ["a", "-abc", "abc-", "has space", "x" * 64])
def test_bad_bucket(bucket):
    with pytest.raises(ValidationError):
        make_in(bucket=bucket)


@pytest.mark.parametrize("prefix", ["../x", "a/../b", "a//b", "a b/", "./a"])
def test_bad_prefix(prefix):
    with pytest.raises(ValidationError):
        make_in(prefix=prefix)


def test_access_endpoint():
    assert make_in(accessEndpointUrl="/data").accessEndpointUrl == "/data/"
    assert (
        make_in(accessEndpointUrl="https://cdn.example.com/files").accessEndpointUrl
        == "https://cdn.example.com/files/"
    )
    assert make_in(accessEndpointUrl="").accessEndpointUrl is None
    with pytest.raises(ValidationError):
        make_in(accessEndpointUrl="javascript:alert(1)")


def test_bounds():
    for field, value in [
        ("weight", 0),
        ("weight", 101),
        ("priority", 101),
        ("quotaBytes", -1),
    ]:
        with pytest.raises(ValidationError):
            make_in(**{field: value})
    with pytest.raises(ValidationError):
        make_in(accessKey="")


def test_keys_kept_out_of_repr():
    data = make_in(accessKey="AKIAEXAMPLE1", secretKey="very-secret-value")
    update = StorageBackendUpdate(secretKey="very-secret-value")
    for text in (repr(data), str(data), repr(update)):
        assert "very-secret-value" not in text
        assert "AKIAEXAMPLE1" not in text


def test_update_blank_keys_mean_unchanged():
    update = StorageBackendUpdate(accessKey="", secretKey="", name="New")
    dumped = update.model_dump(exclude_unset=True)
    assert dumped["accessKey"] is None and dumped["secretKey"] is None
    assert StorageBackendUpdate(prefix="x").prefix == "x/"


def test_org_policy():
    with pytest.raises(ValidationError):
        OrgStoragePolicy(mode="pinned")
    assert OrgStoragePolicy(mode="pool", storageId="r2").storageId is None
    assert OrgStoragePolicy(mode="pinned", storageId="r2").storageId == "r2"


def test_split_legacy_endpoint():
    assert split_legacy_endpoint("http://local-minio:9000/btrix-data/") == (
        "http://local-minio:9000/",
        "btrix-data",
        "",
    )
    assert split_legacy_endpoint("https://s3.amazonaws.com/b/sub/dir/") == (
        "https://s3.amazonaws.com/",
        "b",
        "sub/dir/",
    )
    with pytest.raises(ValueError):
        split_legacy_endpoint("http://local-minio:9000/")


def test_guess_provider():
    assert guess_provider("https://abc.r2.cloudflarestorage.com/") == StorageProvider.R2
    assert (
        guess_provider("https://s3.us-west-004.backblazeb2.com/") == StorageProvider.B2
    )
    assert guess_provider("https://s3.amazonaws.com/") == StorageProvider.S3
    assert guess_provider("http://local-minio:9000/") == StorageProvider.MINIO
    assert guess_provider("https://example.com/") == StorageProvider.OTHER


def test_backend_doc_roundtrip():
    backend = StorageBackend(
        id="r2",
        name="R2",
        endpointUrl="https://x.test/",
        bucket="b1",
        prefix="p/",
        accessKeyEnc="v1:a",
        secretKeyEnc="v1:b",
    )
    doc = backend.to_doc()
    assert doc["_id"] == "r2" and "id" not in doc
    assert StorageBackend.from_doc(doc) == backend
    assert backend.full_endpoint_url == "https://x.test/b1/p/"
