#!/usr/bin/env bash
# Usage: bash scripts/sd-backup.sh NEW_DIRECTORY DATABASE docker CONTEXT CONTAINER
#        bash scripts/sd-backup.sh NEW_DIRECTORY DATABASE k8s CONTEXT NAMESPACE POD
set -euo pipefail
source "$(dirname -- "$0")/sd-mongo-common.sh"
[[ $# -ge 5 ]] || fail 'Expected NEW_DIRECTORY DATABASE and an explicit Mongo target'
out=$1
db=$2
shift 2
validate_db "$db"
select_mongo "$@"
printf '%s\n' 'Keep SD_SECRETS_KEY separately. Stop writers first. Back up object storage separately.' >&2
mkdir -- "$out"
cd -- "$out"
mongo_action check-source "$db" </dev/null
printf '%s\n' "$db" > database
mongo_action dump "$db" </dev/null > archive.gz
gzip -t archive.gz
mongo_action settings "$db" </dev/null > settings.json
[[ -s settings.json ]] || fail 'Missing settings export'
manifest > SHA256SUMS
printf '%s\n' 'Backup complete. Protect this directory as confidential.' >&2
