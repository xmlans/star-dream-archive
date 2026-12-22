#!/usr/bin/env bash
# Copy new container log lines to one compressed file per service and day, and
# delete days older than SD_LOG_KEEP_DAYS (.env, default 365). install.sh runs
# this every hour. Read a file with: zcat logs/2026-12-31/backend.log.gz
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."

setting() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -n 1; }
project="$(setting COMPOSE_PROJECT_NAME)"
project="${project:-$(basename "$PWD")}"
keep="$(setting SD_LOG_KEEP_DAYS)"
keep="${keep:-365}"
[[ "$keep" =~ ^[1-9][0-9]*$ ]] || { echo "SD_LOG_KEEP_DAYS must be a number of days" >&2; exit 1; }

mkdir -p logs/.state
exec 9>logs/.state/lock
flock -n 9 || exit 0

today="$(date +%F)"
lines="logs/.state/lines"
trap 'rm -f "$lines"' EXIT
failed=0
ids=" "
while read -r id service; do
  ids+="$id "
  state="logs/.state/$id"
  since="$(cat "$state" 2>/dev/null || echo 0)"
  now="$(date +%s)"
  if ! docker logs --timestamps --since "$since" --until "$now" "$id" >"$lines" 2>&1; then
    echo "Could not read the logs of $service" >&2
    failed=1
    continue
  fi
  if [[ -s "$lines" ]]; then
    mkdir -p "logs/$today"
    gzip -c "$lines" >>"logs/$today/$service.log.gz"
  fi
  echo "$now" >"$state"
done < <(docker ps -a --no-trunc --filter "label=com.docker.compose.project=$project" \
  --format '{{.ID}} {{.Label "com.docker.compose.service"}}')

# Forget containers that no longer exist
for state in logs/.state/*; do
  id="$(basename "$state")"
  [[ ${#id} -ne 64 || "$ids" == *" $id "* ]] || rm -f "$state"
done

oldest="$(date -d "-$keep days" +%F)"
for day in logs/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]; do
  [[ -d "$day" && "$(basename "$day")" < "$oldest" ]] && rm -rf "$day"
done
exit "$failed"
