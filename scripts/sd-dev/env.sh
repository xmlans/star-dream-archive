#!/usr/bin/env bash
# Shared settings for Star Dream dev scripts. Source this file, don't run it.

SD_TOOLS_DIR="${SD_TOOLS_DIR:-$HOME/.sd-tools}"
SD_HELM_VERSION="v3.22.2"
SD_K3D_VERSION="v5.9.0"
SD_CLUSTER="btrix-1"
SD_UA="Star Dream AI support@xmyun.org"

SD_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SD_LOG_DIR="$SD_REPO_ROOT/.sd-logs"

export PATH="$SD_TOOLS_DIR/bin:$PATH"
mkdir -p "$SD_LOG_DIR"
