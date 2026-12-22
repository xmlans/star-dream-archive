"""Redis-protocol proxy that gives crawlers read-only access to the dedupe index.

The crawler expects a Redis with the whole index (``--redisDedupeUrl``). Here it
gets this node's own Redis, and the proxy fetches the entries it asks about from
the control plane just before each lookup reaches Redis:

- ``HGET alldupes <hash>``: ask the control plane, store a hit in the slot's
  Redis in the layout the crawler expects, then forward the command.
- ``LINDEX c:<other crawl>:wacz <n>``: read the file details stored with a hit.
- everything else the crawler's dedupe code uses is forwarded unchanged.

Every client command becomes exactly one Redis command, so replies are copied
back without parsing and always stay in order.

A lookup never fails a crawl. If the control plane is slow or unreachable the
content counts as new and is stored in full.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

logger = logging.getLogger("sd_agent.dedupe")

INDEX_KEY = b"alldupes"
BATCH_SIZE = 100
BATCH_SECONDS = 0.02
LOOKUP_TIMEOUT_SECONDS = 3.0
MAX_FAILURES = 3
PAUSE_SECONDS = 30.0
AUTH_TIMEOUT_SECONDS = 10.0
# Connections that have not sent a password yet, and the size of their command.
MAX_GREETINGS = 64
MAX_GREETING_BYTES = 512
MAX_QUEUED = 1000
MAX_ARGS = 1024
# Browsers accept addresses of about 2 MB, and the crawler stores them.
MAX_COMMAND_BYTES = 8 << 20
# Larger commands wait until those before them are sent.
QUEUED_COMMAND_BYTES = 64 << 10
# What Redis itself accepts for one argument.
MAX_BULK_BYTES = 512 << 20

# What the crawler's dedupe code and its Redis client send.
ALLOWED = frozenset(
    b"CLIENT DEL HGET HGETALL HINCRBY HSCAN HSET HSETNX INFO LINDEX LLEN LSET PING "
    b"QUIT RPUSH SADD SCARD SELECT SISMEMBER SMEMBERS SMOVE SPOP SREM".split()
)

Lookup = Callable[[str, str, list[str]], Awaitable[dict[str, Any]]]


class ProtocolError(ValueError):
    """The peer does not speak the expected subset of the Redis protocol."""


def encode(*args: bytes | str | int) -> bytes:
    """One Redis command as sent by clients."""
    parts = [b"*%d\r\n" % len(args)]
    for arg in args:
        raw = arg if isinstance(arg, bytes) else str(arg).encode()
        parts.append(b"$%d\r\n%b\r\n" % (len(raw), raw))
    return b"".join(parts)


async def read_command(reader: asyncio.StreamReader) -> list[bytes] | None:
    """Read one command, None when the client has closed the connection.

    A command that is too large is skipped and returned as an empty list. If the
    connection were closed instead, the crawler would send it again forever.
    """
    head = await reader.readline()
    if not head:
        return None
    args = []
    left = MAX_COMMAND_BYTES
    for _ in range(_length(head, b"*", MAX_ARGS)):
        size = _length(await reader.readline(), b"$", MAX_BULK_BYTES)
        left -= size
        if left >= 0:
            args.append((await reader.readexactly(size + 2))[:-2])
            continue
        args.clear()
        size += 2
        while size:
            size -= len(await reader.readexactly(min(size, 1 << 16)))
    return args if left >= 0 else []


async def read_password(reader: asyncio.StreamReader) -> bytes | None:
    """The password of an ``AUTH`` command, which must come first."""
    count = _length(await reader.readline(), b"*", 3)
    args = []
    for _ in range(count):
        size = _length(await reader.readline(), b"$", MAX_GREETING_BYTES)
        args.append((await reader.readexactly(size + 2))[:-2])
    return args[-1] if len(args) > 1 and args[0].upper() == b"AUTH" else None


def _length(line: bytes, kind: bytes, limit: int) -> int:
    digits = line[1:].strip()
    if line[:1] != kind or not digits.isdigit() or not 0 <= int(digits) <= limit:
        raise ProtocolError(line[:40])
    if kind == b"*" and int(digits) == 0:
        raise ProtocolError("empty command")
    return int(digits)


def _files_key(crawl_id: str) -> str:
    return f"sd:wacz:{crawl_id}"


@dataclass(eq=False)
class DedupeTask:
    """One crawl that may use the proxy."""

    task_id: str
    lease_id: str
    crawl_id: str
    slot: int
    token: str
    redis: Any
    lookup: Lookup
    connections: set[asyncio.Task[None]] = field(default_factory=set)
    reached: bool = False
    closed: bool = False
    failures: int = 0
    paused_until: float = 0.0
    _waiting: dict[str, asyncio.Future[None]] = field(default_factory=dict)
    _batch: list[str] = field(default_factory=list)
    _flushes: set[asyncio.Task[None]] = field(default_factory=set)

    def prepare(self, digest: str) -> asyncio.Future[None] | None:
        """Start fetching one entry. The result is only that Redis is ready."""
        if self.closed or time.monotonic() < self.paused_until:
            return None
        waiting = self._waiting.get(digest)
        if waiting is None:
            waiting = self._waiting[digest] = asyncio.get_running_loop().create_future()
            self._batch.append(digest)
            if len(self._batch) == 1:
                self._start(self._batch)
            if len(self._batch) >= BATCH_SIZE:
                # Closed here, as this can be reached many times before any
                # other task runs.
                self._batch = []
        return waiting

    def _start(self, batch: list[str]) -> None:
        flush = asyncio.create_task(self._flush(batch))
        self._flushes.add(flush)
        flush.add_done_callback(self._flushes.discard)

    async def _flush(self, batch: list[str]) -> None:
        await asyncio.sleep(BATCH_SECONDS)
        if self._batch is batch:
            self._batch = []
        try:
            async with asyncio.timeout(LOOKUP_TIMEOUT_SECONDS):
                await self._fetch(batch)
        except Exception as exc:  # pylint: disable=broad-except
            self.failures += 1
            if self.failures >= MAX_FAILURES:
                self.failures = 0
                self.paused_until = time.monotonic() + PAUSE_SECONDS
                logger.warning(
                    "Dedupe index unavailable for task %s, storing everything for %.0fs: %s",
                    self.task_id,
                    PAUSE_SECONDS,
                    exc or type(exc).__name__,
                )
        finally:
            for digest in batch:
                waiting = self._waiting.pop(digest, None)
                if waiting is not None and not waiting.done():
                    waiting.set_result(None)

    async def _fetch(self, batch: list[str]) -> None:
        # Repeats within this crawl and earlier hits need no request.
        pipe = self.redis.pipeline(transaction=False)
        pipe.hmget(INDEX_KEY, batch)
        pipe.hmget(f"h:{self.crawl_id}", batch)
        shared, own = await pipe.execute()
        unknown = [
            digest for digest, *local in zip(batch, shared, own, strict=True) if not any(local)
        ]
        if not unknown:
            return
        found = await self.lookup(self.task_id, self.lease_id, unknown)
        self.failures = 0
        if not found:
            return
        pipe = self.redis.pipeline(transaction=False)
        for digest, item in found.items():
            source, index = str(item["crawlId"]), int(item["index"])
            value = f"{index} {item['ts']} {item['url']} {int(item['size'])}"
            file = {"filename": item["filename"], "size": item["fileSize"]}
            file["hash"] = item["fileHash"]
            pipe.hset(f"h:{source}", digest, value)
            pipe.hset(_files_key(source), str(index), json.dumps(file))
            # Last: this is the entry that makes the crawler use the others.
            pipe.hset(INDEX_KEY, digest, source)
        await pipe.execute()

    def translate(self, args: list[bytes]) -> tuple[bytes, asyncio.Future[None] | None]:
        """The Redis command for one client command, and what it has to wait for."""
        name = args[0].upper() if args else b""
        if name not in ALLOWED:
            return encode("SD.DENIED"), None
        # Other subcommands act on every client of this Redis.
        if name == b"CLIENT" and args[1:2] and args[1].upper() not in (b"SETINFO", b"SETNAME"):
            return encode("SD.DENIED"), None
        if name == b"SELECT":
            return encode("SELECT", self.slot), None
        if name == b"HGET" and len(args) == 3 and args[1] == INDEX_KEY:
            digest = args[2].decode("ascii", "replace")
            return encode(*args), self.prepare(digest)
        if name == b"LINDEX" and len(args) == 3:
            key = args[1].decode("utf-8", "replace")
            if key.startswith("c:") and key.endswith(":wacz"):
                source = key[2:-5]
                if source != self.crawl_id:
                    return encode("HGET", _files_key(source), args[2]), None
        return encode(*args), None

    async def close(self) -> None:
        """Stop writing to the slot. Another crawl may get it next."""
        self.closed = True
        tasks = [*self.connections, *self._flushes]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for waiting in self._waiting.values():
            waiting.cancel()
        self._waiting.clear()


class DedupeProxy:
    """Listens on the crawl network. Each crawl has its own password."""

    def __init__(
        self,
        redis_url: str,
        *,
        redis_client: Callable[[int], Any],
        lookup: Lookup,
        host: str,
        port: int,
    ) -> None:
        parts = urlsplit(redis_url)
        self._redis_address = parts.hostname or "redis", parts.port or 6379
        self._redis_auth: list[str] = []
        if parts.password:
            self._redis_auth = ["AUTH", unquote(parts.username or "default")]
            self._redis_auth.append(unquote(parts.password))
        self._redis_client = redis_client
        self._lookup = lookup
        self.host = host
        self.port = port
        self._by_token: dict[bytes, DedupeTask] = {}
        self._by_task: dict[str, DedupeTask] = {}
        self._server: asyncio.Server | None = None
        self._greetings = 0

    async def start(self, bind: str = "0.0.0.0") -> None:
        self._server = await asyncio.start_server(self._serve, bind, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        logger.info("Dedupe proxy listening on %s:%d", bind, self.port)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for task_id in list(self._by_task):
            await self.unregister(task_id)

    def register(
        self, *, task_id: str, lease_id: str, crawl_id: str, slot: int, token: str
    ) -> None:
        task = DedupeTask(
            task_id, lease_id, crawl_id, slot, token, self._redis_client(slot), self._lookup
        )
        self._by_task[task_id] = task
        self._by_token[token.encode()] = task

    async def unregister(self, task_id: str) -> None:
        task = self._by_task.pop(task_id, None)
        if task is not None:
            self._by_token.pop(task.token.encode(), None)
            await task.close()

    async def keep_only(self, task_ids: set[str]) -> None:
        """Forget tasks that turned out to have ended."""
        for task_id in set(self._by_task) - task_ids:
            await self.unregister(task_id)

    def url(self, task_id: str) -> str | None:
        """``--redisDedupeUrl`` for a registered crawl."""
        task = self._by_task.get(task_id)
        if task is None:
            return None
        return f"redis://sd:{task.token}@{self.host}:{self.port}/{task.slot}"

    def never_reached(self, task_id: str) -> bool:
        """The crawl uses the proxy, but has not connected since it was registered."""
        task = self._by_task.get(task_id)
        return task is not None and not task.reached

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task: DedupeTask | None = None
        current = asyncio.current_task()
        assert current is not None
        try:
            if self._greetings >= MAX_GREETINGS:
                return
            self._greetings += 1
            try:
                async with asyncio.timeout(AUTH_TIMEOUT_SECONDS):
                    password = await read_password(reader)
            finally:
                self._greetings -= 1
            if password is not None:
                task = self._by_token.get(password)
            if task is None:
                # Closing makes the crawler's client reconnect later. An error
                # reply would make it fail the commands it has queued.
                return
            task.connections.add(current)
            task.reached = True
            await self._relay(task, reader, writer)
        except asyncio.CancelledError:
            # The task is over, or the agent stops. Nobody awaits this handler.
            pass
        except (OSError, EOFError, TimeoutError, ValueError) as exc:
            logger.debug("Dedupe connection closed: %s", exc)
        finally:
            if task is not None:
                task.connections.discard(current)
            writer.close()

    async def _relay(
        self, task: DedupeTask, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        redis_reader, redis_writer = await asyncio.open_connection(*self._redis_address)
        try:
            setup = [["SELECT", str(task.slot)]]
            if self._redis_auth:
                setup.insert(0, self._redis_auth)
            for command in setup:
                redis_writer.write(encode(*command))
                if await redis_reader.readline() != b"+OK\r\n":
                    raise ProtocolError("Redis refused the connection")
            writer.write(b"+OK\r\n")

            queue: asyncio.Queue[tuple[bytes, asyncio.Future[None] | None] | None] = asyncio.Queue(
                MAX_QUEUED
            )
            await _first_done(
                (
                    _receive(task, reader, queue),
                    _send(queue, redis_writer),
                    _copy(redis_reader, writer),
                )
            )
        finally:
            redis_writer.close()


async def _first_done(jobs: Iterable[Awaitable[None]]) -> None:
    """Run until one job ends, then stop the others and pass on its error."""
    tasks = [asyncio.ensure_future(job) for job in jobs]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            raise result


async def _receive(task: DedupeTask, reader: asyncio.StreamReader, queue: asyncio.Queue) -> None:
    # Reading ahead lets lookups of one connection share a request.
    while (args := await read_command(reader)) is not None:
        if sum(map(len, args)) > QUEUED_COMMAND_BYTES:
            await queue.join()
        await queue.put(task.translate(args))
    # Let commands that were already sent reach Redis.
    await queue.put(None)
    await asyncio.Event().wait()


async def _send(queue: asyncio.Queue, redis_writer: asyncio.StreamWriter) -> None:
    while (item := await queue.get()) is not None:
        command, ready = item
        if ready is not None:
            # Shared with other connections that asked for the same hash.
            await asyncio.shield(ready)
        redis_writer.write(command)
        await redis_writer.drain()
        queue.task_done()


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(1 << 16):
        writer.write(data)
        await writer.drain()
