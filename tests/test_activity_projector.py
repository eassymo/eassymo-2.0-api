"""Tests for M2: ActivityRepository, Activity projector, index script, and market stats."""

from __future__ import annotations

import copy
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from unittest.mock import MagicMock, patch

sys.modules.setdefault("app.config.database", MagicMock())

import pytest
from bson import ObjectId
from pymongo import ReadPreference, ReplaceOne, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.repositories import ActivityRepository as repo
from app.services.activity import projector
from scripts import create_activity_indexes as idx_script
from scripts import run_activity_projector as runner_script


# ---------------------------------------------------------------------------
# Minimal faithful in-memory Mongo DB stand-in (no mongomock installed)
# ---------------------------------------------------------------------------


def _get_path(doc: Dict[str, Any], path: str) -> Tuple[bool, Any]:
    cur: Any = doc
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _set_path(doc: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        if part not in cur or not isinstance(cur[part], dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def _cmp_lt(a: Any, b: Any) -> bool:
    if isinstance(a, datetime) and isinstance(b, datetime):
        aa = a.replace(tzinfo=timezone.utc) if a.tzinfo is None else a.astimezone(timezone.utc)
        bb = b.replace(tzinfo=timezone.utc) if b.tzinfo is None else b.astimezone(timezone.utc)
        return aa < bb
    return a < b


def _cmp_eq(a: Any, b: Any) -> bool:
    if isinstance(a, datetime) and isinstance(b, datetime):
        aa = a.replace(tzinfo=timezone.utc) if a.tzinfo is None else a.astimezone(timezone.utc)
        bb = b.replace(tzinfo=timezone.utc) if b.tzinfo is None else b.astimezone(timezone.utc)
        return aa == bb
    return a == b


def _match_value(val: Any, cond: Any, exists: bool) -> bool:
    if isinstance(cond, dict) and any(k.startswith("$") for k in cond):
        for op, target in cond.items():
            if op == "$exists":
                if bool(target) != exists:
                    return False
            elif op == "$eq":
                if not (exists and _cmp_eq(val, target)):
                    return False
            elif op == "$ne":
                if isinstance(val, list):
                    if target in val:
                        return False
                elif exists and _cmp_eq(val, target):
                    return False
            elif op == "$in":
                targets = list(target)
                if isinstance(val, list):
                    if not any(any(_cmp_eq(item, t) for t in targets) for item in val):
                        return False
                elif not exists or not any(_cmp_eq(val, t) for t in targets):
                    return False
            elif op == "$nin":
                targets = list(target)
                if exists and any(_cmp_eq(val, t) for t in targets):
                    return False
            elif op == "$gt":
                if not exists or val is None or type(val) is not type(target) and not (
                    isinstance(val, (int, float)) and isinstance(target, (int, float))
                ):
                    return False
                if not _cmp_lt(target, val):
                    return False
            elif op == "$gte":
                if not exists or val is None:
                    return False
                if isinstance(val, datetime) != isinstance(target, datetime):
                    if not (isinstance(val, (int, float)) and isinstance(target, (int, float))):
                        return False
                if type(val) is str and type(target) is not str:
                    return False
                if type(target) is str and type(val) is not str:
                    return False
                if _cmp_lt(val, target):
                    return False
            elif op == "$lt":
                if not exists or val is None:
                    return False
                if isinstance(val, datetime) != isinstance(target, datetime):
                    if not (isinstance(val, (int, float)) and isinstance(target, (int, float))):
                        return False
                if not _cmp_lt(val, target):
                    return False
            elif op == "$lte":
                if not exists or val is None:
                    return False
                if isinstance(val, datetime) != isinstance(target, datetime):
                    if not (isinstance(val, (int, float)) and isinstance(target, (int, float))):
                        return False
                if _cmp_lt(target, val):
                    return False
        return True
    if not exists:
        return cond is None and False
    if isinstance(val, list):
        return any(_cmp_eq(item, cond) for item in val)
    return _cmp_eq(val, cond)


def _matches(doc: Dict[str, Any], flt: Optional[Dict[str, Any]]) -> bool:
    if not flt:
        return True
    for k, v in flt.items():
        if k == "$or":
            if not any(_matches(doc, sub) for sub in v):
                return False
        elif k == "$and":
            if not all(_matches(doc, sub) for sub in v):
                return False
        else:
            exists, val = _get_path(doc, k)
            if not _match_value(val, v, exists):
                return False
    return True


def _apply_projection(doc: Dict[str, Any], projection: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = copy.deepcopy(doc)
    if not projection:
        return out
    includes = [k for k, v in projection.items() if v]
    excludes = [k for k, v in projection.items() if not v]
    if includes:
        res: Dict[str, Any] = {}
        if projection.get("_id", 1):
            if "_id" in out:
                res["_id"] = out["_id"]
        for path in includes:
            if path == "_id":
                continue
            exists, val = _get_path(out, path)
            if exists:
                _set_path(res, path, val)
        return res
    for path in excludes:
        out.pop(path, None)
    return out


class FakeCursor:
    def __init__(self, docs: List[Dict[str, Any]]):
        self._docs = docs

    def sort(self, key_or_list, direction=None):
        if isinstance(key_or_list, str):
            pairs = [(key_or_list, direction or 1)]
        else:
            pairs = list(key_or_list)
        docs = list(self._docs)
        for field, order in reversed(pairs):
            rev = int(order) < 0
            docs.sort(
                key=lambda d: (
                    _get_path(d, field)[1] is not None,
                    _get_path(d, field)[1] if _get_path(d, field)[1] is not None else "",
                ),
                reverse=rev,
            )
        return FakeCursor(docs)

    def skip(self, n: int):
        return FakeCursor(self._docs[int(n) :])

    def limit(self, n: int):
        return FakeCursor(self._docs[: int(n)])

    def __iter__(self):
        return iter(self._docs)


class _WriteResult:
    def __init__(self, *, inserted_id=None, modified_count=0, deleted_count=0, upserted_id=None):
        self.inserted_id = inserted_id
        self.modified_count = modified_count
        self.deleted_count = deleted_count
        self.upserted_id = upserted_id


class FakeCollection:
    def __init__(self, name: str):
        self.name = name
        self.docs: List[Dict[str, Any]] = []
        self.indexes: List[Dict[str, Any]] = [{"name": "_id_", "key": {"_id": 1}}]
        self.geonear_handler = None

    def create_index(self, keys, **kwargs):
        name = kwargs.get("name") or "_".join(f"{k}_{v}" for k, v in keys)
        entry = {"name": name, "key": dict(keys)}
        for opt in ("unique", "partialFilterExpression"):
            if opt in kwargs:
                entry[opt] = kwargs[opt]
        self.indexes.append(entry)
        return name

    def list_indexes(self):
        return list(self.indexes)

    def insert_one(self, doc: Dict[str, Any]):
        copy_doc = copy.deepcopy(doc)
        if "_id" not in copy_doc:
            copy_doc["_id"] = ObjectId()
        for existing in self.docs:
            if existing["_id"] == copy_doc["_id"]:
                raise DuplicateKeyError("duplicate _id")
        self.docs.append(copy_doc)
        return _WriteResult(inserted_id=copy_doc["_id"])

    def find(self, flt: Optional[Dict[str, Any]] = None, projection: Optional[Dict[str, Any]] = None):
        matched = [_apply_projection(d, projection) for d in self.docs if _matches(d, flt)]
        return FakeCursor(matched)

    def find_one(self, flt: Optional[Dict[str, Any]] = None, projection: Optional[Dict[str, Any]] = None, sort=None):
        cur = self.find(flt, projection)
        if sort:
            cur = cur.sort(sort)
        items = list(cur)
        return items[0] if items else None

    def count_documents(self, flt: Optional[Dict[str, Any]] = None) -> int:
        return sum(1 for d in self.docs if _matches(d, flt))

    def _apply_update(self, doc: Dict[str, Any], update: Dict[str, Any], is_insert: bool) -> None:
        if "$setOnInsert" in update and is_insert:
            for k, v in update["$setOnInsert"].items():
                _set_path(doc, k, copy.deepcopy(v))
        if "$set" in update:
            for k, v in update["$set"].items():
                _set_path(doc, k, copy.deepcopy(v))
        if "$unset" in update:
            for k in update["$unset"]:
                doc.pop(k, None)

    def update_one(self, flt: Dict[str, Any], update: Dict[str, Any], upsert: bool = False):
        for doc in self.docs:
            if _matches(doc, flt):
                self._apply_update(doc, update, is_insert=False)
                return _WriteResult(modified_count=1)
        if upsert:
            new_doc: Dict[str, Any] = {}
            if "_id" in flt and not isinstance(flt["_id"], dict):
                new_doc["_id"] = flt["_id"]
            if "_id" in new_doc and any(d.get("_id") == new_doc["_id"] for d in self.docs):
                raise DuplicateKeyError("duplicate _id on upsert")
            self._apply_update(new_doc, update, is_insert=True)
            if "_id" not in new_doc:
                new_doc["_id"] = ObjectId()
            self.docs.append(new_doc)
            return _WriteResult(upserted_id=new_doc["_id"])
        return _WriteResult()

    def find_one_and_update(
        self,
        flt: Dict[str, Any],
        update: Dict[str, Any],
        return_document=ReturnDocument.BEFORE,
        upsert: bool = False,
    ):
        for doc in self.docs:
            if _matches(doc, flt):
                before = copy.deepcopy(doc)
                self._apply_update(doc, update, is_insert=False)
                return copy.deepcopy(doc) if return_document == ReturnDocument.AFTER else before
        if upsert:
            res = self.update_one(flt, update, upsert=True)
            for doc in self.docs:
                if doc.get("_id") == res.upserted_id:
                    return copy.deepcopy(doc)
        return None

    def replace_one(self, flt: Dict[str, Any], replacement: Dict[str, Any], upsert: bool = False):
        for i, doc in enumerate(self.docs):
            if _matches(doc, flt):
                self.docs[i] = copy.deepcopy(replacement)
                return _WriteResult(modified_count=1)
        if upsert:
            self.docs.append(copy.deepcopy(replacement))
            return _WriteResult(upserted_id=replacement.get("_id"))
        return _WriteResult()

    def bulk_write(self, ops: List[Any], ordered: bool = False):
        for op in ops:
            if isinstance(op, ReplaceOne):
                self.replace_one(op._filter, op._doc, upsert=op._upsert)
        return _WriteResult(modified_count=len(ops))

    def delete_one(self, flt: Dict[str, Any]):
        for i, doc in enumerate(self.docs):
            if _matches(doc, flt):
                del self.docs[i]
                return _WriteResult(deleted_count=1)
        return _WriteResult(deleted_count=0)

    def delete_many(self, flt: Dict[str, Any]):
        kept = [d for d in self.docs if not _matches(d, flt)]
        deleted = len(self.docs) - len(kept)
        self.docs = kept
        return _WriteResult(deleted_count=deleted)

    def aggregate(self, pipeline: List[Dict[str, Any]]):
        if pipeline and "$geoNear" in pipeline[0]:
            if self.geonear_handler is not None:
                return self.geonear_handler(self, pipeline)
            raise NotImplementedError("No $geoNear in FakeCollection by default")
        return []


class FakeDB:
    def __init__(self, *, support_with_options: bool = True):
        self._cols: Dict[str, FakeCollection] = {}
        self._support_with_options = support_with_options
        self.last_read_preference = None

    def __getitem__(self, name: str) -> FakeCollection:
        if name not in self._cols:
            self._cols[name] = FakeCollection(name)
        return self._cols[name]

    def list_collection_names(self) -> List[str]:
        return list(self._cols.keys())

    def with_options(self, read_preference=None):
        if not self._support_with_options:
            raise RuntimeError("with_options unsupported")
        self.last_read_preference = read_preference
        return self


@pytest.fixture
def fake_db():
    db = FakeDB()
    # Pre-create core collections so list_collection_names reflects them when needed
    for name in (
        "PartRequests",
        "Offers",
        "OffersArchive",
        "Orders",
        "RequestStatusByGroup",
        "MostradorFolios",
        "PartRequestInvites",
        "notifications",
        "groups",
        "Users",
        "AdminAuditLog",
    ):
        _ = db[name]
    repo._indexes_ready = False
    repo._indexes_db_id = None
    with patch("app.config.database.db", db):
        yield db


# ---------------------------------------------------------------------------
# 1. Lease & Secondary Read Preference
# ---------------------------------------------------------------------------


def test_lease_claim_contention_stale_expiry_and_release(fake_db):
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    assert repo.claim_lease("worker-a", "incremental", ttl_seconds=1200, now=t0) is True
    # Contention: second worker is blocked before expiry
    assert repo.claim_lease("worker-b", "full", ttl_seconds=1200, now=t0 + timedelta(minutes=5)) is False
    # Wrong holder cannot release
    assert repo.release_lease("worker-b") is False
    assert repo.get_lease()["holder"] == "worker-a"

    # Incremental projector skips cleanly when lease is held
    skipped = projector.run_incremental(now=t0 + timedelta(minutes=5), holder="worker-c")
    assert skipped["status"] == "skipped"
    assert skipped["reason"] == "lease_held"

    # Stale takeover after ttl_seconds (20 min)
    assert repo.claim_lease("worker-b", "full", ttl_seconds=1200, now=t0 + timedelta(minutes=21)) is True
    assert repo.get_lease()["holder"] == "worker-b"

    # Holder releases cleanly
    assert repo.release_lease("worker-b") is True
    assert repo.get_lease() is None


def test_get_read_db_prefers_secondary_and_falls_back():
    db_ok = FakeDB(support_with_options=True)
    with patch("app.config.database.db", db_ok):
        read_db = repo.get_read_db()
        assert read_db is db_ok
        assert db_ok.last_read_preference == ReadPreference.SECONDARY_PREFERRED

    db_no_opts = FakeDB(support_with_options=False)
    with patch("app.config.database.db", db_no_opts):
        read_db = repo.get_read_db()
        assert read_db is db_no_opts


# ---------------------------------------------------------------------------
# 2. Mixed-Date Incremental Discovery, OffersArchive.discard.at & Time Crossings
# ---------------------------------------------------------------------------


def _oid_at(dt: datetime, seq: int = 1) -> ObjectId:
    base_hex = str(ObjectId.from_datetime(dt))[:8]
    return ObjectId(f"{base_hex}{seq:016x}")


def test_incremental_mixed_dates_discard_and_time_crossings(fake_db):
    t_base = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    fake_db["groups"].insert_one({"_id": ObjectId("650000000000000000000001"), "name": "Taller Uno"})
    fake_db["groups"].insert_one({"_id": ObjectId("650000000000000000000002"), "name": "Refa Dos"})
    fake_db["groups"].insert_one({"_id": ObjectId("650000000000000000000003"), "name": "Refa Tres"})
    fake_db["Users"].insert_one({"uid": "u_buy", "name": "Carlos"})
    fake_db["Users"].insert_one({"uid": "u_sell", "name": "Ana"})

    # Previous successful run at t_base + 1h -> watermark = t_base + 58m
    prev_run_start = t_base + timedelta(hours=1)
    fake_db[repo.JOB_RUNS].insert_one(
        {
            "_id": "prev-run",
            "kind": "incremental",
            "started_at": prev_run_start,
            "finished_at": prev_run_start + timedelta(seconds=5),
            "status": "ok",
        }
    )

    wm_after = prev_run_start + timedelta(minutes=1)
    old_dt = t_base - timedelta(hours=5)

    # Untouched old PartRequest (before watermark) -> must NOT be projected by incremental
    req_untouched_oid = _oid_at(old_dt, 99)
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_untouched_oid,
            "creatorGroup": "650000000000000000000001",
            "subscribedSellers": ["650000000000000000000002"],
            "createdAt": old_dt,
            "updatedAt": old_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Vieja", "categoriaId": 4, "amount": 1},
            "vehicleInformation": {"maker": "VW", "model": "Vocho", "year": "1998"},
        }
    )

    # A) PartRequest updated via BSON datetime after watermark
    req_bson_oid = _oid_at(old_dt, 1)
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_bson_oid,
            "creatorGroup": "650000000000000000000001",
            "creatorUser": "u_buy",
            "subscribedSellers": ["650000000000000000000002"],
            "createdAt": old_dt,
            "updatedAt": wm_after,  # BSON datetime
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Bujía", "categoriaId": 4, "categoriaDescripcion": "Motor", "amount": 1},
            "vehicleInformation": {"maker": "Nissan", "model": "Tsuru", "year": "2015"},
        }
    )

    # B) PartRequest with old updatedAt, discovered via Offers ISO "T...Z"
    req_iso_oid = _oid_at(old_dt, 2)
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_iso_oid,
            "creatorGroup": "650000000000000000000001",
            "creatorUser": "u_buy",
            "subscribedSellers": ["650000000000000000000002"],
            "createdAt": old_dt,
            "updatedAt": old_dt,
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Amortiguador", "categoriaId": 5, "categoriaDescripcion": "Suspensión", "amount": 2},
            "vehicleInformation": {"maker": "VW", "model": "Jetta", "year": "2018"},
        }
    )
    fake_db["Offers"].insert_one(
        {
            "_id": _oid_at(old_dt, 3),
            "request_id": str(req_iso_oid),
            "group_id": "650000000000000000000002",
            "user_uid": "u_sell",
            "price": 750.0,
            "status": "Created",
            "createdAt": old_dt,
            "updatedAt": wm_after.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }
    )

    # C) Order updated via space-separated UTC string ("YYYY-MM-DD HH:MM:SS")
    req_space_oid = _oid_at(old_dt, 4)
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_space_oid,
            "creatorGroup": "650000000000000000000001",
            "creatorUser": "u_buy",
            "subscribedSellers": ["650000000000000000000002", "650000000000000000000003"],
            "createdAt": old_dt,
            "updatedAt": old_dt,
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Filtro aceite", "categoriaId": 4, "categoriaDescripcion": "Motor", "amount": 1},
            "vehicleInformation": {"maker": "Ford", "model": "Fiesta", "year": "2017"},
        }
    )
    off_win_oid = _oid_at(old_dt, 5)
    fake_db["Offers"].insert_one(
        {
            "_id": off_win_oid,
            "request_id": str(req_space_oid),
            "group_id": "650000000000000000000002",
            "user_uid": "u_sell",
            "price": 120.0,
            "status": "Selected",
            "createdAt": old_dt,
            "updatedAt": old_dt,
        }
    )
    fake_db["Offers"].insert_one(
        {
            "_id": _oid_at(old_dt, 6),
            "request_id": str(req_space_oid),
            "group_id": "650000000000000000000003",
            "user_uid": "u_sell",
            "price": 150.0,
            "status": "Created",
            "createdAt": old_dt,
            "updatedAt": old_dt,
        }
    )
    fake_db["Orders"].insert_one(
        {
            "_id": _oid_at(old_dt, 7),
            "status": "CONFIRMED",
            "created_at": wm_after.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": wm_after.strftime("%Y-%m-%d %H:%M:%S"),
            "part_request": {"_id": str(req_space_oid), "creatorGroup": "650000000000000000000001"},
            "offer": {"_id": str(off_win_oid), "request_id": str(req_space_oid), "group_id": "650000000000000000000002", "price": 120.0},
        }
    )

    # D) Newly inserted PartRequest WITHOUT updatedAt -> discovered via _id >= ObjectId.from_datetime(wm)
    req_new_id = _oid_at(wm_after, 8)
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_new_id,
            "creatorGroup": "650000000000000000000001",
            "subscribedSellers": ["650000000000000000000002"],
            "createdAt": wm_after,
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Banda", "categoriaId": 4, "amount": 1},
            "vehicleInformation": {"maker": "GM", "model": "Spark", "year": "2020"},
        }
    )

    # E) Buyer-removed part -> OffersArchive.discard.at discovery (must NOT classify as withdrawn!)
    req_discard_oid = _oid_at(old_dt, 9)
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_discard_oid,
            "creatorGroup": "650000000000000000000001",
            "subscribedSellers": ["650000000000000000000002"],
            "createdAt": old_dt,
            "updatedAt": old_dt,
            "isActive": False,
            "removed": {"by": "u_buy", "at": old_dt},
            "status": "Created",
            "part": {"tipoParteDescripcion": "Radiador", "categoriaId": 6, "amount": 1},
            "vehicleInformation": {"maker": "Honda", "model": "Civic", "year": "2016"},
        }
    )
    fake_db["OffersArchive"].insert_one(
        {
            "_id": _oid_at(old_dt, 10),
            "request_id": str(req_discard_oid),
            "group_id": "650000000000000000000002",
            "price": 1800.0,
            "createdAt": old_dt,
            "updatedAt": old_dt,
            "discard": {"by": "u_buy", "at": wm_after, "reason": "part_removed", "previous_status": "Created"},
        }
    )

    # F) Time-crossing open buying record (> 48h old with no offers -> transitions to no_offers)
    req_48h_oid = _oid_at(t_base - timedelta(days=3), 11)
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_48h_oid,
            "creatorGroup": "650000000000000000000001",
            "subscribedSellers": ["650000000000000000000002"],
            "createdAt": t_base - timedelta(days=3),
            "updatedAt": old_dt,  # old updatedAt, before watermark
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Alternador", "categoriaId": 7, "amount": 1},
            "vehicleInformation": {"maker": "Toyota", "model": "Corolla", "year": "2019"},
        }
    )
    fake_db[repo.RECORDS].insert_one(
        {
            "_id": f"buy:{req_48h_oid}",
            "side": "buy",
            "group_id": "650000000000000000000001",
            "request_id": str(req_48h_oid),
            "outcome": "open",
            "created_at": t_base - timedelta(days=3),
            "updated_at": old_dt,
            "run_id": "old-run",
        }
    )

    res = projector.run_incremental(now=t_base + timedelta(hours=2), pause_ms=0)
    assert res["status"] == "ok"

    # Untouched old request was NOT scanned/projected
    assert fake_db[repo.RECORDS].find_one({"_id": f"buy:{req_untouched_oid}"}) is None
    # Verify all 6 changed/crossing requests were projected cleanly
    assert fake_db[repo.RECORDS].find_one({"_id": f"buy:{req_bson_oid}"})["outcome"] == "open"
    assert fake_db[repo.RECORDS].find_one({"_id": f"sell:{req_iso_oid}:650000000000000000000002"})["outcome"] == "open"
    # Order updated via space string updated both winning and losing sellers consistently
    assert fake_db[repo.RECORDS].find_one({"_id": f"sell:{req_space_oid}:650000000000000000000002"})["outcome"] == "won"
    assert fake_db[repo.RECORDS].find_one({"_id": f"sell:{req_space_oid}:650000000000000000000003"})["outcome"] == "lost_price"
    assert fake_db[repo.RECORDS].find_one({"_id": f"buy:{req_space_oid}"})["outcome"] == "bought"
    # New insert without updatedAt
    assert fake_db[repo.RECORDS].find_one({"_id": f"buy:{req_new_id}"}) is not None
    # Discard archive: seller gets buyer_no_order (NOT withdrawn), buyer gets removed=True
    assert fake_db[repo.RECORDS].find_one({"_id": f"sell:{req_discard_oid}:650000000000000000000002"})["outcome"] == "buyer_no_order"
    buy_removed = fake_db[repo.RECORDS].find_one({"_id": f"buy:{req_discard_oid}"})
    assert buy_removed["outcome"] == "removed"
    assert buy_removed["removed"] is True
    # 48h time-crossing open -> no_offers
    assert fake_db[repo.RECORDS].find_one({"_id": f"buy:{req_48h_oid}"})["outcome"] == "no_offers"


def test_incremental_discovers_notification_and_mostrador_folio_and_7d_crossing(fake_db):
    t_base = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    fake_db[repo.JOB_RUNS].insert_one(
        {
            "_id": "prev",
            "kind": "full",
            "started_at": t_base - timedelta(minutes=10),
            "finished_at": t_base - timedelta(minutes=9),
            "status": "ok",
        }
    )

    # 1. Offer notification arrived after watermark updates sent_at -> sent_at_estimated becomes False
    req_id = ObjectId.from_datetime(t_base - timedelta(hours=2))
    off_id = ObjectId.from_datetime(t_base - timedelta(hours=2))
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_id,
            "creatorGroup": "g_buy",
            "subscribedSellers": ["g_sell"],
            "createdAt": t_base - timedelta(hours=2),
            "updatedAt": t_base - timedelta(hours=2),
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Espejo", "categoriaId": 8, "amount": 1},
            "vehicleInformation": {"maker": "Kia", "model": "Rio", "year": "2021"},
        }
    )
    fake_db["Offers"].insert_one(
        {
            "_id": off_id,
            "request_id": str(req_id),
            "group_id": "g_sell",
            "price": 900.0,
            "status": "Created",
            "createdAt": t_base - timedelta(hours=2),
            "updatedAt": t_base - timedelta(hours=2),
        }
    )
    notif_ts = t_base - timedelta(minutes=5)
    fake_db["notifications"].insert_one(
        {
            "_id": ObjectId.from_datetime(t_base - timedelta(minutes=5)),
            "type": "OFFER_CREATED",
            "metaData": {"offerId": str(off_id)},
            "createdAt": notif_ts,
        }
    )

    # 2. MostradorFolio updated after watermark
    folio_id = ObjectId.from_datetime(t_base - timedelta(days=1))
    fake_db["MostradorFolios"].insert_one(
        {
            "_id": folio_id,
            "origin_group_id": "g_pos",
            "folio_code": "M-101",
            "status": "shared",
            "created_at": t_base - timedelta(days=1),
            "updated_at": t_base - timedelta(minutes=3),
            "pieces": [
                {
                    "piece_id": "p1",
                    "tipoParteDescripcion": "Faro",
                    "categoriaId": 9,
                    "qty": 1,
                    "options": [{"price": 500.0, "ready": True}],
                }
            ],
        }
    )

    # 3. 7-day open selling record crosses not_ordered_days -> no_quote
    old_req_id = ObjectId.from_datetime(t_base - timedelta(days=8))
    fake_db["PartRequests"].insert_one(
        {
            "_id": old_req_id,
            "creatorGroup": "g_buy",
            "subscribedSellers": ["g_sell2"],
            "createdAt": t_base - timedelta(days=8),
            "updatedAt": t_base - timedelta(days=8),
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Cofre", "categoriaId": 10, "amount": 1},
            "vehicleInformation": {"maker": "Mazda", "model": "3", "year": "2020"},
        }
    )
    fake_db[repo.RECORDS].insert_one(
        {
            "_id": f"sell:{old_req_id}:g_sell2",
            "side": "sell",
            "group_id": "g_sell2",
            "request_id": str(old_req_id),
            "outcome": "open",
            "created_at": t_base - timedelta(days=8),
            "updated_at": t_base - timedelta(days=8),
            "run_id": "old",
        }
    )

    res = projector.run_incremental(now=t_base, pause_ms=0)
    assert res["status"] == "ok"

    sell_rec = fake_db[repo.RECORDS].find_one({"_id": f"sell:{req_id}:g_sell"})
    assert sell_rec["sent_at_estimated"] is False
    assert fake_db[repo.RECORDS].find_one({"_id": f"pos:{folio_id}:p1"})["outcome"] == "open"
    assert fake_db[repo.RECORDS].find_one({"_id": f"sell:{old_req_id}:g_sell2"})["outcome"] == "no_quote"


# ---------------------------------------------------------------------------
# 3. Full Rebuild, Orphan Cleanup & Single-Group Recalculate
# ---------------------------------------------------------------------------


def test_full_rebuild_deletes_orphans_and_single_group_isolates(fake_db):
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    fake_db[repo.RECORDS].insert_one(
        {
            "_id": "sell:orphan:g1",
            "side": "sell",
            "group_id": "g1",
            "outcome": "open",
            "created_at": now - timedelta(days=1),
            "run_id": "stale-run",
        }
    )
    fake_db[repo.DAILY].insert_one({"_id": "g1:sell:2026-12-09", "group_id": "g1", "side": "sell", "day": "2026-12-09"})

    req_id = ObjectId.from_datetime(now)
    fake_db["PartRequests"].insert_one(
        {
            "_id": req_id,
            "creatorGroup": "g_buy",
            "subscribedSellers": ["g1"],
            "createdAt": now,
            "updatedAt": now,
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Clutch", "categoriaId": 4, "amount": 1},
            "vehicleInformation": {"maker": "VW", "model": "Gol", "year": "2019"},
        }
    )

    res = projector.run_full(now=now, pause_ms=0, include_market=False)
    assert res["status"] == "ok"
    assert res["records_deleted"] == 1
    assert fake_db[repo.RECORDS].find_one({"_id": "sell:orphan:g1"}) is None
    assert fake_db[repo.DAILY].find_one({"_id": "g1:sell:2026-12-09"}) is None
    assert fake_db[repo.RECORDS].find_one({"_id": f"sell:{req_id}:g1"}) is not None

    # Inject an orphan on g1 only and verify recalculate_group("g1") cleans g1 without touching g_buy
    fake_db[repo.RECORDS].insert_one(
        {
            "_id": "sell:stale_g1:g1",
            "side": "sell",
            "group_id": "g1",
            "outcome": "open",
            "created_at": now,
            "run_id": "old",
        }
    )
    g_res = projector.recalculate_group("g1", now=now + timedelta(minutes=1), pause_ms=0)
    assert g_res["status"] == "ok"
    assert fake_db[repo.RECORDS].find_one({"_id": "sell:stale_g1:g1"}) is None
    assert fake_db[repo.RECORDS].find_one({"_id": f"buy:{req_id}"})["run_id"] == res["run_id"]


# ---------------------------------------------------------------------------
# 4. ActivityDaily Bounded Digest Downsampling & `removed` Exclusion
# ---------------------------------------------------------------------------


def test_daily_bounded_digest_downsampling_and_removed_exclusion():
    now = datetime(2026, 12, 10, 18, 0, 0, tzinfo=timezone.utc)
    records = []
    # 700 valid records with response_minutes 1..700
    for i in range(1, 701):
        records.append(
            {
                "_id": f"sell:r{i}:g1",
                "side": "sell",
                "group_id": "g1",
                "source": "marketplace",
                "outcome": "won" if i % 2 == 0 else "lost_price",
                "part": {"categoria_id": 3, "categoria_name": "Frenos", "quantity": 1},
                "your_unit_price": 120.0 if i % 2 == 1 else 100.0,
                "winning_unit_price": 95.0 if i % 2 == 1 else None,
                "amount": 100.0 if i % 2 == 0 else None,
                "price_index": 0.9 + (i / 1000.0),
                "response_minutes": float(i),
                "removed": False,
                "created_at": now,
            }
        )
    # 5 removed records that MUST be completely ignored in counts, amounts, and samples
    for j in range(5):
        records.append(
            {
                "_id": f"sell:rem{j}:g1",
                "side": "sell",
                "group_id": "g1",
                "source": "marketplace",
                "outcome": "won",
                "part": {"categoria_id": 3, "categoria_name": "Frenos", "quantity": 1},
                "amount": 99999.0,
                "response_minutes": 9999.0,
                "price_index": 99.0,
                "removed": True,
                "created_at": now,
            }
        )

    daily_docs = projector.build_daily_docs(records, now)
    assert len(daily_docs) == 1
    d = daily_docs[0]
    assert d["total_count"] == 700
    assert d["outcomes"]["won"] == 350
    assert d["outcomes"]["lost_price"] == 350
    assert d["amounts"]["sold"] == pytest.approx(350 * 100.0)
    assert d["lost_price_count"] == 350
    assert d["lost_price_gap_sum"] == pytest.approx(350 * 25.0)
    samples = d["response_minutes_samples"]
    assert len(samples) == 512
    assert samples == sorted(samples)
    assert samples[0] == 1.0
    assert samples[-1] == 700.0
    # Deterministic on repeated calls
    assert samples == projector.build_daily_docs(records, now)[0]["response_minutes_samples"]
    cat_samples = d["by_categoria"]["3"]["price_index_samples"]
    assert len(cat_samples) == 512
    assert max(cat_samples) < 5.0  # removed 99.0 excluded


# ---------------------------------------------------------------------------
# 5. ActivityMarket 5-Store Minimum, Self-Exclusion, "Otras" Exclusion, No-Location & Geo
# ---------------------------------------------------------------------------


def _seed_market_store(
    fake_db,
    gid_hex: str,
    lon: float,
    lat: float,
    *,
    now: datetime,
    price_index: float,
    resp_min: float,
    won: bool,
    cat_id: int = 3,
    cat_name: str = "Frenos",
):
    fake_db["groups"].insert_one(
        {
            "_id": ObjectId(gid_hex),
            "name": f"Store {gid_hex[-2:]}",
            "location": {"type": "Point", "coordinates": [lon, lat]},
        }
    )
    fake_db[repo.RECORDS].insert_one(
        {
            "_id": f"sell:m_{gid_hex}_{cat_id}:{gid_hex}",
            "side": "sell",
            "group_id": gid_hex,
            "outcome": "won" if won else "lost_price",
            "part": {"categoria_id": cat_id, "categoria_name": cat_name, "quantity": 1},
            "has_price": True,
            "price_index": price_index,
            "response_minutes": resp_min,
            "removed": False,
            "created_at": now - timedelta(days=2),
        }
    )


def test_market_min_stores_self_exclusion_otras_and_no_location(fake_db):
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    # Target store in CDMX with extreme outlier values (price_index=9.99, resp=999.0)
    target_gid = "650000000000000000000010"
    _seed_market_store(
        fake_db, target_gid, -99.1332, 19.4326, now=now, price_index=9.99, resp_min=999.0, won=False, cat_id=3
    )
    # Also give target a category 0 ("Otras") record -> MUST be excluded from by_categoria
    fake_db[repo.RECORDS].insert_one(
        {
            "_id": f"sell:otras:{target_gid}",
            "side": "sell",
            "group_id": target_gid,
            "outcome": "won",
            "part": {"categoria_id": 0, "categoria_name": "Otras", "quantity": 1},
            "has_price": True,
            "price_index": 1.0,
            "response_minutes": 10.0,
            "removed": False,
            "created_at": now - timedelta(days=1),
        }
    )

    # Store without location
    no_loc_gid = "650000000000000000000099"
    fake_db["groups"].insert_one({"_id": ObjectId(no_loc_gid), "name": "Sin Ubicación"})

    # Add 4 nearby peers (within ~2 km) -> still < 5 min_stores!
    for idx, (pi, rm, w) in enumerate([(0.9, 10.0, True), (1.0, 20.0, False), (1.1, 30.0, True), (1.2, 40.0, False)], start=1):
        _seed_market_store(
            fake_db,
            f"65000000000000000000000{idx}",
            -99.1332 + idx * 0.005,
            19.4326,
            now=now,
            price_index=pi,
            resp_min=rm,
            won=w,
            cat_id=3,
        )

    # Add 1 far peer (> 50 km away) -> must NOT count within 15 km radius
    _seed_market_store(
        fake_db, "650000000000000000000008", -98.5, 19.4326, now=now, price_index=0.5, resp_min=1.0, won=True, cat_id=3
    )

    projector.compute_market_stats(now=now)
    doc_4 = repo.get_market_doc(target_gid, "sell", 30)
    assert doc_4["status"] == "insufficient"
    assert doc_4["zone_stores_count"] == 4
    assert doc_4["speed"]["status"] == "insufficient"
    assert doc_4["speed"]["zone_median_min"] is None
    assert doc_4["win_rate"]["status"] == "insufficient"
    assert len(doc_4["by_categoria"]) == 1
    assert doc_4["by_categoria"][0]["categoria_id"] == 3
    assert doc_4["by_categoria"][0]["status"] == "insufficient"
    assert doc_4["by_categoria"][0]["zone_median"] is None
    assert doc_4["by_categoria"][0]["delta_pct"] is None

    no_loc_doc = repo.get_market_doc(no_loc_gid, "sell", 30)
    assert no_loc_doc["status"] == "no_location"

    # Add 5th nearby peer -> crosses min_stores == 5!
    _seed_market_store(
        fake_db, "650000000000000000000005", -99.1332, 19.4326 + 0.01, now=now, price_index=1.3, resp_min=50.0, won=True, cat_id=3
    )
    projector.compute_market_stats(now=now)
    doc_5 = repo.get_market_doc(target_gid, "sell", 30)
    assert doc_5["status"] == "ok"
    assert doc_5["zone_stores_count"] == 5
    cat_row = doc_5["by_categoria"][0]
    assert cat_row["status"] == "ok"
    assert cat_row["peer_stores_count"] == 5
    # Peer price_index values are [0.9, 1.0, 1.1, 1.2, 1.3] -> self (9.99) excluded!
    assert cat_row["zone_median"] == pytest.approx(1.1)
    assert cat_row["zone_p25"] == pytest.approx(1.0)
    assert cat_row["zone_p75"] == pytest.approx(1.2)
    assert doc_5["speed"]["status"] == "ok"
    # Peer speeds are [10, 20, 30, 40, 50] -> self (999) excluded!
    assert doc_5["speed"]["zone_median_min"] == pytest.approx(30.0)
    assert doc_5["win_rate"]["status"] == "ok"
    # Verify no competitor IDs or names leaked anywhere in serialized doc
    serialized = str(doc_5)
    for peer_idx in range(1, 6):
        assert f"65000000000000000000000{peer_idx}" not in serialized
        assert f"Store 0{peer_idx}" not in serialized


def test_market_uses_geonear_when_supported(fake_db):
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    geonear_calls = []

    def _fake_geonear(col, pipeline):
        geonear_calls.append(pipeline[0]["$geoNear"])
        exclude_id = pipeline[0]["$geoNear"]["query"]["_id"]["$ne"]
        return [
            {"_id": d["_id"]}
            for d in col.docs
            if d.get("location") and d["_id"] != exclude_id
        ]

    fake_db["groups"].geonear_handler = _fake_geonear
    target = "650000000000000000000020"
    _seed_market_store(fake_db, target, -99.13, 19.43, now=now, price_index=1.0, resp_min=15.0, won=True)
    for i in range(1, 6):
        _seed_market_store(fake_db, f"65000000000000000000002{i}", -99.13, 19.43, now=now, price_index=1.0, resp_min=20.0, won=True)

    projector.compute_market_stats(now=now, target_group_id=target)
    assert len(geonear_calls) == 1
    assert repo.get_market_doc(target, "sell", 30)["status"] == "ok"


# ---------------------------------------------------------------------------
# 6. Settings, Overrides & AdminAuditLog
# ---------------------------------------------------------------------------


def test_settings_overrides_and_audit_log(fake_db):
    defaults = repo.get_settings()
    assert defaults.enabled is False
    assert defaults.min_stores == 5

    updated = repo.update_settings({"enabled": True, "radius_km": 20}, "admin-1")
    assert updated.enabled is True
    assert updated.radius_km == 20

    gid = "6500000000000000000000aa"
    ov = repo.set_store_override(gid, {"enabled": False, "market_enabled": True}, "admin-1")
    assert ov.enabled is False
    assert ov.market_enabled is True

    eff = repo.resolve_effective_settings(gid)
    assert eff.enabled is False
    assert eff.market_enabled is True
    assert eff.radius_km == 20

    assert repo.clear_store_override(gid, "admin-1") is True
    assert repo.resolve_effective_settings(gid).enabled is True

    logs = list(fake_db["AdminAuditLog"].find({}))
    assert [l["action"] for l in logs] == [
        "update_activity_settings",
        "set_activity_store_override",
        "clear_activity_store_override",
    ]


# ---------------------------------------------------------------------------
# 7. create_activity_indexes.py Dry Run & Apply
# ---------------------------------------------------------------------------


def test_create_activity_indexes_dry_run_and_apply(fake_db):
    # Clean group + malformed group
    fake_db["groups"].insert_one({"_id": ObjectId(), "name": "Good", "location": {"type": "Point", "coordinates": [-99.1, 19.4]}})
    bad_id = ObjectId()
    fake_db["groups"].insert_one({"_id": bad_id, "name": "Broken", "location": {"type": "Point", "coordinates": [999, 19.4]}})

    # Dry run creates zero indexes
    assert idx_script.main([]) == 0
    for col_name in fake_db.list_collection_names():
        assert len(fake_db[col_name].list_indexes()) == 1  # only _id_

    # Apply with malformed location creates all other indexes but skips location_2dsphere
    assert idx_script.main(["--apply"]) == 0
    assert len(fake_db["groups"].list_indexes()) == 1
    assert any(i["name"] == "discard_at" for i in fake_db["OffersArchive"].list_indexes())
    assert any(i["name"] == "group_side_createdAt" for i in fake_db["ActivityRecords"].list_indexes())

    # Remove malformed doc and re-run --apply -> creates location_2dsphere
    fake_db["groups"].delete_one({"_id": bad_id})
    assert idx_script.main(["--apply"]) == 0
    assert any(i["name"] == "location_2dsphere" for i in fake_db["groups"].list_indexes())


def test_runner_cli_one_shot(fake_db):
    assert runner_script.main(["--mode", "incremental"]) == 0
    runs = repo.list_job_runs(limit=5)
    assert len(runs) == 1
    assert runs[0]["kind"] == "incremental"
    assert runs[0]["status"] == "ok"


def test_primary_used_for_post_write_activity_records_while_sources_use_read_db():
    """Simulate replica-set lag: secondary has source collections + stale ActivityRecords,
    while primary receives ActivityRecords writes. Daily/group/market rebuilds must read
    ActivityRecords from primary (get_db) and sources from secondary (get_read_db)."""
    now = datetime(2026, 12, 10, 18, 0, 0, tzinfo=timezone.utc)
    primary_db = FakeDB()
    secondary_db = FakeDB()

    # Seed groups & source collections ONLY on secondary_db (proving source scans use get_read_db)
    target_gid = "650000000000000000000030"
    secondary_db["groups"].insert_one(
        {
            "_id": ObjectId(target_gid),
            "name": "Taller Primary",
            "location": {"type": "Point", "coordinates": [-99.1332, 19.4326]},
        }
    )
    for i in range(1, 6):
        pgid = f"65000000000000000000003{i}"
        secondary_db["groups"].insert_one(
            {
                "_id": ObjectId(pgid),
                "name": f"Peer {i}",
                "location": {"type": "Point", "coordinates": [-99.1332 + i * 0.002, 19.4326]},
            }
        )
        # Seed source PartRequests/Offers on secondary_db (only discovered on full rebuild or after watermark)
        p_req_id = _oid_at(now - timedelta(days=2), 100 + i)
        secondary_db["PartRequests"].insert_one(
            {
                "_id": p_req_id,
                "creatorGroup": "650000000000000000000099",
                "subscribedSellers": [pgid],
                "createdAt": now - timedelta(days=2),
                "updatedAt": now - timedelta(days=2),
                "isActive": True,
                "status": "Created",
                "part": {"tipoParteDescripcion": "Balatas", "categoriaId": 3, "categoriaDescripcion": "Frenos", "amount": 1},
                "vehicleInformation": {"maker": "Nissan", "model": "Versa", "year": "2020"},
            }
        )
        secondary_db["Offers"].insert_one(
            {
                "_id": _oid_at(now - timedelta(days=2), 200 + i),
                "request_id": str(p_req_id),
                "group_id": pgid,
                "price": 400.0 + i * 10.0,
                "status": "Created",
                "createdAt": now - timedelta(days=2, hours=-1),
                "updatedAt": now - timedelta(days=2),
            }
        )
        # Seed peer ActivityRecords on primary_db only (lagged secondary has none) for incremental/group test
        primary_db[repo.RECORDS].insert_one(
            {
                "_id": f"sell:peer_{i}:{pgid}",
                "side": "sell",
                "group_id": pgid,
                "outcome": "won",
                "part": {"categoria_id": 3, "categoria_name": "Frenos", "quantity": 1},
                "has_price": True,
                "price_index": 1.0 + i * 0.05,
                "response_minutes": 10.0 * i,
                "removed": False,
                "created_at": now - timedelta(days=1),
                "run_id": "seed",
            }
        )

    # Set a recent watermark so run_incremental only processes the new request (not the 2-day-old peer sources)
    primary_db[repo.JOB_RUNS].insert_one(
        {
            "_id": "prev-lag-test",
            "kind": "incremental",
            "started_at": now - timedelta(minutes=20),
            "finished_at": now - timedelta(minutes=19),
            "status": "ok",
        }
    )

    req_id = _oid_at(now - timedelta(hours=1), 77)
    off_id = _oid_at(now - timedelta(minutes=30), 78)
    secondary_db["PartRequests"].insert_one(
        {
            "_id": req_id,
            "creatorGroup": "650000000000000000000099",
            "subscribedSellers": [target_gid],
            "createdAt": now - timedelta(hours=1),
            "updatedAt": now - timedelta(minutes=10),
            "isActive": True,
            "status": "Created",
            "part": {"tipoParteDescripcion": "Balatas", "categoriaId": 3, "categoriaDescripcion": "Frenos", "amount": 1},
            "vehicleInformation": {"maker": "Nissan", "model": "Versa", "year": "2020"},
        }
    )
    secondary_db["Offers"].insert_one(
        {
            "_id": off_id,
            "request_id": str(req_id),
            "group_id": target_gid,
            "price": 500.0,
            "status": "Selected",
            "createdAt": now - timedelta(minutes=40),
            "updatedAt": now - timedelta(minutes=10),
        }
    )
    secondary_db["Orders"].insert_one(
        {
            "_id": _oid_at(now - timedelta(minutes=10), 79),
            "status": "CONFIRMED",
            "created_at": now - timedelta(minutes=10),
            "updated_at": now - timedelta(minutes=10),
            "part_request": {"_id": str(req_id), "creatorGroup": "650000000000000000000099"},
            "offer": {"_id": str(off_id), "request_id": str(req_id), "group_id": target_gid, "price": 500.0},
        }
    )
    # Give target store a second competing quote so price_index is computed in market
    secondary_db["Offers"].insert_one(
        {
            "_id": _oid_at(now - timedelta(minutes=35), 80),
            "request_id": str(req_id),
            "group_id": "650000000000000000000031",
            "price": 600.0,
            "status": "Created",
            "createdAt": now - timedelta(minutes=35),
            "updatedAt": now - timedelta(minutes=35),
        }
    )

    repo._indexes_ready = False
    repo._indexes_db_id = None
    with patch("app.config.database.db", primary_db), patch.object(repo, "get_read_db", return_value=secondary_db):
        # 1. Incremental: reads sources from secondary_db, rebuilds ActivityDaily from primary_db
        inc_res = projector.run_incremental(now=now, pause_ms=0)
        assert inc_res["status"] == "ok"
        assert secondary_db[repo.RECORDS].count_documents({}) == 0
        assert primary_db[repo.RECORDS].find_one({"_id": f"sell:{req_id}:{target_gid}"})["outcome"] == "won"
        daily_day = (now - timedelta(hours=1)).astimezone(projector.MEXICO_TZ).strftime("%Y-%m-%d")
        daily_doc = primary_db[repo.DAILY].find_one({"_id": f"{target_gid}:sell:{daily_day}"})
        assert daily_doc is not None
        assert daily_doc["outcomes"]["won"] == 1
        assert daily_doc["amounts"]["sold"] == pytest.approx(500.0)

        # 2. Single-group recalculate: reads ActivityRecords from primary_db for daily & market
        grp_res = projector.recalculate_group(target_gid, now=now + timedelta(minutes=1), pause_ms=0)
        assert grp_res["status"] == "ok"
        assert primary_db[repo.DAILY].find_one({"_id": f"{target_gid}:sell:{daily_day}"})["outcomes"]["won"] == 1
        mkt_grp = primary_db[repo.MARKET].find_one({"_id": f"{target_gid}:sell:30"})
        assert mkt_grp is not None
        assert mkt_grp["status"] == "ok"
        assert mkt_grp["zone_stores_count"] == 5

        # 3. Full rebuild: clears ActivityMarket/Daily first, reads sources from secondary_db,
        #    rebuilds ActivityDaily + ActivityMarket from primary_db["ActivityRecords"]
        primary_db[repo.DAILY].delete_many({})
        primary_db[repo.MARKET].delete_many({})
        full_res = projector.run_full(now=now + timedelta(minutes=2), pause_ms=0, include_market=True)
        assert full_res["status"] == "ok"
        assert primary_db[repo.DAILY].find_one({"_id": f"{target_gid}:sell:{daily_day}"})["outcomes"]["won"] == 1
        mkt_full = primary_db[repo.MARKET].find_one({"_id": f"{target_gid}:sell:30"})
        assert mkt_full is not None
        assert mkt_full["status"] == "ok"
        assert mkt_full["zone_stores_count"] == 5
