"""Dedupe proxy: a real Redis client talks through it to a small in-memory Redis."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
import redis.asyncio as aioredis

from sd_agent import dedupe_proxy
from sd_agent.config import InvalidCrawlerArgsError, validate_and_build_crawler_args
from sd_agent.dedupe_proxy import DedupeProxy, encode, read_command

HASHES = [f"{number:064x}" for number in range(300)]


class MiniRedis:
    """Hashes and lists in numbered databases, enough for the crawler's commands."""

    def __init__(self) -> None:
        self.dbs: dict[int, dict[str, Any]] = defaultdict(dict)
        self.log: list[tuple[int, list[str]]] = []

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        number = 0
        try:
            while (raw := await read_command(reader)) is not None:
                name, *args = [part.decode() for part in raw]
                db = self.dbs[number]
                self.log.append((number, [name.upper(), *args]))
                if name.upper() == "SELECT":
                    number = int(args[0])
                    reply = b"+OK\r\n"
                elif name.upper() == "HGET":
                    reply = self.bulk(db.get(args[0], {}).get(args[1]))
                elif name.upper() == "HMGET":
                    values = [self.bulk(db.get(args[0], {}).get(key)) for key in args[1:]]
                    reply = b"*%d\r\n" % len(values) + b"".join(values)
                elif name.upper() in ("HSET", "HSETNX"):
                    key = db.setdefault(args[0], {})
                    new = args[1] not in key
                    if new or name.upper() == "HSET":
                        key[args[1]] = args[2]
                    reply = b":%d\r\n" % new
                elif name.upper() == "RPUSH":
                    db.setdefault(args[0], []).extend(args[1:])
                    reply = b":%d\r\n" % len(db[args[0]])
                elif name.upper() == "LINDEX":
                    items = db.get(args[0], [])
                    index = int(args[1])
                    reply = self.bulk(items[index] if index < len(items) else None)
                else:
                    reply = b"-ERR unknown command\r\n"
                writer.write(reply)
        except (OSError, EOFError):
            pass
        finally:
            writer.close()

    @staticmethod
    def bulk(value: str | None) -> bytes:
        if value is None:
            return b"$-1\r\n"
        return b"$%d\r\n%b\r\n" % (len(value.encode()), value.encode())


@pytest_asyncio.fixture
async def env():
    store = MiniRedis()
    server = await asyncio.start_server(store.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    clients = []
    calls: list[tuple[str, str, list[str]]] = []
    state = SimpleNamespace(store=store, calls=calls, known={}, fail=None, clients=clients)

    def client(url: str):
        made = aioredis.from_url(url, decode_responses=True, protocol=2)
        clients.append(made)
        return made

    async def lookup(task_id: str, lease_id: str, hashes: list[str]) -> dict[str, Any]:
        calls.append((task_id, lease_id, hashes))
        if state.fail:
            await state.fail()
        return {key: state.known[key] for key in hashes if key in state.known}

    proxy = DedupeProxy(
        f"redis://127.0.0.1:{port}",
        redis_client=lambda slot: client(f"redis://127.0.0.1:{port}/{slot}"),
        lookup=lookup,
        host="127.0.0.1",
        port=0,
    )
    await proxy.start("127.0.0.1")
    proxy.register(task_id="t1", lease_id="l1", crawl_id="new", slot=3, token="secret")
    state.proxy, state.client = proxy, client
    yield state
    for made in clients:
        await made.aclose()
    await proxy.close()
    server.close()


def hit(crawl_id: str = "old", index: int = 1) -> dict[str, Any]:
    return {
        "crawlId": crawl_id,
        "index": index,
        "url": "https://a.test/x?y=1",
        "ts": "20251221101010",
        "size": 5000,
        "filename": "old-1.wacz",
        "fileSize": 9,
        "fileHash": "sha256:ab",
    }


async def crawler_lookup(redis, digest: str, own: str = "new") -> tuple[str, str | None]:
    """The two reads of the crawler's getHashDupe."""
    source = await redis.hget("alldupes", digest) or own
    return source, await redis.hget(f"h:{source}", digest)


async def test_hit_is_served_in_the_layout_the_crawler_reads(env):
    env.known[HASHES[1]] = hit()
    redis = env.client(env.proxy.url("t1"))
    assert await crawler_lookup(redis, HASHES[1]) == (
        "old",
        "1 20251221101010 https://a.test/x?y=1 5000",
    )
    assert json.loads(await redis.lindex("c:old:wacz", 1)) == {
        "filename": "old-1.wacz",
        "size": 9,
        "hash": "sha256:ab",
    }
    # The answer is kept, and only this crawl's database was used.
    await crawler_lookup(redis, HASHES[1])
    assert env.calls == [("t1", "l1", [HASHES[1]])]
    assert {number for number, args in env.store.log if args[0] in ("HGET", "HSET")} == {3}


async def test_miss_uses_the_crawl_itself_without_asking_again(env):
    redis = env.client(env.proxy.url("t1"))
    assert await crawler_lookup(redis, HASHES[2]) == ("new", None)
    await redis.hsetnx("h:new", HASHES[2], "0 20251221101010 https://b.test/ 2000")
    assert (await crawler_lookup(redis, HASHES[2]))[1].endswith("https://b.test/ 2000")
    assert len(env.calls) == 1
    await redis.rpush("c:new:wacz", '{"filename":"mine.wacz"}')
    assert await redis.lindex("c:new:wacz", 0) == '{"filename":"mine.wacz"}'


async def test_pipelined_lookups_are_batched_and_stay_in_order(env):
    env.known.update({key: hit(f"crawl-{n}") for n, key in enumerate(HASHES) if n % 3 == 0})
    redis = env.client(env.proxy.url("t1"))
    pipe = redis.pipeline(transaction=False)
    for key in HASHES:
        pipe.hget("alldupes", key)
    replies = await pipe.execute()
    assert replies == [f"crawl-{n}" if n % 3 == 0 else None for n in range(300)]
    assert len(env.calls) <= 6 and max(len(call[2]) for call in env.calls) <= 100


async def test_outage_counts_as_new_content_and_pauses(env, monkeypatch):
    monkeypatch.setattr(dedupe_proxy, "LOOKUP_TIMEOUT_SECONDS", 0.05)
    env.known.update({key: hit() for key in HASHES})

    async def refuse():
        raise ConnectionError("down")

    async def hang():
        await asyncio.sleep(10)

    redis = env.client(env.proxy.url("t1"))
    env.fail = refuse
    assert (await crawler_lookup(redis, HASHES[0]))[1] is None
    env.fail = hang
    assert (await crawler_lookup(redis, HASHES[1]))[1] is None
    assert (await crawler_lookup(redis, HASHES[2]))[1] is None
    assert len(env.calls) == 3
    # Paused: no more waiting for a server that does not answer.
    env.fail = None
    assert (await crawler_lookup(redis, HASHES[3]))[1] is None
    assert len(env.calls) == 3
    env.proxy._by_task["t1"].paused_until = 0
    assert (await crawler_lookup(redis, HASHES[4]))[0] == "old"


async def test_only_registered_crawls_get_in_and_lose_access_at_the_end(env):
    url = env.proxy.url("t1")
    reader, writer = await asyncio.open_connection("127.0.0.1", env.proxy.port)
    writer.write(encode("AUTH", "sd", "wrong"))
    assert await reader.read() == b""
    writer.close()
    reader, writer = await asyncio.open_connection("127.0.0.1", env.proxy.port)
    writer.write(encode("HGET", "alldupes", HASHES[0]))
    assert await reader.read() == b""
    writer.close()
    assert env.store.log == []

    redis = env.client(url)
    # A crawler cannot leave its database or run other commands.
    await redis.execute_command("SELECT", 9)
    await redis.hset("h:new", "a", "b")
    assert env.store.dbs[3]["h:new"] == {"a": "b"} and not env.store.dbs[9]
    with pytest.raises(aioredis.ResponseError):
        await redis.flushall()

    await env.proxy.unregister("t1")
    assert env.proxy.url("t1") is None
    with pytest.raises(aioredis.ConnectionError):
        await redis.hget("alldupes", HASHES[0])


def test_dedupe_url_comes_from_the_agent_only():
    args = {"redis_store_url": "redis://redis:6379/0"}
    argv = validate_and_build_crawler_args(
        {}, redis_dedupe_url="redis://sd:t-_@agent:6380/0", **args
    )
    assert argv[-2:] == ["--redisDedupeUrl", "redis://sd:t-_@agent:6380/0"]
    assert "--redisDedupeUrl" not in validate_and_build_crawler_args({}, **args)
    with pytest.raises(InvalidCrawlerArgsError):
        validate_and_build_crawler_args({"redisDedupeUrl": "redis://evil:6379"}, **args)
    with pytest.raises(InvalidCrawlerArgsError):
        validate_and_build_crawler_args({}, redis_dedupe_url="http://evil", **args)


async def test_known_content_does_not_hide_an_outage(env, monkeypatch):
    monkeypatch.setattr(dedupe_proxy, "LOOKUP_TIMEOUT_SECONDS", 0.05)
    redis = env.client(env.proxy.url("t1"))
    await redis.hset("h:new", HASHES[0], "0 20251221101010 https://b.test/ 2000")

    async def hang():
        await asyncio.sleep(10)

    env.fail = hang
    for number in range(1, 8):
        await crawler_lookup(redis, HASHES[number])
        await crawler_lookup(redis, HASHES[0])
    assert len(env.calls) == 3


async def test_very_long_addresses_pass_and_larger_commands_are_only_refused(env, monkeypatch):
    redis = env.client(env.proxy.url("t1"))
    value = "0 20251221101010 https://b.test/" + "x" * (3 << 20) + " 2000"
    await redis.hsetnx("h:new", HASHES[0], value)
    assert await redis.hget("h:new", HASHES[0]) == value

    monkeypatch.setattr(dedupe_proxy, "MAX_COMMAND_BYTES", 100_000)
    connection = await redis.connection_pool.get_connection()
    await connection.send_command("HSET", "h:new", "a", "x" * 200_000, "b", "y" * 70_000)
    with pytest.raises(aioredis.ResponseError):
        await connection.read_response()
    # The same connection still works.
    await connection.send_command("HSET", "h:new", "c", "d")
    assert await connection.read_response() == 1
    await redis.connection_pool.release(connection)
    assert "a" not in env.store.dbs[3]["h:new"]


async def test_strangers_cannot_fill_memory_or_every_seat(env, monkeypatch):
    monkeypatch.setattr(dedupe_proxy, "MAX_GREETINGS", 2)
    for start in (b"*1024\r\n", b"*2\r\n$1000000\r\n"):
        reader, writer = await asyncio.open_connection("127.0.0.1", env.proxy.port)
        writer.write(start)
        assert await reader.read() == b""
        writer.close()
    idle = [await asyncio.open_connection("127.0.0.1", env.proxy.port) for _ in range(3)]
    assert await idle[2][0].read() == b""
    for _, writer in idle:
        writer.close()
    async with asyncio.timeout(2):
        while env.proxy._greetings:
            await asyncio.sleep(0.01)
    assert await env.client(env.proxy.url("t1")).hget("h:new", "a") is None


async def test_client_commands_that_affect_others_are_refused(env):
    redis = env.client(env.proxy.url("t1"))
    with pytest.raises(aioredis.ResponseError):
        await redis.execute_command("CLIENT", "PAUSE", "1000")
    assert ["CLIENT", "PAUSE", "1000"] not in [args for _, args in env.store.log]


async def test_nothing_is_written_after_the_end(env):
    env.known[HASHES[0]] = hit()
    task = env.proxy._by_task["t1"]
    closing = asyncio.create_task(env.proxy.unregister("t1"))
    await asyncio.sleep(0)
    assert task.prepare(HASHES[0]) is None
    await closing
    assert not task._flushes and not env.store.dbs[3]
