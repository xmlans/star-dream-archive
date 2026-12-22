#!/usr/bin/env bash
# Create the k3d cluster used by upstream CI, build local images, install the chart.
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$SD_REPO_ROOT"

docker info >/dev/null 2>&1 || { echo "Docker is not running. Start Docker Desktop first."; exit 1; }

if ! k3d cluster list "$SD_CLUSTER" >/dev/null 2>&1; then
  k3d cluster create "$SD_CLUSTER" \
    --servers 1 \
    --agents 1 \
    -p "30870:30870@agent:0:direct" \
    -p "30872:30872@agent:0:direct" \
    --no-lb \
    --k3s-arg "--disable=traefik,servicelb,metrics-server@server:*" \
    --wait \
    --timeout 120s
fi

VERSION="$(cat version.txt)"
GIT_COMMIT_HASH="$(git rev-parse --short HEAD)"
GIT_BRANCH_NAME="$(git rev-parse --abbrev-ref HEAD)"

docker build -t webrecorder/browsertrix-backend:latest \
  --build-arg GIT_COMMIT_HASH="$GIT_COMMIT_HASH" --build-arg GIT_BRANCH_NAME="$GIT_BRANCH_NAME" backend
docker build -t webrecorder/browsertrix-emails:latest \
  --build-arg VERSION="$VERSION" --build-arg GIT_COMMIT_HASH="$GIT_COMMIT_HASH" \
  --build-arg GIT_BRANCH_NAME="$GIT_BRANCH_NAME" emails
docker build -t webrecorder/browsertrix-frontend:latest frontend

for img in backend emails frontend; do
  k3d image import "webrecorder/browsertrix-$img:latest" -m direct -c "$SD_CLUSTER"
done

kubectl config use-context "k3d-$SD_CLUSTER"

kubectl get secret btrix-subs-app-secret >/dev/null 2>&1 || \
  kubectl create secret generic btrix-subs-app-secret \
    --from-literal=BTRIX_SUBS_APP_URL=http://host.k3d.internal:18080

helm upgrade --install -f ./chart/values.yaml -f ./chart/test/test.yaml btrix ./chart/

# rollout new images after a rebuild
kubectl rollout restart deployment/browsertrix-cloud-backend deployment/browsertrix-cloud-frontend || true

# let the restart finish first, otherwise `wait --all` can race with pods being terminated
kubectl rollout status deployment/browsertrix-cloud-backend --timeout=600s
kubectl rollout status deployment/browsertrix-cloud-frontend --timeout=600s
# cronjob pods (e.g. retry-stuck-uploads) end up Completed and never become Ready, so wait on workloads, not `pod --all`
kubectl wait --for=condition=available deployment --all --timeout=600s
kubectl rollout status statefulset/local-mongo --timeout=600s
kubectl rollout status statefulset/btrix-metacontroller-helm --timeout=600s
curl -fsS http://127.0.0.1:30870/api/settings
echo
echo "Browsertrix is up at http://127.0.0.1:30870"
