#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
k3d cluster delete "$SD_CLUSTER"
