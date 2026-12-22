"""Choosing a bucket for a new file (design 2.4). Pure functions."""

from collections.abc import Sequence
from typing import Literal, Protocol

from .storage_models import StorageBackend, StorageHealth, StorageRole, StorageStatus

Purpose = Literal["crawl", "upload", "profile", "small"]


class RandomSource(Protocol):  # pylint: disable=too-few-public-methods
    """Anything with ``random() -> float in [0, 1)``."""

    def random(self) -> float:
        """Next random number."""


class StorageSelectionError(Exception):
    """``code``: storage_full (no candidate) or storage_unavailable (a bucket
    the file must go to is not writable)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def remaining_bytes(backend: StorageBackend, nominal_unlimited_bytes: int) -> int:
    """Free quota; unlimited buckets count as ``nominal_unlimited_bytes``."""
    if backend.quotaBytes <= 0:
        return nominal_unlimited_bytes
    return max(backend.quotaBytes - backend.usedBytes, 0)


def is_writable(
    backend: StorageBackend, purpose: Purpose, high_watermark_percent: int
) -> bool:
    """Active pool bucket, not failed, below the watermark (100% for small files)."""
    if backend.role != StorageRole.POOL:
        return False
    if backend.status != StorageStatus.ACTIVE or backend.health == StorageHealth.FAILED:
        return False
    if backend.quotaBytes > 0:
        limit = 100 if purpose == "small" else high_watermark_percent
        if backend.usedBytes * 100 >= backend.quotaBytes * limit:
            return False
    return True


def _candidates(
    backends: Sequence[StorageBackend], purpose: Purpose, high_watermark_percent: int
) -> list[StorageBackend]:
    found = [b for b in backends if is_writable(b, purpose, high_watermark_percent)]
    if not found:
        raise StorageSelectionError("storage_full")
    best = max(b.priority for b in found)
    return [b for b in found if b.priority == best]


def choose_weighted(
    backends: Sequence[StorageBackend],
    purpose: Purpose,
    *,
    high_watermark_percent: int,
    nominal_unlimited_bytes: int,
    rng: RandomSource,
) -> str:
    """Highest-priority group, then random by ``weight * remaining_bytes``."""
    group = _candidates(backends, purpose, high_watermark_percent)
    scores = [
        max(b.weight, 0) * remaining_bytes(b, nominal_unlimited_bytes) for b in group
    ]
    total = sum(scores)
    if total <= 0:
        return min(group, key=lambda b: b.id).id
    pick = rng.random() * total
    for backend, score in zip(group, scores):
        if pick < score:
            return backend.id
        pick -= score
    return group[-1].id


def choose_stable(
    backends: Sequence[StorageBackend],
    purpose: Purpose,
    *,
    high_watermark_percent: int,
    nominal_unlimited_bytes: int,
    prefer: str | None = None,
) -> str:
    """Deterministic choice: ``prefer`` if writable, else the bucket with the
    most room in the highest-priority group (ties by id)."""
    writable = [b for b in backends if is_writable(b, purpose, high_watermark_percent)]
    if prefer and any(b.id == prefer for b in writable):
        return prefer
    group = _candidates(writable, purpose, high_watermark_percent)
    return min(
        group, key=lambda b: (-remaining_bytes(b, nominal_unlimited_bytes), b.id)
    ).id
