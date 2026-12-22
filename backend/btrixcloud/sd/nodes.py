"""External crawler node registry and authentication (design section 4.1-4.2)."""

import hashlib
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pymongo
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, ConfigDict, Field

from ..utils import dt_now, slug_from_name
from .audit import AuditLog
from .task_queue import ACTIVE_TASK_STATES, TASKS_COLLECTION

NODES_COLLECTION = "sd_nodes"
REG_CODE_PREFIX = "sdr_"
NODE_TOKEN_PREFIX = "sdn_"
REG_CODE_TTL = timedelta(hours=24)
TOKEN_PREFIX_LEN = 8
MAX_AGENT_SLOTS = 16  # One Redis DB per slot on the Agent.


class NodeStoreError(Exception):
    """Node registry error mapped to HTTP errors in ``agent_api``."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


class NodeLabels(BaseModel):
    """Free-form key-value labels on a node; scheduler uses ``region``."""

    model_config = ConfigDict(extra="allow")

    region: str | None = None


class NodeReported(BaseModel):
    """Host and runtime telemetry reported by the node agent."""

    cpuCount: int = Field(default=0, ge=0)
    load1: float = Field(default=0.0, ge=0.0)
    memTotal: int = Field(default=0, ge=0)
    memAvailable: int = Field(default=0, ge=0)
    diskTotal: int = Field(default=0, ge=0)
    diskFree: int = Field(default=0, ge=0)
    slotsUsed: int = Field(default=0, ge=0)
    agentVersion: str = ""
    dockerVersion: str = ""
    crawlerImages: list[str] = Field(default_factory=list)


class NodeRegistration(BaseModel):
    """Pending or consumed single-use registration code metadata."""

    codeHash: str | None = None
    expiresAt: datetime | None = None
    usedAt: datetime | None = None


class NodeDoc(BaseModel):
    """Stored document in ``sd_nodes``."""

    id: str
    name: str
    labels: NodeLabels = NodeLabels()
    enabled: bool = True
    slotsTotal: int = Field(default=1, ge=1)
    tokenHash: str | None = None
    tokenPrefix: str | None = None
    registration: NodeRegistration | None = None
    revokedAt: datetime | None = None
    lastSeen: datetime | None = None
    lastIp: str | None = None
    onlineState: str | None = None
    reported: NodeReported | None = None
    created: datetime
    createdBy: str | None = None

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> "NodeDoc":
        """Build from a MongoDB document."""
        data = dict(doc)
        data["id"] = data.pop("_id")
        return cls.model_validate(data)

    def to_doc(self) -> dict[str, Any]:
        """Serialize to a MongoDB document."""
        # Mongo sparse unique indexes include explicit nulls.
        data = self.model_dump(exclude_none=True)
        data["_id"] = data.pop("id")
        return data

    def to_out(
        self,
        *,
        online: bool = False,
        running_tasks: list[dict[str, Any]] | None = None,
    ) -> "NodeOut":
        """Serialize to API output without exposing secret hashes."""
        reg = self.registration
        pending = bool(reg and reg.codeHash and reg.usedAt is None)
        return NodeOut(
            id=self.id,
            name=self.name,
            labels=self.labels,
            enabled=self.enabled,
            slotsTotal=self.slotsTotal,
            tokenPrefix=self.tokenPrefix,
            registrationPending=pending,
            registrationExpiresAt=reg.expiresAt if pending and reg else None,
            revokedAt=self.revokedAt,
            lastSeen=self.lastSeen,
            lastIp=self.lastIp,
            online=online,
            reported=self.reported,
            runningTasks=running_tasks or [],
            created=self.created,
            createdBy=self.createdBy,
        )


class NodeOut(BaseModel):
    """Public/admin API view of a node."""

    id: str
    name: str
    labels: NodeLabels = Field(default_factory=NodeLabels)
    enabled: bool
    slotsTotal: int
    tokenPrefix: str | None = None
    registrationPending: bool = False
    registrationExpiresAt: datetime | None = None
    revokedAt: datetime | None = None
    lastSeen: datetime | None = None
    lastIp: str | None = None
    online: bool = False
    reported: NodeReported | None = None
    runningTasks: list[dict[str, Any]] = Field(default_factory=list)
    created: datetime
    createdBy: str | None = None


class NodeCreateIn(BaseModel):
    """POST /api/sd/nodes."""

    name: str = Field(min_length=1, max_length=100)
    labels: NodeLabels = Field(default_factory=NodeLabels)
    slotsTotal: int = Field(default=1, ge=1, le=MAX_AGENT_SLOTS)
    enabled: bool = True


class NodeUpdateIn(BaseModel):
    """PATCH /api/sd/nodes/{node_id}."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    labels: NodeLabels | None = None
    slotsTotal: int | None = Field(default=None, ge=1, le=MAX_AGENT_SLOTS)
    enabled: bool | None = None


class NodeCreateOut(BaseModel):
    """Returned once on node creation or code rotation."""

    node: NodeOut
    registrationCode: str
    composeSnippet: str


class NodeRegisterIn(BaseModel):
    """POST /api/agent/register."""

    code: str = Field(min_length=1, max_length=256)
    agentInfo: NodeReported = Field(default_factory=NodeReported)


class NodeRegisterOut(BaseModel):
    """POST /api/agent/register response."""

    nodeId: str
    token: str


def generate_registration_code() -> str:
    """Generate a single-use 128-bit ``sdr_`` registration code."""
    return REG_CODE_PREFIX + secrets.token_urlsafe(16)


def generate_node_token() -> str:
    """Generate a 256-bit ``sdn_`` node authentication token."""
    return NODE_TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(raw: str) -> str:
    """SHA-256 hex digest of a registration code or node token."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_node_online(
    node: NodeDoc | dict[str, Any],
    now: datetime,
    offline_after_seconds: int,
) -> bool:
    """True when ``node`` is not revoked and heartbeated within ``offline_after_seconds``."""
    if isinstance(node, dict):
        revoked_at = node.get("revokedAt")
        last_seen = node.get("lastSeen")
    else:
        revoked_at = node.revokedAt
        last_seen = node.lastSeen

    if revoked_at is not None or last_seen is None:
        return False
    return (now - last_seen).total_seconds() <= offline_after_seconds


def build_compose_snippet(
    node: NodeDoc,
    registration_code: str,
    *,
    main_url: str = "https://your-archive.example.com",
) -> str:
    """Generate a ready-to-use environment/compose snippet for node onboarding."""
    region_line = f"SD_REGION={node.labels.region}\n" if node.labels.region else ""
    return (
        f"SD_MAIN_URL={main_url.rstrip('/')}\n"
        f"SD_REGISTRATION_CODE={registration_code}\n"
        f"SD_SLOTS={node.slotsTotal}\n"
        f"{region_line}"
        "# Place into agent/.env and run: docker compose up -d\n"
    )


class NodesStore:
    """Service managing ``sd_nodes`` lifecycle, tokens, and heartbeats."""

    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        audit: AuditLog | None = None,
        *,
        clock: Callable[[], datetime] = dt_now,
    ):
        self.mdb = mdb
        self.coll = mdb[NODES_COLLECTION]
        self.audit = audit or AuditLog(mdb)
        self.clock = clock

    async def _new_node_id(self, name: str) -> str:
        slug = slug_from_name(name)[:32].strip("-") or "node"
        candidate = f"{slug}-{secrets.token_hex(4)}"
        while await self.coll.find_one({"_id": candidate}, {"_id": 1}):
            candidate = f"{slug}-{uuid4().hex[:8]}"
        return candidate

    async def create_node(
        self,
        data: NodeCreateIn,
        *,
        actor: Any = None,
        main_url: str | None = None,
    ) -> NodeCreateOut:
        """Create a node record with a 24h single-use registration code."""
        now = self.clock()
        node_id = await self._new_node_id(data.name)
        reg_code = generate_registration_code()
        node = NodeDoc(
            id=node_id,
            name=data.name.strip(),
            labels=data.labels,
            enabled=data.enabled,
            slotsTotal=data.slotsTotal,
            registration=NodeRegistration(
                codeHash=hash_token(reg_code),
                expiresAt=now + REG_CODE_TTL,
                usedAt=None,
            ),
            created=now,
            createdBy=str(actor.id) if getattr(actor, "id", None) else None,
        )
        await self.coll.insert_one(node.to_doc())
        await self.audit.record(
            "node.create",
            node_id,
            actor=actor,
            details={
                "name": node.name,
                "slotsTotal": node.slotsTotal,
                "enabled": node.enabled,
                "labels": node.labels.model_dump(),
            },
        )
        snippet = build_compose_snippet(
            node,
            reg_code,
            main_url=main_url or "https://your-archive.example.com",
        )
        return NodeCreateOut(
            node=node.to_out(online=False),
            registrationCode=reg_code,
            composeSnippet=snippet,
        )

    async def get_node(self, node_id: str) -> NodeDoc | None:
        """Fetch node by ``_id`` or return None."""
        doc = await self.coll.find_one({"_id": node_id})
        return NodeDoc.from_doc(doc) if doc else None

    async def _running_tasks_by_node(self) -> dict[str, list[dict[str, Any]]]:
        by_node: dict[str, list[dict[str, Any]]] = {}
        cursor = self.mdb[TASKS_COLLECTION].find(
            {
                "executor": "agent",
                "nodeId": {"$ne": None},
                "state": {"$in": list(ACTIVE_TASK_STATES)},
            },
            {"_id": 1, "crawlId": 1, "nodeId": 1, "state": 1, "startedAt": 1},
        )
        async for doc in cursor:
            nid = doc.get("nodeId")
            if not nid:
                continue
            by_node.setdefault(nid, []).append(
                {
                    "taskId": str(doc["_id"]),
                    "crawlId": doc.get("crawlId"),
                    "state": doc.get("state"),
                    "startedAt": doc.get("startedAt"),
                }
            )
        return by_node

    async def get_node_out(
        self,
        node_id: str,
        *,
        offline_after_seconds: int = 45,
        now: datetime | None = None,
    ) -> NodeOut:
        """Fetch ``NodeOut`` or raise 404."""
        node = await self.get_node(node_id)
        if node is None:
            raise NodeStoreError("node_not_found", 404)
        current_now = now or self.clock()
        running_by_node = await self._running_tasks_by_node()
        return node.to_out(
            online=is_node_online(node, current_now, offline_after_seconds),
            running_tasks=running_by_node.get(node.id, []),
        )

    async def list_nodes(
        self,
        *,
        offline_after_seconds: int = 45,
        now: datetime | None = None,
    ) -> list[NodeOut]:
        """List all nodes enriched with online status and running tasks."""
        current_now = now or self.clock()
        docs = await self.coll.find({}).sort([("created", 1), ("_id", 1)]).to_list(None)
        running_by_node = await self._running_tasks_by_node()
        out: list[NodeOut] = []
        for doc in docs:
            node = NodeDoc.from_doc(doc)
            out.append(
                node.to_out(
                    online=is_node_online(node, current_now, offline_after_seconds),
                    running_tasks=running_by_node.get(node.id, []),
                )
            )
        return out

    async def list_all_docs(self) -> list[NodeDoc]:
        """List raw ``NodeDoc`` records for scheduling."""
        docs = await self.coll.find({}).sort([("_id", 1)]).to_list(None)
        return [NodeDoc.from_doc(doc) for doc in docs]

    async def update_node(
        self,
        node_id: str,
        data: NodeUpdateIn,
        *,
        actor: Any = None,
    ) -> NodeDoc:
        """Update mutable node fields (name, labels, slotsTotal, enabled)."""
        changes = data.model_dump(exclude_unset=True)
        set_doc: dict[str, Any] = {}
        if "name" in changes and changes["name"] is not None:
            name = changes["name"].strip()
            if not name:
                raise NodeStoreError("invalid_node_name", 400)
            set_doc["name"] = name
        if "labels" in changes and changes["labels"] is not None:
            set_doc["labels"] = changes["labels"]
        if "slotsTotal" in changes and changes["slotsTotal"] is not None:
            set_doc["slotsTotal"] = changes["slotsTotal"]
        if "enabled" in changes and changes["enabled"] is not None:
            set_doc["enabled"] = changes["enabled"]

        if not set_doc:
            existing = await self.get_node(node_id)
            if existing is None:
                raise NodeStoreError("node_not_found", 404)
            return existing

        doc = await self.coll.find_one_and_update(
            {"_id": node_id},
            {"$set": set_doc},
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            raise NodeStoreError("node_not_found", 404)
        await self.audit.record("node.update", node_id, actor=actor, details=set_doc)
        return NodeDoc.from_doc(doc)

    async def rotate_code(
        self,
        node_id: str,
        *,
        actor: Any = None,
        main_url: str | None = None,
    ) -> NodeCreateOut:
        """Issue a new registration code; previous token remains valid until re-registered."""
        existing = await self.get_node(node_id)
        if existing is None:
            raise NodeStoreError("node_not_found", 404)
        if existing.revokedAt is not None:
            raise NodeStoreError("node_revoked", 400)

        now = self.clock()
        reg_code = generate_registration_code()
        reg = NodeRegistration(
            codeHash=hash_token(reg_code),
            expiresAt=now + REG_CODE_TTL,
            usedAt=None,
        )
        doc = await self.coll.find_one_and_update(
            {"_id": node_id, "revokedAt": None},
            {"$set": {"registration": reg.model_dump()}},
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            raise NodeStoreError("node_revoked", 400)
        node = NodeDoc.from_doc(doc)
        await self.audit.record("node.rotate", node_id, actor=actor)
        snippet = build_compose_snippet(
            node,
            reg_code,
            main_url=main_url or "https://your-archive.example.com",
        )
        return NodeCreateOut(
            node=node.to_out(online=False),
            registrationCode=reg_code,
            composeSnippet=snippet,
        )

    async def revoke_node(self, node_id: str, *, actor: Any = None) -> NodeDoc:
        """Revoke node token immediately and prevent pending registration."""
        now = self.clock()
        doc = await self.coll.find_one_and_update(
            {"_id": node_id},
            {
                "$set": {
                    "revokedAt": now,
                    "enabled": False,
                    "onlineState": "offline",
                },
                "$unset": {
                    "registration.codeHash": "",
                    "tokenHash": "",
                    "tokenPrefix": "",
                },
            },
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            raise NodeStoreError("node_not_found", 404)
        await self.audit.record("node.revoke", node_id, actor=actor)
        return NodeDoc.from_doc(doc)

    async def delete_node(self, node_id: str, *, actor: Any = None) -> None:
        """Delete a revoked node that has no active tasks."""
        node = await self.get_node(node_id)
        if node is None:
            raise NodeStoreError("node_not_found", 404)
        if node.revokedAt is None:
            raise NodeStoreError("node_not_revoked", 400)

        active = await self.mdb[TASKS_COLLECTION].find_one(
            {
                "nodeId": node_id,
                "state": {"$in": list(ACTIVE_TASK_STATES)},
            },
            {"_id": 1},
        )
        if active is not None:
            raise NodeStoreError("node_has_active_tasks", 400)

        res = await self.coll.delete_one({"_id": node_id, "revokedAt": {"$ne": None}})
        if not res.deleted_count:
            raise NodeStoreError("node_not_revoked", 400)
        await self.audit.record("node.delete", node_id, actor=actor)

    async def register(
        self,
        code: str,
        agent_info: NodeReported | dict[str, Any] | None = None,
        client_ip: str | None = None,
    ) -> NodeRegisterOut:
        """Consume a valid single-use registration code and issue a ``sdn_`` token."""
        if not code.startswith(REG_CODE_PREFIX):
            raise NodeStoreError("invalid_registration_code", 401)

        now = self.clock()
        token = generate_node_token()
        prefix = token[:TOKEN_PREFIX_LEN]
        set_doc: dict[str, Any] = {
            "tokenHash": hash_token(token),
            "tokenPrefix": prefix,
            "registration.usedAt": now,
            "lastSeen": now,
            "lastIp": client_ip,
            "onlineState": "online",
        }
        if agent_info is not None:
            reported = (
                agent_info
                if isinstance(agent_info, NodeReported)
                else NodeReported.model_validate(agent_info)
            )
            set_doc["reported"] = reported.model_dump()

        doc = await self.coll.find_one_and_update(
            {
                "registration.codeHash": hash_token(code),
                "registration.usedAt": None,
                "registration.expiresAt": {"$gt": now},
                "revokedAt": None,
            },
            {"$set": set_doc},
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            raise NodeStoreError("invalid_registration_code", 401)

        node = NodeDoc.from_doc(doc)
        await self.audit.record(
            "node.register",
            node.id,
            details={"ip": client_ip, "tokenPrefix": prefix},
        )
        return NodeRegisterOut(nodeId=node.id, token=token)

    async def authenticate_token(self, token: str) -> NodeDoc | None:
        """Verify ``sdn_`` bearer token against non-revoked ``sd_nodes``."""
        if not token or not token.startswith(NODE_TOKEN_PREFIX):
            return None
        doc = await self.coll.find_one(
            {"tokenHash": hash_token(token), "revokedAt": None}
        )
        return NodeDoc.from_doc(doc) if doc else None

    async def record_heartbeat(
        self,
        node_id: str,
        reported: NodeReported,
        client_ip: str | None = None,
        *,
        offline_after_seconds: int = 45,
        now: datetime | None = None,
    ) -> NodeDoc:
        """Update ``lastSeen``, ``lastIp``, ``reported`` and audit offline->online."""
        current_now = now or self.clock()
        prev_doc = await self.coll.find_one_and_update(
            {"_id": node_id, "revokedAt": None},
            {
                "$set": {
                    "lastSeen": current_now,
                    "lastIp": client_ip,
                    "reported": reported.model_dump(),
                    "onlineState": "online",
                }
            },
            return_document=pymongo.ReturnDocument.BEFORE,
        )
        if not prev_doc:
            raise NodeStoreError("node_not_found", 404)

        prev = NodeDoc.from_doc(prev_doc)
        was_online = prev.onlineState != "offline" and is_node_online(
            prev, current_now, offline_after_seconds
        )
        if not was_online:
            await self.audit.record(
                "node.online",
                node_id,
                details={"ip": client_ip, "prevLastSeen": prev.lastSeen},
            )

        updated = await self.get_node(node_id)
        if updated is None:
            raise NodeStoreError("node_not_found", 404)
        return updated

    async def sweep_offline_nodes(
        self,
        *,
        offline_after_seconds: int = 45,
        now: datetime | None = None,
    ) -> int:
        """Transition timed-out online nodes to ``offline`` and record audit events."""
        current_now = now or self.clock()
        cutoff = current_now - timedelta(seconds=offline_after_seconds)
        cursor = self.coll.find(
            {
                "revokedAt": None,
                "lastSeen": {"$lt": cutoff},
                "onlineState": {"$ne": "offline"},
            }
        )
        transitioned = 0
        async for doc in cursor:
            res = await self.coll.update_one(
                {
                    "_id": doc["_id"],
                    "lastSeen": {"$lt": cutoff},
                    "onlineState": {"$ne": "offline"},
                },
                {"$set": {"onlineState": "offline"}},
            )
            if res.modified_count:
                transitioned += 1
                await self.audit.record(
                    "node.offline",
                    str(doc["_id"]),
                    details={"lastSeen": doc.get("lastSeen")},
                )
        return transitioned
