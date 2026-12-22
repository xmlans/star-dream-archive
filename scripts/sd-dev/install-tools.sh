#!/usr/bin/env bash
# Download pinned helm and k3d binaries into $SD_TOOLS_DIR/bin (Windows amd64).
set -euo pipefail
source "$(dirname "$0")/env.sh"

mkdir -p "$SD_TOOLS_DIR/bin" "$SD_TOOLS_DIR/tmp"

if ! command -v helm >/dev/null 2>&1 || ! helm version --short | grep -q "${SD_HELM_VERSION}"; then
  echo "Installing helm ${SD_HELM_VERSION}"
  curl -fsSL -A "$SD_UA" -o "$SD_TOOLS_DIR/tmp/helm.zip" \
    "https://get.helm.sh/helm-${SD_HELM_VERSION}-windows-amd64.zip"
  python -I -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extract('windows-amd64/helm.exe', sys.argv[2])" \
    "$SD_TOOLS_DIR/tmp/helm.zip" "$SD_TOOLS_DIR/tmp"
  mv -f "$SD_TOOLS_DIR/tmp/windows-amd64/helm.exe" "$SD_TOOLS_DIR/bin/helm.exe"
fi

if ! command -v k3d >/dev/null 2>&1 || ! k3d version | grep -q "${SD_K3D_VERSION}"; then
  echo "Installing k3d ${SD_K3D_VERSION}"
  curl -fsSL -A "$SD_UA" -o "$SD_TOOLS_DIR/bin/k3d.exe" \
    "https://github.com/k3d-io/k3d/releases/download/${SD_K3D_VERSION}/k3d-windows-amd64.exe"
fi

helm version --short
k3d version
