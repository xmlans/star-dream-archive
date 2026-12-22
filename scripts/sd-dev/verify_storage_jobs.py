"""Phase 1B destructive checks for an idle disposable k3d-btrix-1 cluster.

Run manually only after installing the test chart, applying k8s/sd-minio-b.yaml
and forwarding local-minio to 19900 and sd-minio-b to 19901 (both port 9000).
Creates persistent test crawls and buckets. Keep the second MinIO pod alive:
its storage is emptyDir. Run verify_storage.py separately for the 1A suite.
"""

import hashlib
import json
import os
import subprocess
import time
from contextlib import closing, contextmanager
from urllib.parse import urlsplit, urlunsplit

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import ClientError
from verify_storage import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    API,
    FINISHED,
    MINIO_KEY,
    MINIO_SECRET,
    check,
)

CONTEXT = "k3d-btrix-1"
WORKER = "browsertrix-cloud-sd-worker"
SRC, REP, DST = "sd-1b-src", "sd-1b-replica", "sd-1b-b"
SERVICE = "sd-minio-b"
PORTS = {"local-minio:9000": 19900, "sd-minio-b:9000": 19901}
UA = os.environ.get("SD_UA", "Star Dream AI support@xmyun.org")
SEED = "http://browsertrix-cloud-backend.default.svc.cluster.local:8000/api/settings"
OPS = "/sd/storage-ops"
STORAGES = "/sd/storages"


def kubectl(*args):
    return subprocess.run(
        ["kubectl", "--context", CONTEXT, "--namespace", "default", *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=150,
    ).stdout.strip()


def preflight():
    current = subprocess.check_output(
        ["kubectl", "config", "current-context"], text=True, timeout=10
    ).strip()
    check(current == CONTEXT, "current context is the designated k3d test cluster")
    config = json.loads(kubectl("config", "view", "--minify", "-o", "json"))
    cluster = config["clusters"][0]["cluster"]
    server = urlsplit(cluster["server"])
    check(
        server.scheme == "https"
        and server.hostname in {"127.0.0.1", "localhost", "::1"}
        and not cluster.get("proxy-url"),
        "loopback Kubernetes API",
    )
    nodes = json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
    check(
        nodes and all(n["metadata"]["name"].startswith(CONTEXT + "-") for n in nodes),
        "expected k3d nodes",
    )
    check(
        json.loads(kubectl("get", "svc", SERVICE, "-o", "json"))["spec"]["selector"]
        == {"app": SERVICE},
        "dedicated second MinIO service",
    )
    deploy = json.loads(kubectl("get", "deployment", WORKER, "-o", "json"))
    check(
        deploy["spec"]["replicas"] == deploy["status"].get("readyReplicas") == 1,
        "one ready worker before test",
    )


def mongo(expression):
    # Read the test credentials inside the pod rather than putting them in argv.
    code = (
        "const e=process.env; db.getSiblingDB('admin').auth("
        "e.MONGO_INITDB_ROOT_USERNAME,e.MONGO_INITDB_ROOT_PASSWORD);"
        "const d=db.getSiblingDB('browsertrixcloud');"
        f"print(JSON.stringify({expression}))"
    )
    out = kubectl(
        "exec",
        "statefulset/local-mongo",
        "--",
        "mongosh",
        "--quiet",
        "--norc",
        "--eval",
        code,
    )
    return json.loads(out.splitlines()[-1])


def wait_for(fn, label, timeout, interval=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            check(True, label)
            return result
        time.sleep(interval)
    raise TimeoutError(label)


def no_secret(text):
    if MINIO_SECRET in text:
        raise RuntimeError("test credentials leaked")


def request(session, path, *, method="GET", expected=200, **kwargs):
    response = session.request(
        method, API + path, timeout=90, allow_redirects=False, **kwargs
    )
    if path.startswith("/sd/"):
        no_secret(response.text)
    if response.status_code != expected:
        raise RuntimeError(
            f"{method} returned {response.status_code}, expected {expected}"
        )
    return response.json()


def s3(port):
    def set_agent(request, **_):
        request.headers["User-Agent"] = UA

    client = boto3.client(
        "s3",
        region_name="us-east-1",
        endpoint_url=f"http://127.0.0.1:{port}",
        aws_access_key_id=MINIO_KEY,
        aws_secret_access_key=MINIO_SECRET,
        config=Config(proxies={}, s3={"addressing_style": "path"}),
    )
    client.meta.events.register("before-send.s3", set_agent)
    return client


@contextmanager
def test_settings():
    previous = mongo(
        'd.sd_settings.findOne({_id:"system"}, {"storage.replicaCount":1, "storage.healthIntervalMinutes":1, "security.storageEndpointAllowlist":1})'
    )
    check(previous, "system settings exist")
    changes = {"storage.replicaCount": "all", "storage.healthIntervalMinutes": 1}
    # The allowlist must retain the test host while its registered bucket exists.
    update = {
        "$set": changes,
        "$addToSet": {"security.storageEndpointAllowlist": SERVICE},
    }
    restore = {}
    for key in changes:
        field = key.split(".")[1]
        storage = previous.get("storage", {})
        op = "$set" if field in storage else "$unset"
        restore.setdefault(op, {})[key] = storage.get(field, "")
    try:
        mongo('d.sd_settings.updateOne({_id:"system"},' + json.dumps(update) + ")")
        time.sleep(15)
        yield
    finally:
        mongo('d.sd_settings.updateOne({_id:"system"},' + json.dumps(restore) + ")")


def storages(session):
    return {s["id"]: s for s in request(session, STORAGES)}


def prepare(session, local, second):
    records = storages(session)
    for name in (SRC, REP, DST):
        client = second if name == DST else local
        endpoint = (
            "http://sd-minio-b:9000/" if name == DST else "http://local-minio:9000/"
        )
        role = "replica" if name == REP else "pool"
        if name not in {b["Name"] for b in client.list_buckets()["Buckets"]}:
            client.create_bucket(Bucket=name)
        if name not in records:
            records[name] = request(
                session,
                STORAGES,
                method="POST",
                json={
                    "name": name,
                    "bucket": name,
                    "provider": "minio",
                    "role": role,
                    "endpointUrl": endpoint,
                    "accessKey": MINIO_KEY,
                    "secretKey": MINIO_SECRET,
                },
            )
        row = records[name]
        check(
            row["id"] == row["bucket"] == name
            and row["role"] == role
            and row["endpointUrl"].rstrip("/") == endpoint.rstrip("/")
            and not row["prefix"]
            and not row["accessEndpointUrl"]
            and row["status"] == "active",
            f"expected test storage {name}",
        )
    return records[SRC]["priority"]


def owner():
    lease = mongo(
        'd.sd_locks.findOne({_id:"sd-worker",$expr:{$gt:["$expiresAt","$$NOW"]}},{owner:1})'
    )
    return lease and lease["owner"]


def check_jobs():
    wait_for(owner, "live worker lease", 90)
    names = {"storage-health", "storage-replication", "storage-ops"}

    def successful():
        rows = mongo("d.sd_worker_job_runs.find({ok:true},{_id:1}).toArray()")
        return names.issubset({r["_id"] for r in rows})

    wait_for(successful, "worker jobs succeeded", 150)
    check(
        "replicate-files-cron" not in kubectl("get", "cronjob", "-o", "name"),
        "legacy replication disabled",
    )


def run_crawls(session, org, priority):
    ids = []
    try:
        # The storage API caps priority at 100.
        request(session, f"{STORAGES}/{SRC}", method="PATCH", json={"priority": 100})
        time.sleep(12)
        for index in range(2):
            result = request(
                session,
                f"/orgs/{org}/crawlconfigs/",
                method="POST",
                json={
                    "runNow": True,
                    "name": f"sd-verify-1b-{index}",
                    "config": {"seeds": [{"url": SEED}], "scopeType": "page"},
                },
            )
            ids.append(result["run_now_job"])

        def completed():
            for cid in ids:
                state = replay(session, org, cid)["state"]
                if state not in FINISHED:
                    return False
                check(state == "complete", "fixture crawl completed")
            return True

        wait_for(completed, "both crawls finished", 1800, 10)
    finally:
        request(
            session, f"{STORAGES}/{SRC}", method="PATCH", json={"priority": priority}
        )
        time.sleep(12)
    return ids


def replay(session, org, cid):
    return request(session, f"/orgs/{org}/crawls/{cid}/replay.json")


def files_in(ids, storage):
    rows = mongo(
        "d.crawls.find({_id:{$in:" + json.dumps(ids) + "}},{files:1}).toArray()"
    )
    check(
        len(rows) == len(ids) and all(row.get("files") for row in rows),
        "crawl file records",
    )
    files = [file for row in rows for file in row["files"]]
    check(
        all(f["storage"]["name"] == storage for f in files),
        f"files stored in {storage}",
    )
    return files


def check_replay(session, org, ids, expected):
    # Preserve the signed Host while sending only to the loopback forwards.
    with requests.Session() as download:
        download.trust_env = False
        for cid in ids:
            resources = replay(session, org, cid)["resources"]
            check(resources, "nonempty replay")
            for resource in resources:
                url = urlsplit(resource["path"])
                check(
                    url.scheme == "http"
                    and url.netloc in PORTS
                    and url.path.startswith(f"/{expected}/"),
                    f"replay signed by {expected}",
                )
                target = urlunsplit(
                    ("http", f"127.0.0.1:{PORTS[url.netloc]}", url.path, url.query, "")
                )
                digest = hashlib.sha256()
                with download.get(
                    target,
                    headers={"Host": url.netloc, "User-Agent": UA},
                    stream=True,
                    timeout=60,
                    allow_redirects=False,
                ) as result:
                    check(result.status_code == 200, "replay download")
                    for chunk in result.iter_content(1 << 20):
                        digest.update(chunk)
                check(
                    digest.hexdigest() == resource["hash"].removeprefix("sha256:"),
                    "replay SHA-256",
                )


def operation(session, payload, expected="complete"):
    op = request(session, OPS, method="POST", json=payload)
    path = f"{OPS}/{op['id']}"
    if payload["type"] == "migrate":
        conflict = request(session, OPS, method="POST", json=payload, expected=409)
        check(
            conflict["detail"] == "storage_op_conflict", "concurrent migration rejected"
        )

    def finished():
        result = request(session, path)
        return result if result["state"] in {"complete", "failed", "canceled"} else None

    result = wait_for(finished, "storage operation finished", 600)
    check(result["state"] == expected, f"expected operation state {expected}")
    return result


def absent(client, key):
    try:
        client.head_object(Bucket=SRC, Key=key)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return True
        raise
    return False


def migrate(session, local, ids, org):
    files = files_in(ids, SRC)
    names = {f["filename"] for f in files}

    def replicated():
        records = mongo(
            'd.sd_file_replicas.find({storageId:"sd-1b-replica",state:"verified",deleteAfter:null},{filename:1}).toArray()'
        )
        return (
            names.issubset({row["filename"] for row in records})
            and storages(session)[REP]["replicaBytes"] > 0
        )

    wait_for(replicated, "verified replicas and nonzero usage", 300)
    result = operation(
        session,
        {
            "type": "migrate",
            "source": SRC,
            "target": DST,
            "orgId": org,
            "deleteSourceAfterDays": 0,
        },
    )
    counts = result["counts"]
    check(counts["done"] == len(files) and counts["failed"] == 0, "migration counts")
    files_in(ids, DST)
    check_replay(session, org, ids, DST)
    wait_for(
        lambda: all(absent(local, key) for key in names),
        "source objects deleted",
        660,
        10,
    )
    return files[0]


def simulate_outage(session, org, ids):
    # Scaling the Deployment to zero would destroy emptyDir. Disconnect the
    # dedicated Service instead and retain the actual MinIO data and forward.
    def switch(old, new):
        patch = [
            {"op": "test", "path": "/spec/selector/app", "value": old},
            {"op": "replace", "path": "/spec/selector/app", "value": new},
        ]
        kubectl("patch", "service", SERVICE, "--type=json", "-p", json.dumps(patch))

    path = f"{STORAGES}/{DST}/check-health"
    try:
        switch(SERVICE, "sd-minio-b-offline")
        time.sleep(5)
        for _ in range(3):
            health = request(session, path, method="POST")["storage"]["health"]
            time.sleep(2)
        check(health == "failed", "three probes detected outage")
        time.sleep(15)
        check_replay(session, org, ids, REP)
    finally:
        switch("sd-minio-b-offline", SERVICE)
    wait_for(
        lambda: request(session, path, method="POST")["probe"]["ok"],
        "probe recovered",
        90,
    )
    time.sleep(12)


def check_integrity(session, local, second, file):
    key = file["filename"]
    payload = {"type": "verify", "kind": "deep", "source": DST}
    path = f"{STORAGES}/{DST}/failed-checks"
    backup = local.get_object(Bucket=REP, Key=key)["Body"]
    with backup as stream:
        original = stream.read()
    check(
        original
        and hashlib.sha256(original).hexdigest()
        == file["hash"].removeprefix("sha256:"),
        "verified repair source before fault injection",
    )
    try:
        second.put_object(Bucket=DST, Key=key, Body=os.urandom(len(original)))
        operation(session, payload, "failed")
        failed = request(session, path)
        check(
            any(
                f["filename"] == key and f["error"] == "sha256_mismatch"
                for f in failed["items"]
            ),
            "corruption detected",
        )
    finally:
        second.put_object(Bucket=DST, Key=key, Body=original)
    operation(session, payload)
    check(request(session, path)["total"] == 0, "failures cleared after repair")


def check_takeover():
    deployment = f"deploy/{WORKER}"

    def scale(count):
        kubectl("scale", deployment, f"--replicas={count}")
        kubectl("rollout", "status", deployment, "--timeout=120s")

    try:
        scale(2)
        time.sleep(120)
        pods = json.loads(
            kubectl(
                "get",
                "pods",
                "-l",
                "role=sd-worker,app=browsertrix-cloud",
                "-o",
                "json",
            )
        )["items"]
        names = [
            p["metadata"]["name"]
            for p in pods
            if not p["metadata"].get("deletionTimestamp")
        ]
        check(
            len(names) == 2 and all(n.startswith(WORKER + "-") for n in names),
            "two test worker pods",
        )
        current = owner()
        leaders = [n for n in names if current and current.startswith(n + "-")]
        check(len(leaders) == 1, "one currently recorded leader")
        logs = {name: kubectl("logs", name, "--tail=-1") for name in names}
        for log in logs.values():
            no_secret(log)
        leader = leaders[0]
        standby = next(n for n in names if n != leader)
        check(
            "sd_worker_leader" in logs[leader] and "sd_worker_standby" in logs[standby],
            "worker roles logged",
        )
        kubectl("delete", "pod", leader, "--wait=false")
        wait_for(
            lambda: (owner() or "").startswith(standby + "-"), "standby took over", 120
        )
    finally:
        scale(1)


def main():
    preflight()
    with (
        requests.Session() as session,
        closing(s3(19900)) as local,
        closing(s3(19901)) as second,
    ):
        session.trust_env = False
        session.headers["User-Agent"] = UA
        token = request(
            session,
            "/auth/jwt/login",
            method="POST",
            data={
                "username": ADMIN_EMAIL,
                "password": ADMIN_PASSWORD,
                "grant_type": "password",
            },
        )
        session.headers["Authorization"] = f"Bearer {token['access_token']}"
        org = next(o["id"] for o in request(session, "/orgs")["items"] if o["default"])
        with test_settings():
            priority = prepare(session, local, second)
            check_jobs()
            ids = run_crawls(session, org, priority)
            file = migrate(session, local, ids, org)
            simulate_outage(session, org, ids)
            check_integrity(session, local, second, file)
            check_takeover()
            request(session, OPS)
            storages(session)
            check(True, "phase 1B storage job checks passed")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never print response bodies, credentials, raw logs or signed URLs.
        raise SystemExit(
            f"Phase 1B verification failed ({type(exc).__name__})"
        ) from None
