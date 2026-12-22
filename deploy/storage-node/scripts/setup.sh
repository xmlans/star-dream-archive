#!/usr/bin/env bash
# Set up this server as S3 storage for Star Dream Archive. Safe to run again.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ $# -ne 2 ]]; then
  cat <<USAGE
Usage: scripts/setup.sh STORAGE_ADDRESS MAIN_SITE_ORIGIN

  scripts/setup.sh s3-1.example.com https://archive.example.com
  scripts/setup.sh http://10.0.0.5  https://archive.example.com   # private network, no TLS

Creates two buckets with separate keys:
  archive   crawls, uploads and published books (add it in Admin > Storage Management)
  media     book and audio files used by Calibre-Web and Audiobookshelf (rclone.conf)
USAGE
  exit 2
fi
site="${1%/}"
origin="${2%/}"
[[ "$site" =~ ^(http://|https://)?[A-Za-z0-9.:-]+$ ]] || { echo "Invalid storage address: $site" >&2; exit 2; }
[[ "$origin" =~ ^https?://[A-Za-z0-9.:-]+$ ]] || { echo "Invalid site origin: $origin" >&2; exit 2; }

hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }

umask 077
touch .env
# keep every value already in .env, so a second run never replaces a key
put() { grep -q "^$1=" .env || printf '%s=%s\n' "$1" "$2" >>.env; }
sed -i.bak -e '/^SD_STORAGE_SITE=/d' -e '/^SD_MAIN_ORIGIN=/d' .env && rm -f .env.bak
printf 'SD_STORAGE_SITE=%s\nSD_MAIN_ORIGIN=%s\n' "$site" "$origin" >>.env
put GARAGE_RPC_SECRET "$(hex 32)"
put GARAGE_ADMIN_TOKEN "$(hex 32)"
put SD_ARCHIVE_ACCESS_KEY "GK$(hex 12)"
put SD_ARCHIVE_SECRET_KEY "$(hex 32)"
put SD_MEDIA_ACCESS_KEY "GK$(hex 12)"
put SD_MEDIA_SECRET_KEY "$(hex 32)"

docker compose up -d --wait

value() { sed -n "s/^$1=//p" .env; }
garage() { docker compose exec -T garage /garage "$@"; }
media_key="$(value SD_MEDIA_ACCESS_KEY)"
garage key info "$media_key" >/dev/null 2>&1 ||
  garage key import --yes -n media "$media_key" "$(value SD_MEDIA_SECRET_KEY)" >/dev/null
garage bucket info media >/dev/null 2>&1 || garage bucket create media >/dev/null
garage bucket allow --read --write media --key "$media_key" >/dev/null

[[ "$site" == http* ]] || site="https://$site"
echo "Storage is running at $site (region us-east-1, path-style)."
echo "Buckets: archive, media. The keys are in $(pwd)/.env, readable only by you."
