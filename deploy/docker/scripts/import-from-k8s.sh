#!/usr/bin/env bash
# Export MongoDB from a Kubernetes Star Dream / Browsertrix deployment and
# restore it into the Docker Compose mongo service.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_COMPOSE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
source "${SCRIPT_DIR}/../../../scripts/sd-mongo-common.sh"
DB=browsertrixcloud

DRY_RUN=0
NAMESPACE="default"
MONGO_POD=""
COMPOSE_DIR="$DEFAULT_COMPOSE_DIR"
ARCHIVE_PATH=""
KEEP_ARCHIVE=0

usage() {
  cat <<EOF
Usage: $0 [options]

Options:
  --namespace NAME    Kubernetes namespace (default: default)
  --mongo-pod NAME    Kubernetes MongoDB pod name (auto-discovered if omitted)
  --compose-dir DIR   Path to deploy/docker directory (default: ${DEFAULT_COMPOSE_DIR})
  --archive PATH      New file for the application database archive (never overwritten)
  --keep-archive      Do not delete temporary archive after restore
  --dry-run           Print planned commands without modifying cluster or containers
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --namespace|-n)
      if [[ $# -lt 2 ]]; then
        echo "Missing value for $1" >&2
        exit 1
      fi
      NAMESPACE="$2"
      shift 2
      ;;
    --mongo-pod)
      if [[ $# -lt 2 ]]; then
        echo "Missing value for $1" >&2
        exit 1
      fi
      MONGO_POD="$2"
      shift 2
      ;;
    --compose-dir)
      if [[ $# -lt 2 ]]; then
        echo "Missing value for $1" >&2
        exit 1
      fi
      COMPOSE_DIR="$2"
      shift 2
      ;;
    --archive)
      if [[ $# -lt 2 ]]; then
        echo "Missing value for $1" >&2
        exit 1
      fi
      ARCHIVE_PATH="$2"
      KEEP_ARCHIVE=1
      shift 2
      ;;
    --keep-archive)
      KEEP_ARCHIVE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -n "$ARCHIVE_PATH" && ( -e "$ARCHIVE_PATH" || -L "$ARCHIVE_PATH" ) ]]; then
  fail "Refusing to overwrite existing archive: $ARCHIVE_PATH"
fi
if [[ ! -f "${COMPOSE_DIR}/docker-compose.yml" ]]; then
  echo "docker-compose.yml not found in: ${COMPOSE_DIR}" >&2
  exit 1
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  command -v kubectl >/dev/null 2>&1 || { echo "kubectl is required" >&2; exit 1; }
  command -v docker >/dev/null 2>&1 || { echo "docker is required" >&2; exit 1; }
  if [[ ! -f "${COMPOSE_DIR}/.env" ]]; then
    echo "Missing ${COMPOSE_DIR}/.env. Run ./scripts/gen-env.sh and transfer SD_SECRETS_KEY first." >&2
    exit 1
  fi
fi

if [[ -z "$MONGO_POD" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    MONGO_POD="<discovered-mongo-pod>"
    echo "+ kubectl -n ${NAMESPACE} get pods -l app=local-mongo -o jsonpath='{.items[0].metadata.name}'"
  else
    MONGO_POD="$(kubectl -n "$NAMESPACE" get pods -l app=local-mongo -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
    if [[ -z "$MONGO_POD" ]]; then
      MONGO_POD="$(kubectl -n "$NAMESPACE" get pods -l app.kubernetes.io/name=mongodb -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
    fi
    if [[ -z "$MONGO_POD" ]]; then
      echo "Could not auto-discover MongoDB pod in namespace '${NAMESPACE}'. Pass --mongo-pod." >&2
      exit 1
    fi
  fi
fi

TMP_ARCHIVE=""
cleanup() {
  if [[ -n "$TMP_ARCHIVE" && "$KEEP_ARCHIVE" -eq 0 ]]; then
    rm -f -- "$TMP_ARCHIVE"
  fi
}
trap cleanup EXIT

if [[ -z "$ARCHIVE_PATH" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    ARCHIVE_PATH="/tmp/sd-k8s-mongodump.archive.gz"
  else
    OLD_UMASK="$(umask)"
    umask 077
    TMP_ARCHIVE="$(mktemp /tmp/sd-k8s-mongodump.XXXXXX.archive.gz)"
    umask "$OLD_UMASK"
    ARCHIVE_PATH="$TMP_ARCHIVE"
  fi
fi

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "+ $*"
  else
    "$@"
  fi
}

echo "Keep writers stopped and preserve the source SD_SECRETS_KEY separately."
echo "Step 1/4: Exporting only $DB from pod $MONGO_POD in $NAMESPACE"
runner=(kubectl -n "$NAMESPACE" exec -i "$MONGO_POD" --)
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "+ ${runner[*]} mongodump --db $DB --archive --gzip > $ARCHIVE_PATH"
else
  if [[ -n "$TMP_ARCHIVE" ]]; then
    mongo_action import-source "$DB" </dev/null >"$TMP_ARCHIVE"
  else
    (set -C; mongo_action import-source "$DB" </dev/null >"$ARCHIVE_PATH")
  fi
  gzip -t -- "$ARCHIVE_PATH"
  if [[ "$KEEP_ARCHIVE" -eq 1 ]]; then
    printf 'Retaining application archive at %s\n' "$ARCHIVE_PATH"
  fi
fi

echo "Step 2/4: Checking the Compose target before starting its Mongo service"
compose=(docker compose --project-directory "$COMPOSE_DIR")
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "+ ${compose[*]} ps --status running --services"
else
  active=$("${compose[@]}" ps --status running --services)
  while IFS= read -r service; do
    case "${service%$'\r'}" in
      backend|worker|migrate) fail 'Target still has active writers. Use an idle, empty Compose target.' ;;
    esac
  done <<<"$active"
fi
run_cmd "${compose[@]}" up -d --wait --no-recreate mongo

echo "Step 3/4: Restoring $DB into an empty database"
runner=("${compose[@]}" exec -T mongo)
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "+ ${runner[*]} check-empty $DB"
  echo "+ ${runner[*]} mongorestore --nsInclude '$DB.*' --archive --gzip --stopOnError < $ARCHIVE_PATH"
else
  mongo_action check-empty "$DB" </dev/null
  mongo_action restore "$DB" "$DB" <"$ARCHIVE_PATH"
  mongo_action check-source "$DB" </dev/null
fi

echo "Step 4/4: Running migrations against restored database"
run_cmd "${compose[@]}" run --rm --no-deps migrate
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "Dry run complete. No resources were changed."
  exit 0
fi
cat <<EOF

Import complete. Next verification steps before starting traffic:
1. Verify the source and destination SD_SECRETS_KEY and any previous rotation key match.
   Never print the keys or commit .env.
2. If your k8s instance used in-cluster local-minio, mirror objects to your Docker/external S3 target:
     mc mirror <k8s-minio-alias>/<bucket> <new-s3-alias>/<bucket>
   External S3 buckets (R2, B2, AWS S3) do not require object copying.
3. Start the control plane:
     docker compose --project-directory ${COMPOSE_DIR} up -d
4. Verify 'sd_storage_backends' in MongoDB / Admin -> Storage Management:
   - Update endpointUrl / accessEndpointUrl if the storage hostname changed (e.g. local-minio -> minio:9000).
   - Run 'Check Health' on each bucket and verify sample archived item playback.
EOF
