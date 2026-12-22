#!/usr/bin/env bash
# Usage: bash scripts/sd-restore.sh DIRECTORY EMPTY_DATABASE docker CONTEXT CONTAINER
#        bash scripts/sd-restore.sh DIRECTORY EMPTY_DATABASE k8s CONTEXT NAMESPACE POD
set -euo pipefail
source "$(dirname -- "$0")/sd-mongo-common.sh"
[[ $# -ge 5 ]] || fail 'Expected DIRECTORY EMPTY_DATABASE and an explicit Mongo target'
directory=$1
target=$2
shift 2
validate_db "$target"
select_mongo "$@"
cd -- "$directory"
[[ -f SHA256SUMS ]] || fail 'Backup is incomplete'
manifest | cmp - SHA256SUMS || fail 'Backup checksums do not match'
gzip -t archive.gz
db=$(<database)
validate_db "$db"
printf '%s\n' 'Keep writers stopped. Use the original SD_SECRETS_KEY and matching object storage.' >&2
mongo_action check-empty "$target" </dev/null
mongo_action restore "$db" "$target" < archive.gz
mongo_action check-source "$target" </dev/null
printf '%s\n' 'Restore complete. Check schema versions, storage references and sample replay before switching traffic.' >&2
