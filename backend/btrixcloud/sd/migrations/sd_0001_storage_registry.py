"""sd_0001: move Helm storages into the registry (design 2.2).

- default system settings (replicaCount "all" if Helm had replicas, else 0);
- every Helm storage: default primary -> pool/active, default replicas ->
  replica/active, any other -> pool/readonly (admin enables it later);
- the imported endpoint hosts (and absolute access URL hosts) join the
  storage-only allowlist (``storageEndpointAllowlist``);
- initial usage from existing file records.

Faithful or loud: every Helm storage is checked before anything is written,
and unless the registry would serve exactly what Helm served (endpoint,
access URL, addressing, region, keys, crawler ``STORE_S3_PROVIDER``) the
migration raises, naming the storage but never its keys or URL.

Re-runnable: buckets already in the registry are left as they are.
"""

from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import ValidationError

from ..storage_models import (
    RCLONE_PROVIDERS,
    StorageBackend,
    StorageBackendIn,
    StorageProvider,
    StorageRole,
    StorageStatus,
    guess_provider,
    split_legacy_endpoint,
    validate_storage_id,
)
from . import SdMigration

# only for type hints: btrixcloud.models imports db.py, which imports this
# package, so importing models (or the registry) here would be circular
if TYPE_CHECKING:
    from ...models import S3Storage
    from ..storage_registry import StorageRegistry

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

# upstream chart/templates/secrets.yaml: STORE_S3_PROVIDER is
# ``s3_provider | default "Other"``
HELM_DEFAULT_S3_PROVIDER = "Other"

# registry field -> what the admin sets in the Helm values
HELM_FIELDS = {
    "endpointUrl": "endpoint_url",
    "bucket": "bucket_name",
    "prefix": "prefix (the path after the bucket)",
    "region": "region",
    "accessEndpointUrl": "access_endpoint_url",
    "accessAddressingStyle": "access_addressing_style",
    "accessKey": "access_key",
    "secretKey": "secret_key",
}


class StorageImportError(RuntimeError):
    """A Helm storage cannot be imported faithfully. The message names the
    storage and the problem only: never keys or URLs."""

    def __init__(self, name: str, reason: str):
        super().__init__(
            f"sd_0001: cannot import Helm storage {name!r}: {reason}. "
            "Fix this storage in the Helm values (storages) and upgrade again; "
            "this run imported nothing."
        )


def supported_s3_providers() -> list[str]:
    """Helm ``s3_provider`` values the registry can serve."""
    return sorted(set(RCLONE_PROVIDERS.values()))


def import_provider(name: str, s3_provider: Any, endpoint_url: str) -> StorageProvider:
    """Provider whose rclone name is what Helm wrote to ``STORE_S3_PROVIDER``,
    so the crawler Secret keeps the same value. The guess from the host wins
    when it maps to that value too (b2 and other both map to "Other"). A Helm
    value no provider maps to is refused: guessing would silently change the
    crawler Secret."""
    wanted = str(s3_provider) if s3_provider else HELM_DEFAULT_S3_PROVIDER
    guessed = guess_provider(endpoint_url)
    for provider in (guessed, StorageProvider.OTHER, *StorageProvider):
        if RCLONE_PROVIDERS[provider] == wanted:
            return provider
    raise StorageImportError(
        name,
        f"s3_provider {wanted!r} is not supported (supported: "
        + ", ".join(repr(value) for value in supported_s3_providers())
        + "). Setting s3_provider: Other in the Helm values keeps a generic "
        "S3 setup",
    )


def _describe(exc: ValidationError) -> str:
    """Field names and rule messages only: ``str(exc)`` would include the
    input values, keys among them."""
    parts = []
    for err in exc.errors():
        field = str(err["loc"][0]) if err["loc"] else "value"
        parts.append(f"{HELM_FIELDS.get(field, field)}: {err['msg']}")
    return "; ".join(parts)


def _differences(rebuilt: "S3Storage", original: "S3Storage") -> list[str]:
    """Upstream fields the registry would serve differently. A "/" added at
    the end of a URL is fine: upstream adds it itself when it splits
    endpoint_url, and an access URL without it never produced working links."""

    def same_url(new: str, old: str) -> bool:
        return new in (old, old + "/")

    checks = {
        "endpoint_url": same_url(rebuilt.endpoint_url, original.endpoint_url),
        "access_endpoint_url": same_url(
            rebuilt.access_endpoint_url, original.access_endpoint_url
        ),
        "access_addressing_style": (
            rebuilt.access_addressing_style == original.access_addressing_style
        ),
        "region": rebuilt.region == original.region,
        "access_key": rebuilt.access_key == original.access_key,
        "secret_key": rebuilt.secret_key == original.secret_key,
    }
    return [field for field, same in checks.items() if not same]


# pylint: disable=too-many-arguments
def build_import(
    registry: "StorageRegistry",
    name: str,
    s3: "S3Storage",
    *,
    role: StorageRole,
    status: StorageStatus,
    s3_provider: Any,
) -> StorageBackendIn:
    """Registry input for one Helm storage, or StorageImportError.

    Errors are raised ``from None``: the original exceptions carry the URL
    or keys in their messages and would show up in the traceback.
    """
    try:
        validate_storage_id(name)
    except ValueError:
        raise StorageImportError(
            name,
            "the name must be 1-63 lowercase letters, digits or '-' and not "
            "start with 'cs-' (it becomes the storage id)",
        ) from None
    if not s3.access_key or not s3.secret_key:
        raise StorageImportError(name, "access_key or secret_key is empty")
    try:
        endpoint, bucket, prefix = split_legacy_endpoint(s3.endpoint_url)
    except ValueError:
        raise StorageImportError(
            name,
            "endpoint_url (plus bucket_name) must be an http(s) URL with a host "
            "and a bucket",
        ) from None

    try:
        data = StorageBackendIn(
            name=name,
            provider=import_provider(name, s3_provider, endpoint),
            endpointUrl=endpoint,
            bucket=bucket,
            prefix=prefix,
            region=s3.region,
            accessEndpointUrl=(
                None
                if s3.access_endpoint_url == s3.endpoint_url
                else s3.access_endpoint_url
            ),
            accessAddressingStyle=s3.access_addressing_style,
            accessKey=s3.access_key,
            secretKey=s3.secret_key,
            role=role,
            status=status,
        )
    except ValidationError as exc:
        raise StorageImportError(name, _describe(exc)) from None

    preview = StorageBackend(
        id=name,
        accessKeyEnc="",
        secretKeyEnc="",
        **data.model_dump(exclude={"accessKey", "secretKey"}),
    )
    rebuilt = registry.build_s3_storage(preview, data.accessKey, data.secretKey)
    differences = _differences(rebuilt, s3)
    if differences:
        raise StorageImportError(
            name,
            "the registry would serve a different "
            + ", ".join(differences)
            + " than the Helm values do",
        )
    return data


async def import_all(
    registry: "StorageRegistry", to_import: list[tuple[str, StorageBackendIn]]
) -> None:
    """Create the checked records. One that exists by now was imported by
    another backend replica at the same time: fine."""
    # imported here: the registry imports db.py, which imports this package
    # pylint: disable-next=import-outside-toplevel
    from ..storage_registry import StorageRegistryError

    for name, data in to_import:
        try:
            await registry.create(data, storage_id=name, audit_action="storage.import")
        except StorageRegistryError as exc:
            if exc.code != "storage_exists":
                raise
            logger.info(
                "sd_storage_import_already_imported",
                storage_id=name,
                unstructured_message=f"Storage {name} was imported by another process",
            )
            continue
        logger.info(
            "sd_storage_imported",
            storage_id=name,
            role=data.role.value,
            status=data.status.value,
            provider=data.provider.value,
        )


def storage_hosts(imports: list[StorageBackendIn]) -> list[str]:
    """Hosts of the endpoints and of absolute access URLs, sorted."""
    hosts: set[str | None] = set()
    for data in imports:
        hosts.add(urlsplit(data.endpointUrl).hostname)
        access = data.accessEndpointUrl
        if access and not access.startswith("/"):
            hosts.add(urlsplit(access).hostname)
    return sorted(host for host in hosts if host)


class Migration(SdMigration):  # pylint: disable=too-few-public-methods
    """Import storages."""

    version = 1
    name = "storage_registry"

    async def migrate_up(self, mdb: AsyncIOMotorDatabase, **ops: Any) -> None:
        storage_ops = ops["storage_ops"]
        registry: StorageRegistry = storage_ops.registry
        settings = storage_ops.sd_settings

        primary = (
            storage_ops.default_primary.name if storage_ops.default_primary else None
        )
        replicas = {ref.name for ref in storage_ops.default_replicas}
        if primary in replicas:
            # as a replica no bucket would take new files
            logger.warning(
                "sd_storage_import_primary_is_replica",
                storage_id=primary,
                unstructured_message=(
                    f"Storage {primary} is both default primary and default "
                    "replica; imported as the writable pool bucket"
                ),
            )
            replicas.discard(primary)

        # check every storage before writing anything
        to_import: list[tuple[str, StorageBackendIn]] = []
        for name, s3 in storage_ops.default_storages.items():
            # raw lookup: an invalid record must not stop the import
            if await registry.coll.find_one({"_id": name}, {"_id": 1}):
                continue

            if name == primary:
                role, status = StorageRole.POOL, StorageStatus.ACTIVE
            elif name in replicas:
                role, status = StorageRole.REPLICA, StorageStatus.ACTIVE
            else:
                role, status = StorageRole.POOL, StorageStatus.READONLY

            data = build_import(
                registry,
                name,
                s3,
                role=role,
                status=status,
                s3_provider=storage_ops.helm_s3_providers.get(name),
            )
            to_import.append((name, data))

        await settings.ensure_system_defaults(
            {"replicaCount": "all" if replicas else 0}
        )

        # storage-only list: the webhook list is shared with org owners' webhooks
        await settings.add_to_storage_allowlist(
            storage_hosts([data for _, data in to_import])
        )

        await import_all(registry, to_import)

        await registry.recount_usage()
        await registry.refresh()
