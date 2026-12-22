# Star Dream Archive — Docker Compose Deployment Guide

Run the Star Dream Archive control plane without Kubernetes on a small host (1–2 vCPU, 4 GB RAM).

## 1. Sizing and Memory Budget

Control-plane resident memory limits are capped at **<= 2.5 GiB** (2112 MiB total):

| Service | Role | Memory Limit (`mem_limit`) |
|---|---|---|
| `mongo` | MongoDB 7.0 (`--wiredTigerCacheSizeGB 0.5`) | `1024m` |
| `backend` | FastAPI / Uvicorn API (`DEPLOY_MODE=docker`) | `512m` |
| `worker` | Background jobs, storage jobs, scheduler, cron | `512m` |
| `frontend` | Nginx static UI + `/api/` reverse proxy | `64m` |
| **Control plane total** | | **2112m (~2.06 GiB)** |

Optional profile services:
- `minio` (`--profile minio`): `384m`
- `caddy` (`--profile caddy`): `64m`
- `local-node` (`--profile local-node`): `sd-agent` + `redis` + `docker-socket-proxy` (plus memory used by active crawler containers on `sd-crawl`)

- `docker-compose.media.yml`: `media-mount` + `calibre-web` + `audiobookshelf`, `384m` each

A 2 vCPU / 4 GB host leaves headroom for the OS, optional MinIO, and lightweight single-slot crawling.

Measured on a small test site (6 archives) with MinIO and a local node: about 0.75–0.95 GB in total while idle. A crawl may use up to 1 GB of memory and 0.5 CPU per browser window, with two windows by default (**Admin -> System Settings**). A node takes no new crawls with less than 10 GB of free disk. Images take about 2.5 GB, plus about 4 GB on a machine that runs crawls.

**Building needs about 3 GB of free memory** for the frontend, so it can fail on a 4 GB host. Build on another machine with the same CPU type and copy the images:

```bash
# On the other machine, in deploy/docker (about 220 MB to copy)
./scripts/gen-env.sh   # Compose needs an .env file. The images do not contain it
docker compose --profile local-node build
docker save stardream-backend:latest stardream-frontend:latest stardream-agent:latest | gzip | ssh user@server 'gunzip | docker load'
# On the server, use --no-build instead of --build in the commands below
docker compose up -d --no-build
```

## 2. Quickstart

1. Generate `.env` with fresh random secrets (secrets are written with mode `0600` and are not printed to stdout):

   ```bash
   cd deploy/docker
   ./scripts/gen-env.sh
   ```

2. Edit `.env` to review:
   - `SUPERUSER_EMAIL`, `APP_ORIGIN`, `SD_HTTP_PORT` (default `23234`)
   - Optional `SD_INIT_STORAGE_*` if you want to seed the first S3 bucket automatically on boot (otherwise add buckets in **Admin -> Storage Management** after logging in).

3. Build and start the stack:

   ```bash
   docker compose up -d --build
   ```

   `migrate` runs upstream and Star Dream (`sd_*`) database migrations once before `backend` and `worker` start. Open `http://localhost:23234` (or your configured `SD_HTTP_PORT`).

### Frontend Nginx Template Override

`frontend/Dockerfile` bakes the Kubernetes `frontend.conf.template` into `/etc/nginx/templates/frontend.conf.template`. This Compose file bind-mounts `../../frontend/frontend.docker.conf.template` over `/etc/nginx/templates/frontend.conf.template:ro`, replacing the Kubernetes template with Docker's embedded DNS resolver (`127.0.0.11`) and omitting Kubernetes-only `/watch/...` and `/browser/...` upstreams.

## 3. Optional Profiles

Combine profiles as needed with `--profile`:

### Built-in MinIO (`minio`)

Starts a local MinIO service (`sd_minio_data` volume) with bucket `${MINIO_BUCKET:-btrix-data}` initialized automatically:

```bash
docker compose --profile minio up -d
```

To bootstrap this bucket automatically into `sd_storage_backends`, set in `.env`:
- `SD_INIT_STORAGE_NAME=local-minio`
- `SD_INIT_STORAGE_ENDPOINT=http://minio:9000/`
- `SD_INIT_STORAGE_BUCKET=btrix-data`
- `SD_INIT_STORAGE_ACCESS_KEY=<same as MINIO_ROOT_USER>`
- `SD_INIT_STORAGE_SECRET_KEY=<same as MINIO_ROOT_PASSWORD>`
- `SD_INIT_STORAGE_PROVIDER=MinIO`
- Optional frontend proxy: set `LOCAL_MINIO_HOST=minio:9000` and `SD_INIT_STORAGE_ACCESS_ENDPOINT_URL=/data/`.

### Automatic TLS via Caddy (`caddy`)

Terminates HTTPS on ports `80` and `443` for `SD_DOMAIN` and proxies to `frontend:80`:

```bash
# Set SD_DOMAIN=archive.example.com and APP_ORIGIN=https://archive.example.com in .env
docker compose --profile caddy up -d
```

### Single-Host Crawler Node (`local-node`)

Run only one install with `local-node` per machine. All installs use the same `sd-crawl` network and service names, so crawls from a second one can upload to the wrong node and fail.

Runs `sd-agent`, `redis`, and `docker-socket-proxy` alongside the control plane so one host can both manage and run crawls:

```bash
# 1. Start the control plane first, log in, and create a node in Admin -> Crawler Nodes
#    to obtain a one-time registration code (sdr_...).
# 2. Set SD_LOCAL_NODE_REGISTRATION_CODE=sdr_... in .env.
#    Because sd-agent talks to http://backend:8000 over the internal sd-net bridge,
#    set SD_AGENT_ALLOW_INSECURE=1 in .env (or use your external HTTPS URL in SD_LOCAL_NODE_MAIN_URL).
docker compose --profile local-node up -d
```

The changed `.env` also recreates `backend` and `worker`, so the site is unavailable for a few seconds. Include every profile you use, for example `--profile minio --profile local-node`.

Crawler containers spawned by `sd-agent` attach only to the isolated `sd-crawl` bridge (`br-sd-crawl`) and cannot access `mongo`, `backend`, `minio`, or `docker-socket-proxy` directly. On Linux hosts, you can also apply `../../agent/scripts/firewall.sh --install` to block RFC1918/metadata egress from `br-sd-crawl`.

### Books and audiobooks on other servers (`docker-compose.media.yml`)

Runs Calibre-Web and Audiobookshelf on this host (Linux only) with their files on one or more storage servers. Their databases stay here. Set up each storage server with [`deploy/storage-node`](../storage-node/README.md) first.

```bash
sudo ./scripts/media-setup.sh   # creates rclone.conf, an empty library and the mount folder
sudo nano rclone.conf           # storage server addresses and SD_MEDIA_* keys
docker compose -f docker-compose.yml -f docker-compose.media.yml up -d
```

Change the default Calibre-Web password (`admin` / `admin123`) before you make it reachable. Each storage server appears in both apps as `/media/storage/<name>`. Setup of the two apps and publishing to the site: [guide (Chinese)](../../docs/ops/sd-media-storage.zh.md).

## 4. Unsupported Kubernetes-Only Features

When `DEPLOY_MODE=docker`, `/api/settings` reports `sdFeatures` with Kubernetes-only capabilities disabled, and calling their endpoints returns HTTP `400` (`feature_unavailable_in_deploy_mode`):

- **Profile Browser** (`profileBrowser: false`): interactive browser profile creation/VNC pods are unavailable.
- **QA Analysis** (`qa: false`): automated QA crawl comparison pods are unavailable.
- **Crawler Proxies** (`crawlerProxies: false`): Kubernetes proxy ConfigMap/Secret injection is unavailable.
- **Live Watch** (`liveWatch: false`): real-time browser screencast (`/watch/...`) is unavailable.

Core archiving, playback, scheduling (cron workflows), multi-S3 storage pool/replication/migration/verification, and external/local crawler nodes all work in Docker mode.

Deduplication also works. The index is kept in MongoDB, so it needs no extra service. New organizations see the option by default. Set `DEDUPE_FEATURE_ENABLED_DEFAULT=false` in `.env` to leave it off for new ones. Set up storage replicas before using it, because later archives depend on earlier ones. After upgrading, run `firewall.sh --install` again on nodes that use it. See the [guide (Chinese)](../../docs/ops/sd-dedupe.zh.md).

## 5. Migrating from Kubernetes to Docker

`scripts/import-from-k8s.sh` transfers only the `browsertrixcloud` database. Use a fresh Compose project with an empty application database. Check the current kubectl and Docker contexts and confirm the namespace and target project. Keep writers on both sides stopped throughout the transfer. The script checks running Compose services once and cannot prevent concurrent starts or detect external writers.

```bash
cd deploy/docker
bash scripts/import-from-k8s.sh --dry-run --namespace default
```

Dry run prints the plan without calling kubectl or Docker. To select a particular source pod, add `--mongo-pod NAME`. The pod needs Bash, mongosh and mongodump. The dump uses the pod's `MONGO_DB_URL` when present, otherwise its local MongoDB and configured root credentials. The target MongoDB uses its own credentials.

Before importing, run `bash scripts/gen-env.sh` if `.env` is missing. Securely transfer `SD_SECRETS_KEY` and any `SD_SECRETS_KEY_PREVIOUS` from the Kubernetes `sd-secrets` Secret into `.env`. The original keys are needed to decrypt stored credentials. Keep an independent backup of the source.

```bash
bash scripts/import-from-k8s.sh --namespace default
```

The script checks the compressed dump, refuses running `backend`, `worker` or `migrate` services, starts MongoDB, checks for an empty destination, restores the application database and runs migrations. A failure can leave MongoDB running and the destination partly restored. Inspect it and use a new empty destination for a retry. The script never drops existing collections.

The temporary dump is removed on exit by default. Use `--keep-archive` or `--archive PATH` to keep a sensitive dump in a protected location. An explicit path must be new. A failed export can leave an incomplete file at that path.

If the source used in-cluster MinIO, mirror the objects to the new bucket separately. Existing external S3 buckets can stay in place. Before admitting traffic, start the stack, update any cluster-local storage endpoints under **Admin → Storage Management**, run **Check Health** and replay sample archived items.

Run `python -m pytest scripts/sd-dev/verify_import.py` from the repository root to check the import flow offline with local command doubles. On Windows, set `SD_TEST_BASH` to Git Bash's executable path.
