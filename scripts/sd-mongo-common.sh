# Shared by sd-backup.sh and sd-restore.sh. Use Bash on the operator host.
set -euo pipefail
umask 077

fail() {
  printf '%s\n' "$*" >&2
  exit 2
}

validate_db() {
  [[ $1 =~ ^[A-Za-z0-9_][A-Za-z0-9_-]{0,62}$ ]] || fail 'Invalid database name'
  case "$1" in admin|local|config) fail 'System databases are excluded' ;; esac
}

select_mongo() {
  [[ $# -gt 0 ]] || fail 'Specify docker CONTEXT CONTAINER or k8s CONTEXT NAMESPACE POD'
  for arg in "$@"; do
    [[ -n $arg && $arg != -* ]] || fail 'Empty or invalid target argument'
  done
  case "$1:$#" in
    docker:3) runner=(docker --context "$2" exec -i "$3") ;;
    k8s:4) runner=(kubectl --context "$2" --namespace "$3" exec -i "$4" -c mongo --) ;;
    *) fail 'Specify docker CONTEXT CONTAINER or k8s CONTEXT NAMESPACE POD' ;;
  esac
}

# Execute against the Mongo process inside the selected container. Never read
# the application's connection URI or send operator credentials from the host.
mongo_action() {
  local worker
  worker=$(cat <<'REMOTE'
set -euo pipefail
action=$1
export SD_DATABASE=$2
auth=()
if [[ $action == import-source && -n ${MONGO_DB_URL:-} ]]; then
  # Keep the existing Kubernetes URI option confined to the source pod.
  exec 3< <(mongosh --norc --nodb --quiet --eval 'print("uri: " + JSON.stringify(process.env.MONGO_DB_URL))')
  exec mongodump --config=/dev/fd/3 --db "$2" --archive --gzip
elif [[ -n ${MONGO_INITDB_ROOT_USERNAME:-} || -n ${MONGO_INITDB_ROOT_PASSWORD:-} ]]; then
  : "${MONGO_INITDB_ROOT_USERNAME:?}" "${MONGO_INITDB_ROOT_PASSWORD:?}"
  # A pipe-backed config keeps the password out of process arguments.
  exec 3< <(mongosh --norc --nodb --quiet --eval 'print("password: " + JSON.stringify(process.env.MONGO_INITDB_ROOT_PASSWORD))')
  auth=(--username "$MONGO_INITDB_ROOT_USERNAME" --authenticationDatabase admin --config=/dev/fd/3)
fi
case "$action" in
  dump|import-source)
    exec mongodump --host 127.0.0.1 "${auth[@]}" --db "$2" --archive --gzip ;;
  restore)
    exec mongorestore --host 127.0.0.1 "${auth[@]}" --archive --gzip --stopOnError \
      --nsInclude "$2.*" --nsFrom "$2.*" --nsTo "$3.*" ;;
  check-source|check-empty|settings)
    export SD_ACTION=$action
    exec mongosh --norc --quiet --host 127.0.0.1 --eval '
      const env = process.env;
      if (env.MONGO_INITDB_ROOT_USERNAME) {
        db.getSiblingDB("admin").auth(env.MONGO_INITDB_ROOT_USERNAME, env.MONGO_INITDB_ROOT_PASSWORD);
      }
      const target = db.getSiblingDB(env.SD_DATABASE);
      if (env.SD_ACTION === "settings") {
        const docs = target.sd_settings.find({_id: {$in: ["system", "branding", "media_services"]}}).sort({_id: 1}).toArray();
        print(EJSON.stringify(docs, {relaxed: false}));
      } else {
        const empty = target.getCollectionNames().length === 0;
        if (empty !== (env.SD_ACTION === "check-empty")) {
          throw new Error(empty ? "Source database is empty" : "Refusing nonempty restore target");
        }
      }
    ' ;;
  *) exit 2 ;;
esac
REMOTE
)
  MSYS2_ARG_CONV_EXCL='*' "${runner[@]}" bash -c "$worker" sd-mongo "$@"
}

manifest() {
  sha256sum database archive.gz settings.json
}
