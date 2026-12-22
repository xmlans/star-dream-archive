"""Indexes Star Dream needs, created on every start.

Upstream ``drop_indexes`` drops the indexes of every collection after a
schema migration, so these cannot live in a one-off migration.
"""

from motor.motor_asyncio import AsyncIOMotorDatabase

CAPTURES = "sd_public_captures"
QUEUE = "sd_portal_dirty"
DEDUPE_ENTRIES = "sd_dedupe_entries"
DEDUPE_CRAWLS = "sd_dedupe_crawls"


async def create_sd_indexes(mdb: AsyncIOMotorDatabase) -> None:
    """Create (or keep) all Star Dream indexes. Idempotent."""
    await mdb["sd_audit_log"].create_index([("ts", -1)])
    await mdb["sd_audit_log"].create_index([("action", 1), ("ts", -1)])
    await mdb["sd_storage_backends"].create_index([("role", 1), ("status", 1)])

    # "is this bucket still referenced?" lookups (registry lock rule, design 2.3)
    await mdb["crawls"].create_index("files.storage.name", name="sd_files_storage")
    await mdb["crawls"].create_index(
        "qa.files.storage.name", name="sd_qa_files_storage"
    )
    await mdb["organizations"].create_index("storage.name", name="sd_org_storage")
    await mdb["organizations"].create_index(
        "storageReplicas.name", name="sd_org_replicas"
    )
    await mdb["organizations"].create_index(
        "sdStoragePolicy.storageId", name="sd_org_policy_storage"
    )
    await mdb["profiles"].create_index(
        "resource.storage.name", name="sd_profile_storage"
    )
    await mdb["file_uploads"].create_index("storage.name", name="sd_upload_storage")
    await mdb["collections"].create_index(
        "thumbnail.storage.name", name="sd_thumb_storage"
    )
    await mdb["collections"].create_index(
        "indexFile.storage.name", name="sd_index_storage"
    )

    # 1B worker collections
    await mdb["sd_file_replicas"].create_index(
        [("filename", 1), ("storageId", 1)], unique=True, name="sd_replica_file"
    )
    await mdb["sd_file_replicas"].create_index([("storageId", 1), ("_id", 1)])
    await mdb["sd_file_replicas"].create_index("deleteAfter", sparse=True)
    await mdb["sd_file_replicas"].create_index([("state", 1), ("sha256", 1)])
    await mdb["sd_file_checks"].create_index(
        [("storageId", 1), ("ok", 1), ("checkedAt", -1)]
    )
    await mdb["sd_file_checks"].create_index("filename")
    await mdb["sd_storage_ops"].create_index([("state", 1), ("created", 1)])
    # one active migration per source, one active check per bucket and kind
    await mdb["sd_storage_ops"].create_index("activeKey", unique=True, sparse=True)
    await mdb["sd_pending_deletes"].create_index("notBefore")
    await mdb["sd_pending_deletes"].create_index(
        [("storageId", 1), ("ref.collection", 1)]
    )
    await mdb["sd_storage_inflight"].create_index("expiresAt", expireAfterSeconds=0)
    await mdb["sd_storage_inflight"].create_index("storageId")
    await mdb["sd_locks"].create_index("expiresAt", expireAfterSeconds=0)
    await mdb["sd_org_cleanups"].create_index("notBefore")

    # M2 task queue
    await mdb["sd_crawl_tasks"].create_index("crawlId", unique=True)
    await mdb["sd_crawl_tasks"].create_index(
        [("state", 1), ("priority", -1), ("queuedAt", 1)]
    )
    await mdb["sd_crawl_tasks"].create_index([("oid", 1), ("state", 1)])
    await mdb["sd_crawl_tasks"].create_index([("nodeId", 1), ("state", 1)])

    # M3 external nodes & upload sessions
    await mdb["sd_nodes"].create_index("tokenHash", unique=True, sparse=True)
    await mdb["sd_nodes"].create_index(
        "registration.codeHash", unique=True, sparse=True
    )
    await mdb["sd_upload_sessions"].create_index(
        "key",
        unique=True,
        partialFilterExpression={"state": {"$in": ["open", "completed", "verified"]}},
    )
    await mdb["sd_upload_sessions"].create_index("taskId")
    await mdb["sd_upload_sessions"].create_index("expiresAt")

    # M4 Docker-mode worker
    await mdb["sd_worker_jobs"].create_index([("state", 1), ("runAt", 1)])
    await mdb["sd_worker_jobs"].create_index([("oid", 1), ("state", 1)])

    # M6. Upstream upgrades can drop these even after sd_0004 has run.
    for field in ("urlKey", "host"):
        await mdb[CAPTURES].create_index([(field, 1), ("ts", -1)])
    await mdb[CAPTURES].create_index([("title", "text")], default_language="none")
    for field in ("crawlId", "collIds"):
        await mdb[CAPTURES].create_index([(field, 1)])
    await mdb[QUEUE].create_index([("queued", 1)])

    # Docker-mode dedupe index
    await mdb[DEDUPE_ENTRIES].create_index(
        [("c", 1), ("h", 1), ("k", 1)], unique=True, name="sd_dedupe_hash"
    )
    await mdb[DEDUPE_ENTRIES].create_index([("c", 1), ("k", 1)])
    await mdb[DEDUPE_CRAWLS].create_index("collId")

    media = mdb["sd_media_files"]
    await media.create_index("filename", unique=True)
    await media.create_index(
        [("oid", 1), ("format", 1), ("hash", 1)],
        unique=True,
        name="sd_media_content",
        partialFilterExpression={"format": {"$type": "string"}},
    )
    await media.create_index([("storage.name", 1), ("_id", 1)])
    await media.create_index([("oid", 1), ("_id", 1)])
    await media.create_index(
        [("kind", 1), ("publication.public", 1), ("publication.title", 1), ("_id", 1)]
    )
