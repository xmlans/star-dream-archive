#!/usr/bin/env bash
# Throwaway MinIO for Star Dream unit tests (127.0.0.1:19000).
# Credentials are test-only and match backend/test_sd/conftest.py.
set -euo pipefail
NAME=sd-test-minio
IMAGE=docker.io/webrecorder/minio:RELEASE.2022-10-24T18-35-07Z  # same image as the Helm chart

case "${1:-start}" in
  start)
    if ! docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
      docker rm -f "$NAME" >/dev/null 2>&1 || true
      docker run -d --name "$NAME" -p 127.0.0.1:19000:9000 \
        -e MINIO_ROOT_USER=sdtest -e MINIO_ROOT_PASSWORD=sdtest-secret-key \
        "$IMAGE" server /data >/dev/null
    fi
    for _ in $(seq 1 30); do
      if curl -A "Star Dream AI support@xmyun.org" -fsS http://127.0.0.1:19000/minio/health/live >/dev/null 2>&1; then
        echo "minio ready on 127.0.0.1:19000"; exit 0
      fi
      sleep 1
    done
    echo "minio did not become ready"; exit 1
    ;;
  stop)
    docker rm -f "$NAME"
    ;;
esac
