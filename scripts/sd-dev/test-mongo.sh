#!/usr/bin/env bash
# Start or stop the throwaway MongoDB used by backend/test_sd (port 27018).
set -euo pipefail
NAME="sd-test-mongo"
case "${1:-start}" in
  start)
    if ! docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
      docker rm -f "$NAME" >/dev/null 2>&1 || true
      docker run -d --name "$NAME" -p 127.0.0.1:27018:27017 docker.io/library/mongo:7.0 >/dev/null
    fi
    for _ in $(seq 1 30); do
      if docker exec "$NAME" mongosh --quiet --eval 'db.runCommand({ping:1}).ok' 2>/dev/null | grep -q 1; then
        echo "mongo ready on 127.0.0.1:27018"; exit 0
      fi
      sleep 1
    done
    echo "mongo did not become ready"; exit 1
    ;;
  stop)
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    ;;
  *)
    echo "usage: $0 [start|stop]"; exit 2
    ;;
esac
