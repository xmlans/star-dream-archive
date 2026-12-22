#!/usr/bin/env bash
# Prepare this host for docker-compose.media.yml. Safe to run again.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
[[ -f .env ]] || { echo "Run ./scripts/gen-env.sh first." >&2; exit 1; }

value() { sed -n "s/^$1=//p" .env | tail -n1; }
mount="$(value SD_MEDIA_MOUNT)"; mount="${mount:-/srv/sd-media}"
library="$(value SD_CALIBRE_LIBRARY)"; library="${library:-./calibre-library}"
uid="$(value SD_MEDIA_UID)"; uid="${uid:-1000}"
gid="$(value SD_MEDIA_GID)"; gid="${gid:-1000}"

[[ -e /dev/fuse ]] || { echo "This host has no /dev/fuse." >&2; exit 1; }

# Locked while nothing is mounted there, so an app cannot fill the local disk.
if ! grep -q " $mount/storage fuse" /proc/mounts; then
  mkdir -p "$mount/storage"
  chattr -i "$mount/storage" 2>/dev/null || true
  chown root:root "$mount" "$mount/storage"
  chmod 555 "$mount/storage"
  chattr +i "$mount/storage" 2>/dev/null || true
fi

if [[ ! -f rclone.conf ]]; then
  (umask 077; cp rclone.conf.example rclone.conf)
  echo "Created rclone.conf: put your storage servers and their media keys in it."
fi

mkdir -p "$library"
if [[ ! -f "$library/metadata.db" ]]; then
  # the empty library that Calibre-Web ships in its source
  tmp="$(mktemp)"
  trap 'rm -f "$tmp"' EXIT
  curl -fsSL -A "Star Dream AI support@xmyun.org" -o "$tmp" \
    https://raw.githubusercontent.com/janeczku/calibre-web/0.6.28/library/metadata.db
  echo "fac2f7e37ef4bc0fb2955e9a3f612604707d4ef573af5c28bd7a8369339f4bd4  $tmp" | sha256sum -c --quiet
  install -m 644 "$tmp" "$library/metadata.db"
  echo "Created an empty Calibre library in $library."
fi
chown -R "$uid:$gid" "$library"
echo "Ready."
