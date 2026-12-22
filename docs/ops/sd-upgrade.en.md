# Star Dream upgrades and rollback

[简体中文](sd-upgrade.zh.md)

## Prepare

Record image digests, Helm values or Compose configuration, and the upstream `version` and independent `sd_version`. Test the target release in isolation. Drain crawls, uploads, replication and deletion jobs. Stop the API, workers and other writers for a consistent single-database dump. Storage Secret ownership can change during upgrades, interrupting active crawls.

Keep `SD_SECRETS_KEY` and any previous keys still needed during rotation separately. See [key rotation](sd-key-rotation.md). Keep the sensitive dump in an encrypted, restricted directory. Preserve matching S3 versions or replicas separately and record the corresponding recovery point.

## Back up and restore

The host needs Bash, gzip, sha256sum, cmp and the selected client. The Mongo container needs Bash, mongosh, MongoDB Database Tools and a local Mongo server. Authentication uses the container's `MONGO_INITDB_ROOT_USERNAME` and `MONGO_INITDB_ROOT_PASSWORD`. Leaving both unset is for isolated unauthenticated tests. For managed databases follow the provider's snapshot procedure.

Choose one pair below. Specify contexts explicitly and select the primary Mongo container or pod. Use a new backup directory. Restore to a separate empty instance.

```bash
bash scripts/sd-backup.sh "$BACKUP" browsertrixcloud docker "$CONTEXT" "$MONGO_CONTAINER"
bash scripts/sd-restore.sh "$BACKUP" browsertrixcloud docker "$RESTORE_CONTEXT" "$EMPTY_MONGO_CONTAINER"

bash scripts/sd-backup.sh "$BACKUP" browsertrixcloud k8s "$CONTEXT" "$NAMESPACE" "$MONGO_POD"
bash scripts/sd-restore.sh "$BACKUP" browsertrixcloud k8s "$RESTORE_CONTEXT" "$RESTORE_NAMESPACE" "$EMPTY_MONGO_POD"
```

The directory contains a compressed archive, source database name, an Extended JSON copy of the system and branding settings, and SHA256SUMS. Settings are already in the archive. Accept only trusted backups. Checksums detect corruption. Restore validates the checksums, gzip stream and empty destination. It never drops data. Keep exclusive access throughout to avoid races. A failed restore can leave partial data. Retry on a fresh empty instance. The application uses the fixed database name `browsertrixcloud`. Alternate names are for testing.

## Upgrade and roll back

1. Restore a test copy first. Check versions, organization and archive counts, indexes, storage references and sample replay.
2. Switch to verified images. The Docker migrate service or Kubernetes migration init container runs upstream migrations, creates Star Dream indexes and applies pending migrations. Confirm `sd_version` reaches 4 and the worker starts indexing public pages. Check Storage Management, Task Scheduler, uploads and replay before admitting new work.
3. To roll back, stop writers again and preserve the failed instance. Restore the pre-upgrade backup to a fresh instance with matching keys and object versions. Restore original images and configuration. Reconcile writes since the snapshot before reopening access. Never lower the schema version manually.
4. For an upstream Helm rollback, reconcile every registered and referenced bucket name and current credential. Identify backend-owned `storage-*` Secrets that conflict with the old chart. Rehearse an ownership handoff in isolation before enabling `sd_legacy_storage_secrets` and populating Helm `storages`. Missing bucket names can break replay and deletion. The scripts leave Secrets and Helm untouched.

## Verification scope

`scripts/sd-dev/verify_backup_restore.py` exercised synthetic data on local unauthenticated Mongo 7, migration from 3 to 4, recovery to a separate random database, UUIDs, unique indexes, nonempty-target rejection and corruption detection. A second offline Mongo 7 instance exercised authenticated backup and restore.

`scripts/sd-dev/verify_compose_crawl.py` crawls a real page in a separate Compose project, stops writers, backs up, deletes the database volume and restores to an empty database. It then compares record counts and archive contents and waits for the node to reconnect.

Kubernetes recovery, returning to older images and S3 point-in-time recovery remain unverified.

Portal throttling is per process and ASGI client IP with a capacity of 60 requests, refilling once per second. Replicas multiply this limit. Frontend NGINX overwrites incoming `X-Forwarded-For` with `$remote_addr`. Behind another proxy such as Caddy, NGINX takes the visitor address from `X-Forwarded-For` only for proxies listed in `SD_TRUSTED_PROXIES`. Otherwise all visitors would share one bucket. The Docker deployment trusts private ranges by default, which covers the bundled Caddy. Add the ranges of any public CDN in front. Check any Kubernetes ingress serving the API directly separately.
