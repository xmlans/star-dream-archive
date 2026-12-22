import os

import pytest

from btrixcloud.sd.secrets import SecretBox
from btrixcloud.sd.storage_models import StorageBackendIn


def test_has_previous():
    assert not SecretBox(os.urandom(32)).has_previous
    assert SecretBox(os.urandom(32), previous=os.urandom(32)).has_previous


@pytest.mark.asyncio
async def test_rotation_end_to_end(registry):
    old, new = os.urandom(32), os.urandom(32)
    registry.box = SecretBox(old)
    await registry.create(
        StorageBackendIn(
            name="a",
            endpointUrl="https://s3.test/",
            bucket="bucket-a",
            accessKey="AKIAEXAMPLEKEY1234",
            secretKey="SECRETEXAMPLEVALUE5678",
        ),
        storage_id="a",
    )

    registry.box = SecretBox(new, previous=old)  # restarted with both keys
    first = await registry.reencrypt_all()
    assert (first.rewritten, first.failed, first.skipped) == (1, 0, 0)
    second = await registry.reencrypt_all()
    assert (second.rewritten, second.failed, second.skipped) == (0, 0, 0)

    registry.box = SecretBox(new)  # previous key removed
    await registry.refresh()
    assert registry.get_s3_storage("a").secret_key == "SECRETEXAMPLEVALUE5678"
