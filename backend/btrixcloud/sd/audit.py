"""Audit log (``sd_audit_log``, design section 11).

Records who changed storage, nodes, settings and task priorities. Callers must
never put secret values in ``details`` -- record that a key changed, not the key.
"""

from typing import Any
from uuid import uuid4

from motor.motor_asyncio import AsyncIOMotorDatabase

from ..utils import dt_now

# Second line of defence for the rule above: values under keys that look like
# credentials are replaced before they reach the database.
SECRET_KEY_HINTS = ("secret", "password", "token", "accesskey", "access_key")
MASK = "***"


def redact(details: dict[str, Any]) -> dict[str, Any]:
    """Copy of ``details`` with credential-looking values masked, recursively."""
    out: dict[str, Any] = {}
    for key, value in details.items():
        if any(hint in key.lower() for hint in SECRET_KEY_HINTS):
            out[key] = MASK
        elif isinstance(value, dict):
            out[key] = redact(value)
        else:
            out[key] = value
    return out


class AuditLog:  # pylint: disable=too-few-public-methods
    """Append-only audit entries."""

    def __init__(self, mdb: AsyncIOMotorDatabase):
        self.coll = mdb["sd_audit_log"]

    async def record(
        self,
        action: str,
        target: str,
        *,
        actor: Any = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Store one entry. ``actor`` is a User (or None for the system)."""
        await self.coll.insert_one(
            {
                "_id": uuid4(),
                "ts": dt_now(),
                "action": action,
                "target": target,
                "actorId": getattr(actor, "id", None),
                "actorEmail": getattr(actor, "email", None),
                "details": redact(details or {}),
            }
        )
