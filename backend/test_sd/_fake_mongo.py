"""Lightweight in-memory Motor-compatible fake DB for non-Docker unit tests."""

from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import Any

import pymongo
import pymongo.errors


def _get_path(doc: dict[str, Any], path: str) -> tuple[bool, Any]:
    cur: Any = doc
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _set_path(doc: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = copy.deepcopy(value)


def _match_op(actual_exists: bool, actual: Any, cond: dict[str, Any]) -> bool:
    for op, expected in cond.items():
        if op == "$in":
            vals = list(expected)
            if not actual_exists:
                if None not in vals:
                    return False
            elif isinstance(actual, list):
                if not any(item in vals for item in actual):
                    return False
            elif actual not in vals:
                return False
        elif op == "$nin":
            vals = list(expected)
            if actual_exists and actual in vals:
                return False
            if not actual_exists and None in vals:
                return False
        elif op == "$ne":
            if actual_exists and actual == expected:
                return False
            if not actual_exists and expected is None:
                return False
        elif op == "$lte":
            if not actual_exists or actual is None or not (actual <= expected):
                return False
        elif op == "$lt":
            if not actual_exists or actual is None or not (actual < expected):
                return False
        elif op == "$gte":
            if not actual_exists or actual is None or not (actual >= expected):
                return False
        elif op == "$gt":
            if not actual_exists or actual is None or not (actual > expected):
                return False
        else:
            raise ValueError(f"Unsupported query operator: {op}")
    return True


def _matches(doc: dict[str, Any], query: dict[str, Any] | None) -> bool:
    if not query:
        return True
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in expected):
                return False
            continue
        if key == "$and":
            if not all(_matches(doc, sub) for sub in expected):
                return False
            continue

        exists, actual = _get_path(doc, key)
        if isinstance(expected, dict) and any(k.startswith("$") for k in expected):
            if not _match_op(exists, actual, expected):
                return False
        else:
            if not exists:
                if expected is not None:
                    return False
            elif actual != expected:
                return False
    return True


def _project(doc: dict[str, Any], projection: Any) -> dict[str, Any]:
    if not projection:
        return copy.deepcopy(doc)
    if isinstance(projection, list | tuple | set):
        out: dict[str, Any] = {}
        if "_id" in doc:
            out["_id"] = copy.deepcopy(doc["_id"])
        for field in projection:
            exists, val = _get_path(doc, field)
            if exists:
                _set_path(out, field, val)
        return out
    if isinstance(projection, dict):
        include = [k for k, v in projection.items() if v and k != "_id"]
        if include or projection.get("_id") == 1:
            out = {}
            if projection.get("_id", 1) and "_id" in doc:
                out["_id"] = copy.deepcopy(doc["_id"])
            for out_key, spec in projection.items():
                if out_key == "_id" or not spec:
                    continue
                if isinstance(spec, str) and spec.startswith("$"):
                    exists, val = _get_path(doc, spec[1:])
                    if exists:
                        out[out_key] = copy.deepcopy(val)
                else:
                    exists, val = _get_path(doc, out_key)
                    if exists:
                        _set_path(out, out_key, val)
            return out
        out = copy.deepcopy(doc)
        for k, v in projection.items():
            if not v:
                out.pop(k, None)
        return out
    return copy.deepcopy(doc)


def _apply_update(
    doc: dict[str, Any], update: dict[str, Any], *, is_insert: bool
) -> None:
    if is_insert and "$setOnInsert" in update:
        for k, v in update["$setOnInsert"].items():
            _set_path(doc, k, v)
    if "$set" in update:
        for k, v in update["$set"].items():
            _set_path(doc, k, v)
    if "$inc" in update:
        for k, delta in update["$inc"].items():
            _, cur = _get_path(doc, k)
            _set_path(doc, k, (cur or 0) + delta)
    if "$max" in update:
        for k, val in update["$max"].items():
            exists, cur = _get_path(doc, k)
            if not exists or cur is None or val > cur:
                _set_path(doc, k, val)
    if "$addToSet" in update:
        for k, val in update["$addToSet"].items():
            _, cur = _get_path(doc, k)
            arr = list(cur) if isinstance(cur, list) else []
            items = val["$each"] if isinstance(val, dict) and "$each" in val else [val]
            for item in items:
                if item not in arr:
                    arr.append(copy.deepcopy(item))
            _set_path(doc, k, arr)
    if "$push" in update:
        for k, val in update["$push"].items():
            _, cur = _get_path(doc, k)
            arr = list(cur) if isinstance(cur, list) else []
            if isinstance(val, dict) and "$each" in val:
                arr.extend(copy.deepcopy(val["$each"]))
                if "$slice" in val:
                    sl = val["$slice"]
                    if sl < 0:
                        arr = arr[sl:]
                    elif sl == 0:
                        arr = []
                    else:
                        arr = arr[:sl]
            else:
                arr.append(copy.deepcopy(val))
            _set_path(doc, k, arr)


class FakeCursor:
    """Async cursor supporting sort, skip, limit, to_list, and async iteration."""

    def __init__(self, docs: list[dict[str, Any]]):
        self._docs = docs
        self._sort_spec: list[tuple[str, int]] | None = None
        self._skip = 0
        self._limit: int | None = None
        self._iter_idx = 0
        self._materialized: list[dict[str, Any]] | None = None

    def sort(
        self, key_or_list: str | list[tuple[str, int]], direction: int = 1
    ) -> FakeCursor:
        if isinstance(key_or_list, str):
            self._sort_spec = [(key_or_list, direction)]
        else:
            self._sort_spec = list(key_or_list)
        return self

    def skip(self, n: int) -> FakeCursor:
        self._skip = n
        return self

    def limit(self, n: int) -> FakeCursor:
        self._limit = n
        return self

    def _materialize(self) -> list[dict[str, Any]]:
        if self._materialized is not None:
            return self._materialized
        items = [copy.deepcopy(d) for d in self._docs]
        if self._sort_spec:
            for field, direction in reversed(self._sort_spec):
                items.sort(
                    key=lambda d, f=field: (
                        _get_path(d, f)[1] is None,
                        _get_path(d, f)[1],
                    ),
                    reverse=(direction < 0),
                )
        if self._skip:
            items = items[self._skip :]
        if self._limit is not None and self._limit > 0:
            items = items[: self._limit]
        self._materialized = items
        return items

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        items = self._materialize()
        if length is not None:
            return items[:length]
        return items

    def __aiter__(self) -> FakeCursor:
        self._iter_idx = 0
        return self

    async def __anext__(self) -> dict[str, Any]:
        items = self._materialize()
        if self._iter_idx >= len(items):
            raise StopAsyncIteration
        item = items[self._iter_idx]
        self._iter_idx += 1
        return item


class FakeUpdateResult:
    def __init__(
        self, matched_count: int, modified_count: int, upserted_id: Any = None
    ):
        self.matched_count = matched_count
        self.modified_count = modified_count
        self.upserted_id = upserted_id


class FakeInsertResult:
    def __init__(self, inserted_id: Any):
        self.inserted_id = inserted_id


class FakeCollection:
    """In-memory async collection matching Motor subset used by Star Dream."""

    def __init__(self, name: str, *, unique_fields: Iterable[str] = ()):
        self.name = name
        self.docs: list[dict[str, Any]] = []
        self.unique_fields = tuple(unique_fields)
        self.indexes: list[Any] = []

    def _check_unique(
        self, candidate: dict[str, Any], *, exclude_idx: int | None = None
    ) -> None:
        for idx, existing in enumerate(self.docs):
            if exclude_idx is not None and idx == exclude_idx:
                continue
            if "_id" in candidate and existing.get("_id") == candidate.get("_id"):
                raise pymongo.errors.DuplicateKeyError("duplicate _id")
            for field in self.unique_fields:
                exists_c, val_c = _get_path(candidate, field)
                exists_e, val_e = _get_path(existing, field)
                if exists_c and exists_e and val_c == val_e:
                    raise pymongo.errors.DuplicateKeyError(f"duplicate {field}")

    async def create_index(self, keys: Any, **kwargs: Any) -> str:
        self.indexes.append((keys, kwargs))
        if kwargs.get("unique") and isinstance(keys, str):
            if keys not in self.unique_fields:
                self.unique_fields = (*self.unique_fields, keys)
        return kwargs.get("name") or str(keys)

    async def insert_one(self, doc: dict[str, Any]) -> FakeInsertResult:
        stored = copy.deepcopy(doc)
        self._check_unique(stored)
        self.docs.append(stored)
        return FakeInsertResult(stored.get("_id"))

    async def insert_many(self, docs: Iterable[dict[str, Any]]) -> None:
        for doc in docs:
            await self.insert_one(doc)

    async def find_one(
        self, query: dict[str, Any] | None = None, projection: Any = None
    ) -> dict[str, Any] | None:
        for doc in self.docs:
            if _matches(doc, query):
                return _project(doc, projection)
        return None

    def find(
        self, query: dict[str, Any] | None = None, projection: Any = None
    ) -> FakeCursor:
        matched = [
            _project(doc, projection) for doc in self.docs if _matches(doc, query)
        ]
        return FakeCursor(matched)

    async def count_documents(self, query: dict[str, Any] | None = None) -> int:
        return sum(1 for doc in self.docs if _matches(doc, query))

    async def update_one(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
        *,
        upsert: bool = False,
    ) -> FakeUpdateResult:
        for idx, doc in enumerate(self.docs):
            if _matches(doc, query):
                candidate = copy.deepcopy(doc)
                _apply_update(candidate, update, is_insert=False)
                self._check_unique(candidate, exclude_idx=idx)
                self.docs[idx] = candidate
                return FakeUpdateResult(1, 1)
        if upsert:
            new_doc: dict[str, Any] = {}
            for k, v in query.items():
                if not k.startswith("$") and not isinstance(v, dict):
                    _set_path(new_doc, k, v)
            _apply_update(new_doc, update, is_insert=True)
            self._check_unique(new_doc)
            self.docs.append(new_doc)
            return FakeUpdateResult(0, 0, upserted_id=new_doc.get("_id"))
        return FakeUpdateResult(0, 0)

    async def find_one_and_update(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
        *,
        return_document: Any = pymongo.ReturnDocument.BEFORE,
        upsert: bool = False,
    ) -> dict[str, Any] | None:
        for idx, doc in enumerate(self.docs):
            if _matches(doc, query):
                before = copy.deepcopy(doc)
                candidate = copy.deepcopy(doc)
                _apply_update(candidate, update, is_insert=False)
                self._check_unique(candidate, exclude_idx=idx)
                self.docs[idx] = candidate
                after = copy.deepcopy(candidate)
                return (
                    after if return_document == pymongo.ReturnDocument.AFTER else before
                )
        if upsert:
            new_doc: dict[str, Any] = {}
            for k, v in query.items():
                if not k.startswith("$") and not isinstance(v, dict):
                    _set_path(new_doc, k, v)
            _apply_update(new_doc, update, is_insert=True)
            self._check_unique(new_doc)
            self.docs.append(new_doc)
            if return_document == pymongo.ReturnDocument.AFTER:
                return copy.deepcopy(new_doc)
        return None


class FakeDatabase:
    """In-memory database mapping collection names to ``FakeCollection``."""

    def __init__(self) -> None:
        self._collections: dict[str, FakeCollection] = {}

    def __getitem__(self, name: str) -> FakeCollection:
        if name not in self._collections:
            unique = ("crawlId",) if name == "sd_crawl_tasks" else ()
            self._collections[name] = FakeCollection(name, unique_fields=unique)
        return self._collections[name]
