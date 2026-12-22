"""Offline import contract. Only Bash, gzip and temporary command doubles run."""

import gzip
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
IMPORT = ROOT / "deploy/docker/scripts/import-from-k8s.sh"
DB = "browsertrixcloud"
SHELL = os.environ.get("SD_TEST_BASH", "bash")

# Intercept both transport CLIs in the shell sourcing the import. Execute its
# actual remote Bash payload against local Mongo doubles, with synthetic env.
HARNESS = r"""
set -euo pipefail
export PATH="$PWD/bin:/usr/bin:/bin"
for tool in mongosh mongodump mongorestore; do
    [[ $(command -v "$tool") == "$PWD/bin/$tool" ]] || exit 81
done
kubectl() {
    [[ "$1 $2" == '-n example' ]] || exit 82
    shift 2
    if [[ $1 == get ]]; then
        echo discover >>events
        echo fixture-mongo
        return
    fi
    [[ "$1 $2 $3 $4 $5 $6" == 'exec -i fixture-mongo -- bash -c' ]] || exit 83
    echo export >>events
    shift 4
    if [[ $SCENARIO == uri ]]; then
        MONGO_DB_URL='mongodb://user:fake_uri_value@mongo.invalid/' "$@"
    elif [[ $SCENARIO == root ]]; then
        MONGO_INITDB_ROOT_USERNAME=source MONGO_INITDB_ROOT_PASSWORD='fake_source_value' "$@"
    else
        "$@"
    fi
}
docker() {
    [[ "$1 $2" == 'compose --project-directory' && $3 == 'compose dir' ]] || exit 84
    shift 3
    case "$*" in
        'ps --status running --services')
            echo ps >>events
            printf 'mongo\r\n%s\r\nfrontend\r\n' "$SCENARIO" ;;
        'up -d --wait --no-recreate mongo') echo start >>events ;;
        'exec -T mongo bash -c '*)
            shift 3
            MONGO_INITDB_ROOT_USERNAME=fixture MONGO_INITDB_ROOT_PASSWORD='fake_password_value' "$@" ;;
        'run --rm --no-deps migrate') echo migrate >>events ;;
        *) exit 85 ;;
    esac
}
readonly -f kubectl docker
source "$1" "${@:2}"
"""

TOOLS = r"""#!/bin/bash
set -euo pipefail
[[ $SD_DATABASE == browsertrixcloud ]] || exit 86
case ${0##*/} in
    mongosh)
        if [[ "$*" == *--nodb* ]]; then
            if [[ "$*" == *process.env.MONGO_DB_URL* ]]; then
                echo "uri: $MONGO_DB_URL"
            else
                [[ "$*" == *process.env.MONGO_INITDB_ROOT_PASSWORD* ]] || exit 87
                echo "password: $MONGO_INITDB_ROOT_PASSWORD"
            fi
        else
            [[ "$*" == *'getSiblingDB(env.SD_DATABASE)'* && "$*" == *'.auth('* ]] || exit 88
            echo "$SD_ACTION" >>events
            case "$SD_ACTION/$SCENARIO" in
                check-empty/nonempty|check-source/empty) exit 89 ;;
            esac
        fi ;;
    mongodump)
        echo "dump $*" >>events
        if [[ $SCENARIO == uri ]]; then
            [[ $(cat <&3) == "uri: $MONGO_DB_URL" ]] || exit 90
        elif [[ $SCENARIO == root ]]; then
            [[ $(cat <&3) == 'password: fake_source_value' ]] || exit 90
        fi
        if [[ $SCENARIO == corrupt ]]; then echo invalid; else echo fixture | gzip -c; fi ;;
    mongorestore)
        echo "restore $*" >>events
        [[ $(cat <&3) == 'password: fake_password_value' ]] || exit 91
        [[ $(gzip -dc) == fixture ]] || exit 92
        if [[ $SCENARIO == failed ]]; then exit 93; fi ;;
    *) exit 94 ;;
esac
"""


def run(root, scenario, *extra, success=True):
    compose = root / "compose dir"
    compose.mkdir()
    (compose / "docker-compose.yml").touch()
    if scenario != "dry":
        (compose / ".env").touch()
    (root / "bin").mkdir()
    for name in ("mongosh", "mongodump", "mongorestore"):
        tool = root / "bin" / name
        tool.write_bytes(TOOLS.encode())
        tool.chmod(0o700)
    log = root / "events"
    log.touch()
    env = {
        key: os.environ[key]
        for key in ("SYSTEMROOT", "TMP", "TEMP")
        if key in os.environ
    }
    result = subprocess.run(
        [
            SHELL,
            "--noprofile",
            "--norc",
            "-c",
            HARNESS,
            "test",
            IMPORT.as_posix(),
            "--compose-dir",
            compose.name,
            "--namespace",
            "example",
            "--archive",
            "new file.gz",
            *extra,
        ],
        env={**env, "SCENARIO": scenario},
        cwd=root,
        timeout=15,
        text=True,
        capture_output=True,
    )
    events = log.read_text().splitlines()
    assert (result.returncode == 0) is success, (result, events)
    for secret in ("fake_password_value", "fake_uri_value", "fake_source_value"):
        assert secret not in result.stdout + result.stderr + str(events)
    return result, events


def test_dry_run_without_env_or_services(tmp_path):
    result, events = run(tmp_path, "dry", "--dry-run")
    assert not events and not (tmp_path / "new file.gz").exists()
    assert f"mongodump --db {DB}" in result.stdout
    assert "ps --status running --services" in result.stdout
    assert f"--nsInclude '{DB}.*'" in result.stdout
    assert "--drop" not in result.stdout


@pytest.mark.parametrize("scenario", ["local", "uri", "root"])
def test_scoped_dump_and_authenticated_restore(tmp_path, scenario):
    extra = ("--mongo-pod", "fixture-mongo") if scenario == "uri" else ()
    result, events = run(tmp_path, scenario, *extra)
    assert "Retaining application archive at new file.gz" in result.stdout
    source = "--config=/dev/fd/3" if scenario == "uri" else "--host 127.0.0.1"
    if scenario == "root":
        source += " --username source --authenticationDatabase admin --config=/dev/fd/3"
    assert events == [
        *([] if extra else ["discover"]),
        "export",
        f"dump {source} --db {DB} --archive --gzip",
        "ps",
        "start",
        "check-empty",
        "restore --host 127.0.0.1 --username fixture --authenticationDatabase admin "
        f"--config=/dev/fd/3 --archive --gzip --stopOnError --nsInclude {DB}.* "
        f"--nsFrom {DB}.* --nsTo {DB}.*",
        "check-source",
        "migrate",
    ]
    assert gzip.decompress((tmp_path / "new file.gz").read_bytes()) == b"fixture\n"


def test_existing_archive_untouched(tmp_path):
    target = tmp_path / "new file.gz"
    target.write_bytes(b"original")
    result, events = run(tmp_path, "exists", success=False)
    assert "Refusing to overwrite" in result.stderr
    assert not events and target.read_bytes() == b"original"


@pytest.mark.parametrize(
    ("scenario", "last_step"),
    [
        ("backend", "ps"),
        ("worker", "ps"),
        ("migrate", "ps"),
        ("corrupt", "dump"),
        ("nonempty", "check-empty"),
        ("failed", "restore"),
        ("empty", "check-source"),
    ],
)
def test_failure_stops_before_next_step(tmp_path, scenario, last_step):
    _, events = run(tmp_path, scenario, success=False)
    assert events[-1].split()[0] == last_step
    assert "migrate" not in events
