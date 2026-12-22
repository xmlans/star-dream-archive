#!/usr/bin/env bash
# Build the images and pack them with the install script and guide, for servers
# that are too small to build on. Packs committed files only.
# Usage: bash scripts/sd-package.sh [linux/amd64|linux/arm64]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
platform="${1:-linux/amd64}"
case "$platform" in
  linux/amd64) arch=x86_64 ;;
  linux/arm64) arch=aarch64 ;;
  *) echo "Unsupported platform: $platform" >&2; exit 1 ;;
esac
if [[ -n "$(git status --porcelain)" ]]; then
  echo "Commit your changes first" >&2
  exit 1
fi

images=(stardream-backend:latest stardream-frontend:latest stardream-agent:latest)
version="$(git log -1 --format=%cs)-$(git rev-parse --short HEAD)"
name="stardream-archive-$version-${platform#linux/}"
mkdir -p dist
work="$(mktemp -d dist/pack.XXXXXX)"
trap 'rm -rf "$work"' EXIT
top="$work/stardream-archive"
mkdir -p "$top/images" "$work/src"

# Build from committed files too, so the images match the published source.
# Without autocrlf=false, Windows would write line endings that Linux rejects.
git -c core.autocrlf=false archive HEAD backend frontend agent | tar -x -C "$work/src"
for part in backend frontend agent; do
  docker build --platform "$platform" -t "stardream-$part:latest" "$work/src/$part"
done

git -c core.autocrlf=false archive HEAD \
  LICENSE NOTICE agent/README.md agent/.env.example agent/docker-compose.yml agent/scripts \
  deploy docs/ops frontend/frontend.docker.conf.template \
  scripts/sd-backup.sh scripts/sd-restore.sh scripts/sd-mongo-common.sh |
  tar -x -C "$top"
mv "$top/deploy/package/install.sh" "$top/install.sh"
cp "$top/docs/ops/sd-deploy.zh.md" "$top/部署教程.md"
rmdir "$top/deploy/package"
printf '%s\n' "$version" >"$top/VERSION"
printf '%s\n' "$arch" >"$top/images/arch"
docker save "${images[@]}" | gzip >"$top/images/stardream-images.tar.gz"

tar -C "$work" --owner=0 --group=0 --mode='u+rwX,go+rX,go-w' -cf - stardream-archive | gzip -1 >"dist/$name.tar.gz"
(cd dist && sha256sum "$name.tar.gz" >"$name.tar.gz.sha256")
ls -l "dist/$name.tar.gz"
