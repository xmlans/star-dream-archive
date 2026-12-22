#!/usr/bin/env bash
# Generate a Docker Compose .env file with fresh random secrets.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
TEMPLATE="${COMPOSE_DIR}/.env.example"
OUTPUT="${COMPOSE_DIR}/.env"
FORCE=0

usage() {
  cat <<EOF
Usage: $0 [--output PATH] [--template PATH] [--force]

Creates a .env file from .env.example with randomly generated secrets:
  - MONGO_INITDB_ROOT_PASSWORD
  - SUPERUSER_PASSWORD
  - SD_SECRETS_KEY (32-byte base64)
  - JWT_SECRET
  - MINIO_ROOT_PASSWORD

Generated secrets are written directly to the output file (mode 0600) and
are never printed to stdout.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output|-o)
      if [[ $# -lt 2 ]]; then
        echo "Missing value for $1" >&2
        exit 1
      fi
      OUTPUT="$2"
      shift 2
      ;;
    --template|-t)
      if [[ $# -lt 2 ]]; then
        echo "Missing value for $1" >&2
        exit 1
      fi
      TEMPLATE="$2"
      shift 2
      ;;
    --force|-f)
      FORCE=1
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

if [[ ! -f "$TEMPLATE" ]]; then
  echo "Template not found: $TEMPLATE" >&2
  exit 1
fi

if [[ -e "$OUTPUT" && "$FORCE" -ne 1 ]]; then
  echo "Refusing to overwrite existing file: $OUTPUT (use --force to overwrite)" >&2
  exit 1
fi

find_python() {
  local candidate
  for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import base64, os, secrets, string' >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

PYTHON_BIN="$(find_python || true)"

gen_alnum() {
  local length="${1:-24}"
  if [[ -n "$PYTHON_BIN" ]]; then
    "$PYTHON_BIN" - "$length" <<'PY'
import secrets, string, sys
n = int(sys.argv[1])
alphabet = string.ascii_letters + string.digits
print("".join(secrets.choice(alphabet) for _ in range(n)))
PY
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 "$((length * 2))" | tr -d '\n' | tr -dc 'A-Za-z0-9' | cut -c1-"$length"
    printf '\n'
  else
    echo "Neither working python3/python nor openssl is available to generate random secrets." >&2
    exit 1
  fi
}

gen_hex() {
  local num_bytes="${1:-32}"
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$num_bytes"
  elif [[ -n "$PYTHON_BIN" ]]; then
    "$PYTHON_BIN" - "$num_bytes" <<'PY'
import secrets, sys
print(secrets.token_hex(int(sys.argv[1])))
PY
  else
    echo "Neither openssl nor working python3/python is available to generate random secrets." >&2
    exit 1
  fi
}

gen_b64_32() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 32
  elif [[ -n "$PYTHON_BIN" ]]; then
    "$PYTHON_BIN" - <<'PY'
import base64, os
print(base64.b64encode(os.urandom(32)).decode("ascii"))
PY
  else
    echo "Neither openssl nor working python3/python is available to generate SD_SECRETS_KEY." >&2
    exit 1
  fi
}

MONGO_PASS="$(gen_alnum 28)"
SUPERUSER_PASS="$(gen_alnum 24)"
MINIO_PASS="$(gen_alnum 28)"
JWT_VAL="$(gen_hex 32)"
SECRETS_KEY="$(gen_b64_32)"

OUTPUT_DIR="$(dirname "$OUTPUT")"
mkdir -p "$OUTPUT_DIR"

OLD_UMASK="$(umask)"
umask 077
TMP_FILE="$(mktemp "${OUTPUT_DIR}/.env.tmp.XXXXXX")"
cleanup() {
  rm -f "$TMP_FILE"
  umask "$OLD_UMASK"
}
trap cleanup EXIT

seen_mongo=0
seen_su=0
seen_secrets=0
seen_jwt=0
seen_minio=0

while IFS= read -r line || [[ -n "$line" ]]; do
  case "$line" in
    MONGO_INITDB_ROOT_PASSWORD=*)
      printf 'MONGO_INITDB_ROOT_PASSWORD=%s\n' "$MONGO_PASS" >> "$TMP_FILE"
      seen_mongo=1
      ;;
    SUPERUSER_PASSWORD=*)
      printf 'SUPERUSER_PASSWORD=%s\n' "$SUPERUSER_PASS" >> "$TMP_FILE"
      seen_su=1
      ;;
    SD_SECRETS_KEY=*)
      printf 'SD_SECRETS_KEY=%s\n' "$SECRETS_KEY" >> "$TMP_FILE"
      seen_secrets=1
      ;;
    JWT_SECRET=*)
      printf 'JWT_SECRET=%s\n' "$JWT_VAL" >> "$TMP_FILE"
      seen_jwt=1
      ;;
    MINIO_ROOT_PASSWORD=*)
      printf 'MINIO_ROOT_PASSWORD=%s\n' "$MINIO_PASS" >> "$TMP_FILE"
      seen_minio=1
      ;;
    *)
      printf '%s\n' "$line" >> "$TMP_FILE"
      ;;
  esac
done < "$TEMPLATE"

[[ "$seen_mongo" -eq 1 ]] || printf 'MONGO_INITDB_ROOT_PASSWORD=%s\n' "$MONGO_PASS" >> "$TMP_FILE"
[[ "$seen_su" -eq 1 ]] || printf 'SUPERUSER_PASSWORD=%s\n' "$SUPERUSER_PASS" >> "$TMP_FILE"
[[ "$seen_secrets" -eq 1 ]] || printf 'SD_SECRETS_KEY=%s\n' "$SECRETS_KEY" >> "$TMP_FILE"
[[ "$seen_jwt" -eq 1 ]] || printf 'JWT_SECRET=%s\n' "$JWT_VAL" >> "$TMP_FILE"
[[ "$seen_minio" -eq 1 ]] || printf 'MINIO_ROOT_PASSWORD=%s\n' "$MINIO_PASS" >> "$TMP_FILE"

chmod 0600 "$TMP_FILE"
mv -f "$TMP_FILE" "$OUTPUT"

echo "Generated $OUTPUT (mode 0600). Secrets were not printed to stdout."
echo "Review SUPERUSER_EMAIL, APP_ORIGIN, and optional profile settings before running 'docker compose up -d'."
