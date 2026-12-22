"""From backend, run python -m pytest ../scripts/sd-dev/verify_storage_forms.py.

Exercises real TypeScript form builders (Node 22.18+), in-process FastAPI
routes and one worker slice. Uses only the disposable local test services.
"""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from btrixcloud.sd import storage_probe
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.storage_admin import StorageAdmin
from btrixcloud.sd.storage_api import init_sd_storage_api
from btrixcloud.sd.storage_ops_api import init_sd_storage_ops_api
from btrixcloud.sd.storage_ops_runner import StorageOpsRunner
from btrixcloud.sd.storage_ops_service import StorageOpsService
from btrixcloud.sd.storage_verify import FileChecks
from test_sd.asgi import make_client
from test_sd.conftest import (
    SD_TEST_MONGO_URL,
    SD_TEST_S3_ENDPOINT,
    get_bytes,
    put_bytes,
)

pytest_plugins = ["test_sd.conftest"]
FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
FORMS = """
import {readFileSync} from 'node:fs';
import * as forms from './src/features/sd/storage-form.ts';
const {bucket, oid} = JSON.parse(readFileSync(0, 'utf8'));
const create = forms.buildStorageCreate({
  name:'destination', provider:'minio', endpointUrl:bucket.endpoint_url,
  bucket:bucket.bucket, prefix:'', region:'', accessEndpointUrl:null,
  accessAddressingStyle:'path', role:'pool', status:'active',
  priority:0, quotaBytes:0, weight:10,
  accessKey:bucket.access_key, secretKey:bucket.secret_key,
});
const edit = forms.makeStorageEditForm(create);
const migrate = forms.buildStorageOpCreate({
  type:'migrate', source:'default', target:'destination', orgId:oid,
  deleteSourceAfterDays:0,
});
const verify = forms.buildStorageOpCreate({
  type:'verify', source:'destination', orgId:oid, kind:'deep',
});
console.log(JSON.stringify({
  create, migrate, verify,
  probe:forms.buildStorageTest(edit, 'destination'),
  update:forms.buildStorageUpdate(create, {...edit, weight:23}, false),
  policy:forms.buildOrgStoragePolicy('pinned','destination')
}));
"""


@pytest.fixture(scope="session", autouse=True)
def local_only():
    if (
        SD_TEST_MONGO_URL
        not in {
            "mongodb://127.0.0.1:27018",
            "mongodb://127.0.0.1:27018/?directConnection=true",
        }
        or SD_TEST_S3_ENDPOINT.rstrip("/") != "http://127.0.0.1:19000"
    ):
        pytest.fail("Only sd-test-mongo and sd-test-minio on loopback are supported")


@pytest.mark.asyncio
async def test_storage_forms(sd_ops, s3_bucket, s3_bucket_factory, sd_org, monkeypatch):
    destination = await s3_bucket_factory()
    result = subprocess.run(
        ["node", "--input-type=module", "-e", FORMS],
        cwd=FRONTEND,
        input=json.dumps({"bucket": vars(destination), "oid": str(sd_org.id)}),
        text=True,
        capture_output=True,
        timeout=20,
        check=True,
    )
    forms = json.loads(result.stdout)
    registry = sd_ops.registry
    mdb = registry.mdb
    await create_sd_indexes(mdb)
    await registry.settings.add_to_storage_allowlist(["127.0.0.1"])
    config = storage_probe.AioConfig
    monkeypatch.setattr(
        storage_probe,
        "AioConfig",
        lambda **kw: config(user_agent="Star Dream AI support@xmyun.org", **kw),
    )
    buckets = make_client(
        init_sd_storage_api, StorageAdmin(registry, registry.settings)
    )
    jobs = make_client(
        init_sd_storage_ops_api, StorageOpsService(mdb, registry), FileChecks(mdb)
    )
    runner = StorageOpsRunner(mdb, registry, registry.settings)
    path = "/api/sd/storages"
    created = await buckets.post(path, forms["create"])
    assert created.status_code == 200
    assert destination.secret_key not in created.text
    assert created.json()["id"] == "destination"
    assert forms["update"] == {"weight": 23}
    edited = await buckets.request("PATCH", path + "/destination", forms["update"])
    assert edited.json()["weight"] == 23
    assert not forms["probe"]["secretKey"]
    assert (await buckets.post(path + "/test", forms["probe"])).json()["ok"]
    policy = f"/api/orgs/{sd_org.id}/sd-storage-policy"
    saved = await buckets.request("PUT", policy, forms["policy"])
    assert saved.json() == (await buckets.get(policy)).json() == forms["policy"]

    key, data = f"{sd_org.id}/sample.bin", b"storage UI"
    await put_bytes(s3_bucket, key, data)
    await mdb["crawls"].insert_one(
        {
            "_id": "sample",
            "oid": sd_org.id,
            "files": [
                {
                    "filename": key,
                    "size": len(data),
                    "hash": hashlib.sha256(data).hexdigest(),
                    "storage": {"name": "default", "custom": False},
                }
            ],
        }
    )
    for action in ("migrate", "verify"):
        op = await jobs.post("/api/sd/storage-ops", forms[action])
        assert op.status_code == 200
        if action == "migrate":
            assert op.json()["deleteSourceAfterDays"] == 0
        assert await runner.run_slice() == 1
        done = (await jobs.get("/api/sd/storage-ops/" + op.json()["id"])).json()
        assert done["state"] == "complete" and done["counts"]["done"] == 1
    assert await get_bytes(destination, key) == data
    assert (await jobs.get(path + "/destination/failed-checks")).json()["total"] == 0
