"""Phase 1A check against the local k3d deployment.

Needs: the cluster from scripts/sd-dev/k3d-up.sh, and in another terminal
    kubectl port-forward svc/local-minio 19900:9000
Run from backend/:
    uv run --group test python ../scripts/sd-dev/verify_storage.py
Uses only the test credentials from chart/values.yaml and chart/test/test.yaml
(test.yaml overrides the mongo password).
"""

import hashlib
import json
import subprocess
import sys
import time

import boto3
import requests

API = "http://127.0.0.1:30870/api"
ADMIN_EMAIL, ADMIN_PASSWORD = "admin@example.com", "PASSW0RD!"  # chart/test/test.yaml
MINIO_KEY, MINIO_SECRET = "ADMIN", "PASSW0RD"  # chart/values.yaml storages
EXTRA_BUCKETS = ["sd-pool-b", "sd-pool-c"]
# same lists as backend/test/conftest.py
FINISHED = {"canceled", "failed", "skipped_quota_reached",
            "complete", "stopped_by_user", "stopped_quota_reached"}


def check(cond, msg):
    print(("OK   " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


def no_plain_secret(resp):
    check(MINIO_SECRET not in resp.text, f"no plaintext key in {resp.request.method} {resp.url}")


def login():
    r = requests.post(
        f"{API}/auth/jwt/login",
        data={"username": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "grant_type": "password"},
        timeout=30,
    )
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def mongo_eval(js):
    out = subprocess.check_output(
        ["kubectl", "exec", "statefulset/local-mongo", "--", "mongosh", "-u", "root",
         "-p", "PASSWORD@", "--quiet", "--eval",
         f'const d=db.getSiblingDB("browsertrixcloud"); print(JSON.stringify({js}))'],
        text=True,
    )
    return json.loads(out.strip().splitlines()[-1])


def in_cluster_sha256(url):
    code = (
        "import hashlib,sys,urllib.request;"
        "h=hashlib.sha256();r=urllib.request.urlopen(sys.argv[1]);"
        "[h.update(c) for c in iter(lambda:r.read(1<<20),b'')];print(h.hexdigest())"
    )
    return subprocess.check_output(
        ["kubectl", "exec", "deploy/browsertrix-cloud-backend", "-c", "api", "--",
         "python", "-c", code, url],
        text=True,
    ).strip()


def run_crawls(headers, oid, count, tag):
    ids = []
    for i in range(count):
        r = requests.post(
            f"{API}/orgs/{oid}/crawlconfigs/",
            headers=headers,
            json={
                "runNow": True,
                "name": f"sd-verify-{tag}-{i}",
                "config": {"seeds": [{"url": "https://old.webrecorder.net/"}], "scopeType": "page"},
            },
            timeout=60,
        )
        check(r.status_code == 200, f"start crawl {tag}-{i}: {r.status_code} {r.text[:200]}")
        ids.append(r.json()["run_now_job"])
    deadline = time.time() + 1800
    pending = set(ids)
    while pending and time.time() < deadline:
        for crawl_id in list(pending):
            r = requests.get(f"{API}/orgs/{oid}/crawls/{crawl_id}/replay.json", headers=headers, timeout=60)
            if r.ok and r.json()["state"] in FINISHED:
                check(r.json()["state"] == "complete", f"crawl {crawl_id} complete")
                pending.discard(crawl_id)
        time.sleep(10)
    check(not pending, f"all {tag} crawls finished")
    return ids


def crawl_buckets(ids):
    rows = mongo_eval(
        f'd.crawls.find({{_id: {{$in: {json.dumps(ids)}}}}}, {{"files.storage.name": 1}}).toArray()'
    )
    return {row["_id"]: {f["storage"]["name"] for f in row.get("files", [])} for row in rows}


def check_replay(headers, oid, ids):
    for crawl_id in ids:
        data = requests.get(f"{API}/orgs/{oid}/crawls/{crawl_id}/replay.json", headers=headers, timeout=60).json()
        for res in data["resources"]:
            url = res["path"]
            if url.startswith("/"):
                url = "http://browsertrix-cloud-frontend.default" + url
            check(in_cluster_sha256(url) == res["hash"], f"{crawl_id} {res['name']} sha256 matches")


def main():
    headers = login()

    r = requests.get(f"{API}/sd/storages", headers=headers, timeout=30)
    r.raise_for_status()
    no_plain_secret(r)
    storages = {s["id"]: s for s in r.json()}
    check(storages.get("default", {}).get("role") == "pool", "Helm storage imported as pool bucket")
    check(storages["default"]["status"] == "active", "imported primary is active")

    s3 = boto3.client("s3", region_name="us-east-1", endpoint_url="http://127.0.0.1:19900",
                      aws_access_key_id=MINIO_KEY, aws_secret_access_key=MINIO_SECRET)
    existing = {b["Name"] for b in s3.list_buckets()["Buckets"]}
    for name in EXTRA_BUCKETS:
        if name not in existing:
            s3.create_bucket(Bucket=name)

    for name in EXTRA_BUCKETS:
        if name in storages:
            continue
        r = requests.post(f"{API}/sd/storages", headers=headers, timeout=60, json={
            "name": name, "provider": "minio", "endpointUrl": "http://local-minio:9000/",
            "bucket": name, "accessKey": MINIO_KEY, "secretKey": MINIO_SECRET,
        })
        no_plain_secret(r)
        check(r.status_code == 200, f"register {name}: {r.status_code} {r.text[:300]}")

    r = requests.post(f"{API}/sd/storages/test", headers=headers, timeout=60, json={
        "endpointUrl": "http://local-minio:9000/", "bucket": "sd-pool-b",
        "accessKey": MINIO_KEY, "secretKey": "wrong-secret-key"})
    check(r.ok and r.json()["error"] == "auth_failed", "test endpoint reports auth_failed")

    r = requests.post(f"{API}/sd/storages/test", headers=headers, timeout=60, json={
        "endpointUrl": "http://169.254.169.254/", "bucket": "metadata",
        "accessKey": "a", "secretKey": "b"})
    check(r.ok and r.json()["error"].startswith("endpoint_not_allowed"), "metadata address blocked")

    secret_names = subprocess.check_output(
        ["kubectl", "get", "secrets", "-n", "crawlers", "-o", "name"], text=True)
    for name in ["default", *EXTRA_BUCKETS]:
        check(f"secret/storage-{name}" in secret_names, f"crawler secret storage-{name} exists")

    oid = next(o["id"] for o in requests.get(f"{API}/orgs", headers=headers, timeout=30).json()["items"] if o["default"])

    spread_ids = run_crawls(headers, oid, 6, "spread")
    used = set().union(*crawl_buckets(spread_ids).values())
    check(len(used) >= 2, f"crawls spread over buckets: {sorted(used)}")

    # prefer a bucket that is locked only because it holds files: `default`
    # is also locked because every org references it
    locked_id = next((b for b in sorted(used) if b != "default"), "default")
    r = requests.patch(f"{API}/sd/storages/{locked_id}", headers=headers, timeout=60,
                       json={"bucket": "elsewhere"})
    check(r.status_code == 400 and r.json()["detail"] == "storage_locked_field",
          f"bucket {locked_id} with files keeps its location")

    for sid in ("default", "sd-pool-b"):
        r = requests.patch(f"{API}/sd/storages/{sid}", headers=headers, timeout=60, json={"quotaBytes": 1})
        check(r.ok, f"set tiny quota on {sid}")
    full_ids = run_crawls(headers, oid, 3, "watermark")
    buckets = crawl_buckets(full_ids)
    check(all(b == {"sd-pool-c"} for b in buckets.values()), f"over-watermark buckets skipped: {buckets}")
    for sid in ("default", "sd-pool-b"):
        requests.patch(f"{API}/sd/storages/{sid}", headers=headers, timeout=60, json={"quotaBytes": 0})

    check_replay(headers, oid, spread_ids + full_ids)

    r = requests.get(f"{API}/sd/storages", headers=headers, timeout=30)
    no_plain_secret(r)
    total_objects = sum(s["objectCount"] for s in r.json())
    check(total_objects >= len(spread_ids + full_ids), f"usage counted ({total_objects} objects)")
    print("phase 1A storage checks passed")


if __name__ == "__main__":
    main()
