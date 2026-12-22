"""Opt-in Mongo backup, upgrade and restore using local disposable databases."""

import asyncio
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import pytest

from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.migrations import get_sd_version, run_sd_migrations, set_sd_version
from test_sd.conftest import SD_TEST_MONGO_URL

pytest_plugins = ["test_sd.conftest"]
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session", autouse=True)
def isolated():
    assert SD_TEST_MONGO_URL == "mongodb://127.0.0.1:27018/?directConnection=true"
    assert os.environ["SD_TEST_MONGO_CONTAINER"] == "sd-test-mongo"


@pytest.mark.asyncio
async def test_backup_upgrade_restore(mdb, tmp_path):
    shell = os.environ.get("SD_TEST_BASH", "bash")
    target = "sdtest_" + uuid4().hex[:12]
    destination = mdb.client[target]
    backup = tmp_path / "snapshot"

    async def run(action, database, success=True):
        proc = await asyncio.create_subprocess_exec(
            shell,
            "--noprofile",
            "--norc",
            f"scripts/sd-{action}.sh",
            backup.as_posix(),
            database,
            "docker",
            "desktop-linux",
            "sd-test-mongo",
            cwd=ROOT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        assert (proc.returncode == 0) == success, (out, err)
        return err

    await set_sd_version(mdb, 3)
    await mdb.sd_settings.insert_many(
        [
            {"_id": "system", "name": "before"},
            {
                "_id": "media_services",
                "ebook": "https://books.example.test/",
                "audiobook": "/listen/",
            },
        ]
    )
    oid = uuid4()
    await mdb.organizations.insert_one({"_id": oid, "name": "before"})
    await mdb.organizations.create_index("name", unique=True)
    media_id = uuid4()
    await mdb.sd_media_files.insert_one(
        {
            "_id": media_id,
            "oid": oid,
            "kind": "ebook",
            "format": "pdf",
            "filename": f"{oid}/media/{media_id.hex}",
            "size": 12,
            "hash": "a" * 64,
            "storage": {"name": "default", "custom": False},
            "publication": {
                "title": "Backup Book",
                "authors": ["Alice"],
                "description": "",
                "public": False,
                "allowDownload": False,
            },
        }
    )
    await create_sd_indexes(mdb)
    await run("backup", mdb.name)
    assert json.loads((backup / "settings.json").read_text(encoding="utf-8")) == [
        {
            "_id": "media_services",
            "ebook": "https://books.example.test/",
            "audiobook": "/listen/",
        },
        {"_id": "system", "name": "before"},
    ]
    assert await run_sd_migrations(mdb) == [4]
    await create_sd_indexes(mdb)
    await mdb.organizations.update_one({"_id": oid}, {"$set": {"name": "after"}})
    assert await get_sd_version(mdb) == 4
    assert target not in await mdb.client.list_database_names()
    try:
        await run("restore", target)
        assert await get_sd_version(destination) == 3
        assert (await destination.organizations.find_one({"_id": oid}))[
            "name"
        ] == "before"
        assert (await destination.organizations.index_information())["name_1"]["unique"]
        assert (await destination.sd_settings.find_one({"_id": "system"}))[
            "name"
        ] == "before"
        assert await destination.sd_settings.find_one({"_id": "media_services"}) == {
            "_id": "media_services",
            "ebook": "https://books.example.test/",
            "audiobook": "/listen/",
        }
        restored_media = await destination.sd_media_files.find_one({"_id": media_id})
        assert restored_media is not None
        assert restored_media["publication"]["title"] == "Backup Book"
        assert (await destination.sd_media_files.index_information())[
            "sd_media_content"
        ]["unique"]
        assert b"nonempty" in await run("restore", target, False)
        assert (await mdb.organizations.find_one({"_id": oid}))["name"] == "after"
        (backup / "settings.json").write_text("[]", encoding="utf-8")
        assert b"checksums" in await run("restore", target, False)
    finally:
        await mdb.client.drop_database(target)


def test_authenticated_database(tmp_path):
    """Exercise Mongo tooling with root authentication and a fresh, offline server."""
    image = os.environ.get("SD_TEST_MONGO_IMAGE")
    if not image:
        pytest.skip("Set SD_TEST_MONGO_IMAGE to the local Mongo 7 image ID")
    assert re.fullmatch("sha256:[0-9a-f]{64}", image)
    docker = ["docker", "--context", "desktop-linux"]
    name = "sdtest-auth-" + uuid4().hex
    password = secrets.token_hex(24) + " #:/@'\""
    env = dict(
        os.environ,
        MONGO_INITDB_ROOT_USERNAME="sd_test_root",
        MONGO_INITDB_ROOT_PASSWORD=password,
    )
    cid = subprocess.check_output(
        [
            *docker,
            "run",
            "--rm",
            "--detach",
            "--pull=never",
            "--network",
            "none",
            "--name",
            name,
            "--tmpfs",
            "/data/db:rw,size=512m",
            "--tmpfs",
            "/data/configdb:rw,size=32m",
            "-e",
            "MONGO_INITDB_ROOT_USERNAME",
            "-e",
            "MONGO_INITDB_ROOT_PASSWORD",
            "--entrypoint",
            "mongod",
            image,
            "--bind_ip",
            "127.0.0.1",
            "--auth",
            "--wiredTigerCacheSizeGB",
            "0.25",
        ],
        env=env,
        text=True,
    ).strip()
    assert re.fullmatch("[0-9a-f]{64}", cid)
    backup = tmp_path / "auth"
    source = "sdtest_" + uuid4().hex[:12]
    target = "sdtest_" + uuid4().hex[:12]
    shell = os.environ.get("SD_TEST_BASH", "bash")

    def mongo(code):
        return subprocess.run(
            [
                *docker,
                "exec",
                cid,
                "mongosh",
                "--norc",
                "--quiet",
                "--host",
                "127.0.0.1",
                "--eval",
                code,
            ],
            capture_output=True,
            text=True,
            timeout=12,
        )

    def script(action, db):
        return subprocess.run(
            [
                shell,
                "--noprofile",
                "--norc",
                f"scripts/sd-{action}.sh",
                backup.as_posix(),
                db,
                "docker",
                "desktop-linux",
                cid,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=40,
        )

    try:
        for _ in range(10):
            if mongo("db.adminCommand({ping:1})").returncode == 0:
                break
            time.sleep(0.2)
        else:
            pytest.fail("isolated mongod did not start")
        auth = """
        const admin = db.getSiblingDB("admin");
        const user=process.env.MONGO_INITDB_ROOT_USERNAME;
        const pwd=process.env.MONGO_INITDB_ROOT_PASSWORD;
        """
        login = "admin.auth(user,pwd);"
        setup = mongo(
            auth
            + 'admin.createUser({user,pwd,roles:["root"]});'
            + login
            + f'db.getSiblingDB("{source}").sd_settings.insertOne({{_id:"branding",siteName:"Archived"}})'
        )
        assert setup.returncode == 0, setup.stderr
        assert (
            mongo(f'db.getSiblingDB("{source}").sd_settings.findOne()').returncode != 0
        )
        for action, db in [("backup", source), ("restore", target)]:
            result = script(action, db)
            assert password not in result.stdout + result.stderr
            assert result.returncode == 0, result.stderr
        check = mongo(
            auth
            + login
            + f'print(db.getSiblingDB("{target}").sd_settings.findOne().siteName)'
        )
        assert check.returncode == 0 and check.stdout.strip() == "Archived"
        assert all(
            password.encode() not in file.read_bytes() for file in backup.iterdir()
        )
    finally:
        subprocess.run([*docker, "stop", "--time", "10", cid], check=True, timeout=25)
