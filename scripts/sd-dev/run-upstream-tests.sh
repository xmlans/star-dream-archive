#!/usr/bin/env bash
# Run upstream backend tests against the k3d deployment. Extra args go to pytest
# (paths relative to backend/, e.g. ./test/test_uploads.py); default: ./test/
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$SD_REPO_ROOT/backend"

uv sync --group test --python 3.13

if [ -f .venv/Scripts/python.exe ] && [ ! -f .venv/Scripts/python3.exe ]; then
  cp .venv/Scripts/python.exe .venv/Scripts/python3.exe
fi

export ECHO_SERVER_HOST_URL="http://host.k3d.internal:18080"
# unit tests run on this machine and build StorageOps, which needs a key:
# the TEST-ONLY key from chart/test/test.yaml
export SD_SECRETS_KEY="${SD_SECRETS_KEY:-c3RhcmRyZWFtLXRlc3Qta2V5LTAxMjM0NTY3ODlhYmM=}"
STAMP="$(date +%Y%m%d-%H%M%S)"
LOG="$SD_LOG_DIR/upstream-tests-$STAMP.log"

set +e
uv run pytest -vv "${@:-./test/}" -p no:cacheprovider 2>&1 | tee "$LOG"
STATUS=${PIPESTATUS[0]}
set -e

echo "pytest exit status: $STATUS (log: $LOG)"
grep -E "^(FAILED|ERROR) " "$LOG" > "$SD_LOG_DIR/upstream-failures-$STAMP.txt" || true
exit "$STATUS"
