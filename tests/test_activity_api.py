"""ASGI authz, privacy, read-service, and super-admin API tests for Actividad."""

from __future__ import annotations

import copy
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

sys.modules.setdefault("app.config.database", MagicMock())

import pytest
from bson import ObjectId
from fastapi import FastAPI, Request
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.authz import grant_keys as g
from app.dependencies import activity_scope as scope_mod
from app.repositories import ActivityRepository as repo
from app.routers import ActivityRouter, AdminActivityRouter
from app.services import AdminWriteService as aws_mod
from app.services.activity import projector, read_service as rs_mod
from tests.asgi_client import AsgiClient


# ---------------------------------------------------------------------------
# In-memory MongoDB stand-in with $regex, $in, $or, $and, cursor sort/limit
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


def _norm_dt(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
    return val


def _cmp_eq(a: Any, b: Any) -> bool:
    return _norm_dt(a) == _norm_dt(b)


def _cmp_lt(a: Any, b: Any) -> bool:
    return _norm_dt(a) < _norm_dt(b)


def _match_value(val: Any, cond: Any, exists: bool) -> bool:
    if isinstance(cond, dict) and any(k.startswith("$") for k in cond):
        if "$regex" in cond:
            if not exists or val is None:
                return False
            flags = re.IGNORECASE if "i" in str(cond.get("$options") or "") else 0
            return bool(re.search(str(cond["$regex"]), str(val), flags))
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
                if not exists or val is None or not _cmp_lt(target, val):
                    return False
            elif op == "$gte":
                if not exists or val is None or _cmp_lt(val, target):
                    return False
            elif op == "$lt":
                if not exists or val is None or not _cmp_lt(val, target):
                    return False
            elif op == "$lte":
                if not exists or val is None or _cmp_lt(target, val):
                    return False
        return True
    if not exists:
        return False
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
        if projection.get("_id", 1) and "_id" in out:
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
        pairs = [(key_or_list, direction or 1)] if isinstance(key_or_list, str) else list(key_or_list)
        docs = list(self._docs)
        for field, order in reversed(pairs):
            rev = int(order) < 0
            docs.sort(
                key=lambda d: (
                    _get_path(d, field)[1] is not None,
                    _norm_dt(_get_path(d, field)[1]) if _get_path(d, field)[1] is not None else "",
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
    def __init__(self, *, inserted_id=None, modified_count=0, deleted_count=0):
        self.inserted_id = inserted_id
        self.modified_count = modified_count
        self.deleted_count = deleted_count


class FakeCollection:
    def __init__(self, name: str):
        self.name = name
        self.docs: List[Dict[str, Any]] = []

    def create_index(self, keys, **kwargs):
        return kwargs.get("name") or "idx"

    def insert_one(self, doc: Dict[str, Any]):
        copy_doc = copy.deepcopy(doc)
        if "_id" not in copy_doc:
            copy_doc["_id"] = ObjectId()
        for existing in self.docs:
            if existing["_id"] == copy_doc["_id"]:
                raise DuplicateKeyError("dup")
        self.docs.append(copy_doc)
        return _WriteResult(inserted_id=copy_doc["_id"])

    def find(self, flt: Optional[Dict[str, Any]] = None, projection: Optional[Dict[str, Any]] = None):
        return FakeCursor([_apply_projection(d, projection) for d in self.docs if _matches(d, flt)])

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
            self._apply_update(new_doc, update, is_insert=True)
            if "_id" not in new_doc:
                new_doc["_id"] = ObjectId()
            self.docs.append(new_doc)
            return _WriteResult(inserted_id=new_doc["_id"])
        return _WriteResult()

    def find_one_and_update(self, flt: Dict[str, Any], update: Dict[str, Any], return_document=None):
        for doc in self.docs:
            if _matches(doc, flt):
                before = copy.deepcopy(doc)
                self._apply_update(doc, update, is_insert=False)
                return copy.deepcopy(doc) if return_document == ReturnDocument.AFTER else before
        return None

    def delete_one(self, flt: Dict[str, Any]):
        for i, doc in enumerate(self.docs):
            if _matches(doc, flt):
                self.docs.pop(i)
                return _WriteResult(deleted_count=1)
        return _WriteResult(deleted_count=0)

    def delete_many(self, flt: Dict[str, Any]):
        kept = [d for d in self.docs if not _matches(d, flt)]
        deleted = len(self.docs) - len(kept)
        self.docs = kept
        return _WriteResult(deleted_count=deleted)

    def bulk_write(self, ops, ordered=False):
        for op in ops:
            flt = op._filter
            doc = copy.deepcopy(op._doc)
            replaced = False
            for i, existing in enumerate(self.docs):
                if _matches(existing, flt):
                    self.docs[i] = doc
                    replaced = True
                    break
            if not replaced:
                self.docs.append(doc)
        return _WriteResult()


class FakeDB:
    def __init__(self):
        self._cols: Dict[str, FakeCollection] = {}

    def __getitem__(self, name: str) -> FakeCollection:
        if name not in self._cols:
            self._cols[name] = FakeCollection(name)
        return self._cols[name]

    def with_options(self, **kwargs):
        return self


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

GID_STORE = str(ObjectId())
GID_FOREIGN = str(ObjectId())
GID_TALLER = str(ObjectId())
GID_SUPPLIER = str(ObjectId())
GID_BUYER = str(ObjectId())

UID_OWNER = "owner-uid"
UID_MEMBER = "member-uid"
UID_OTHER = "other-member-uid"
UID_FOREIGN = "foreign-uid"
UID_ADMIN = "super-admin-uid"


def _build_app(user_state=None, group_selected=None):
    app = FastAPI()

    @app.middleware("http")
    async def inject_state(request: Request, call_next):
        if user_state is not None:
            request.state.user = user_state
        if group_selected is not None:
            request.state.groupSelected = group_selected
        return await call_next(request)

    app.include_router(ActivityRouter.activityRouter)
    app.include_router(AdminActivityRouter.adminActivityRouter)
    return app


def _seed_db() -> FakeDB:
    db = FakeDB()
    now = datetime.now(timezone.utc)

    db["Users"].insert_one({"uid": UID_OWNER, "name": "Ramón", "lastName": "Del Valle"})
    db["Users"].insert_one({"uid": UID_MEMBER, "name": "Luis", "lastName": "Pérez"})
    db["Users"].insert_one({"uid": UID_OTHER, "name": "Ana", "lastName": "Gómez"})
    db["Users"].insert_one({"uid": UID_FOREIGN, "name": "Otro", "lastName": "Usuario"})

    db["groups"].insert_one({
        "_id": ObjectId(GID_STORE),
        "name": "Refacciones Norte",
        "owner": UID_OWNER,
        "type": 1,
        "is_commissioner": True,
        "is_callcenter": True,
        "users": [UID_OWNER, UID_MEMBER, UID_OTHER],
        "location": {"type": "Point", "coordinates": [-99.1332, 19.4326]},
    })
    db["groups"].insert_one({
        "_id": ObjectId(GID_FOREIGN),
        "name": "Tienda Ajena",
        "owner": UID_FOREIGN,
        "type": 1,
        "users": [UID_FOREIGN],
    })

    db[repo.SETTINGS].insert_one({
        "_id": repo.SETTINGS_ID,
        "enabled": True,
        "market_enabled": True,
        "min_stores": 5,
        "min_quotes_for_winning_price": 3,
        "radius_km": 15,
        "no_offers_hours": 48,
        "not_ordered_days": 7,
        "low_sample_records": 3,
    })

    # Seed a completed job run so ready == True
    db[repo.JOB_RUNS].insert_one({
        "_id": "run-1",
        "kind": "full",
        "started_at": now - timedelta(minutes=10),
        "finished_at": now - timedelta(minutes=5),
        "status": "ok",
        "records_upserted": 6,
        "records_deleted": 0,
        "errors": [],
    })

    req_sell_id = str(ObjectId())
    req_buy_id = str(ObjectId())
    ord_buy_id = str(ObjectId())
    folio_id = str(ObjectId())
    req_com_id = str(ObjectId())
    off_cc_id = str(ObjectId())

    # Live source docs for timeline tests
    db["PartRequests"].insert_one({
        "_id": ObjectId(req_sell_id),
        "creatorGroup": GID_BUYER,
        "createdAt": now - timedelta(days=2, hours=2),
    })
    db["Offers"].insert_one({
        "_id": ObjectId(),
        "request_id": req_sell_id,
        "group_id": GID_STORE,
        "brand": "KYB",
        "price": 1420.0,
    })
    db["MostradorFolios"].insert_one({
        "_id": ObjectId(folio_id),
        "origin_group_id": GID_STORE,
        "folio_code": "F-104",
        "created_at": now - timedelta(days=1),
        "activity_log": [
            {
                "id": "log-1",
                "type": "folio_shared",
                "message": "Folio compartido",
                "piece_id": None,
                "shop_name": "Refacciones Norte",
                "created_at": now - timedelta(hours=23),
                "migrated": False,
            },
            {
                "id": "log-2",
                "type": "piece_quoted",
                "message": "Batería cotizada",
                "piece_id": "p1",
                "shop_name": "Refacciones Norte",
                "created_at": now - timedelta(hours=22),
                "migrated": False,
            },
            {
                "id": "log-sibling",
                "type": "piece_quoted",
                "message": "Otra pieza de hermano",
                "piece_id": "p2",
                "shop_name": "Refacciones Norte",
                "created_at": now - timedelta(hours=21),
                "migrated": False,
            },
        ],
    })
    db["Orders"].insert_one({
        "_id": ObjectId(ord_buy_id),
        "group": GID_STORE,
        "status": "RECIEVED",
        "created_at": now - timedelta(days=3),
        "ready_at": now - timedelta(days=2, hours=20),
        "picked_up_at": now - timedelta(days=2, hours=19),
        "delivery_failures": [
            {"id": "f1", "kind": "delivery", "reason": "store_closed", "at": now - timedelta(days=2, hours=22)}
        ],
        "status_history": [
            {"status": "RECIEVED", "timestamp": now - timedelta(days=2, hours=19)}
        ],
        "part_request": {
            "_id": req_buy_id,
            "part": {"tipoParteDescripcion": "Amortiguador delantero"},
            "vehicleInformation": {"maker": "VW", "model": "Jetta", "year": "2018"},
        },
    })
    # Seller-canceled order needing buyer decision
    canc_ord_id = str(ObjectId())
    canc_req_id = str(ObjectId())
    db["PartRequests"].insert_one({
        "_id": ObjectId(canc_req_id),
        "isActive": True,
        "last_cancellation": {"order_id": canc_ord_id},
    })
    db["Orders"].insert_one({
        "_id": ObjectId(canc_ord_id),
        "group": GID_STORE,
        "status": "CANCELED",
        "cancellation": {"by": "seller", "reason": "no_stock"},
        "part_request": {
            "_id": canc_req_id,
            "isActive": True,
            "last_cancellation": {"order_id": canc_ord_id},
            "part": {"tipoParteDescripcion": "Bomba de agua"},
            "vehicleInformation": {"maker": "VW", "model": "Jetta", "year": "2018"},
        },
    })

    # ActivityRecords across all 4 sides
    records = [
        # Sell 1: lost_price with 4 quotes (>=3) -> winning_* exposed with prices.view
        {
            "_id": f"sell:{req_sell_id}:{GID_STORE}",
            "side": "sell",
            "group_id": GID_STORE,
            "counterpart_group_id": GID_BUYER,
            "counterpart_name": "Taller López",
            "source": "marketplace",
            "request_id": req_sell_id,
            "outcome": "lost_price",
            "outcome_at": now - timedelta(days=2),
            "decided_by": "buyer",
            "part": {"tipo_parte_id": "tp-1", "name": "Amortiguador delantero", "categoria_id": 1, "categoria_name": "Suspensión", "quantity": 1},
            "vehicle": {"maker": "VW", "model": "Jetta", "year": "2018"},
            "your_unit_price": 1420.0,
            "has_price": True,
            "winning_unit_price": 1240.0,
            "winning_brand": "Monroe",
            "winning_delivery": "hoy",
            "other_prices": [1240.0, 1300.0, 1500.0],
            "other_offers_count": 3,
            "quotes_count": 4,
            "your_rank": 3,
            "amount": None,
            "response_minutes": 42.0,
            "sent_at": now - timedelta(days=2, hours=1),
            "sent_at_estimated": False,
            "reach_count": 18,
            "actor_uid": UID_MEMBER,
            "actor_name": "Luis Pérez",
            "delivery": {"failures": 0},
            "search_text": "amortiguador delantero vw jetta 2018 taller lopez",
            "created_at": now - timedelta(days=2, hours=2),
            "updated_at": now - timedelta(days=2),
        },
        # Sell 2: lost_price with ONLY 2 quotes (<3) -> winning_* MUST BE OMITTED!
        {
            "_id": f"sell:{str(ObjectId())}:{GID_STORE}",
            "side": "sell",
            "group_id": GID_STORE,
            "counterpart_group_id": GID_BUYER,
            "counterpart_name": "Taller Rápido",
            "source": "marketplace",
            "request_id": str(ObjectId()),
            "outcome": "lost_price",
            "outcome_at": now - timedelta(days=1),
            "decided_by": "buyer",
            "part": {"name": "Balatas traseras", "categoria_id": 2, "categoria_name": "Frenos", "quantity": 1},
            "vehicle": {"maker": "Chevrolet", "model": "Aveo", "year": "2019"},
            "your_unit_price": 680.0,
            "has_price": True,
            "winning_unit_price": 590.0,
            "winning_brand": "Brembo",
            "winning_delivery": "mañana",
            "other_prices": [590.0],
            "other_offers_count": 1,
            "quotes_count": 2,
            "your_rank": 2,
            "response_minutes": 15.0,
            "sent_at": now - timedelta(days=1, hours=1),
            "reach_count": 12,
            "actor_uid": UID_OTHER,
            "actor_name": "Ana Gómez",
            "delivery": {"failures": 0},
            "search_text": "balatas traseras chevrolet aveo 2019 taller rapido",
            "created_at": now - timedelta(days=1, hours=2),
            "updated_at": now - timedelta(days=1),
        },
        # Sell 3: Mostrador won
        {
            "_id": f"pos:{folio_id}:p1",
            "side": "sell",
            "group_id": GID_STORE,
            "counterpart_group_id": None,
            "counterpart_name": "Cliente Mostrador",
            "source": "mostrador",
            "folio_id": folio_id,
            "folio_code": "F-104",
            "piece_id": "p1",
            "outcome": "won",
            "outcome_at": now - timedelta(days=1),
            "part": {"name": "Batería LTH", "categoria_id": 3, "categoria_name": "Eléctrico", "quantity": 1},
            "vehicle": {"maker": "Nissan", "model": "Tsuru", "year": "2015"},
            "your_unit_price": 1950.0,
            "has_price": True,
            "quotes_count": 1,
            "amount": 1950.0,
            "actor_uid": UID_MEMBER,
            "actor_name": "Luis Pérez",
            "delivery": {"failures": 0},
            "search_text": "bateria lth nissan tsuru 2015 cliente mostrador f-104",
            "created_at": now - timedelta(days=1),
            "updated_at": now - timedelta(days=1),
        },
        # Sell 4: foreign store record (cross-tenant probe test)
        {
            "_id": f"sell:{str(ObjectId())}:{GID_FOREIGN}",
            "side": "sell",
            "group_id": GID_FOREIGN,
            "counterpart_group_id": GID_BUYER,
            "counterpart_name": "Otro Taller",
            "source": "marketplace",
            "request_id": str(ObjectId()),
            "outcome": "won",
            "part": {"name": "Filtro", "categoria_id": 4, "categoria_name": "Motor", "quantity": 1},
            "vehicle": {"maker": "Ford", "model": "Fiesta", "year": "2017"},
            "your_unit_price": 250.0,
            "has_price": True,
            "amount": 250.0,
            "actor_uid": UID_FOREIGN,
            "actor_name": "Otro",
            "delivery": {"failures": 0},
            "search_text": "filtro ford fiesta 2017",
            "created_at": now - timedelta(days=1),
            "updated_at": now - timedelta(days=1),
        },
        # Buy 1: bought with delivery failures + pickup timestamps + savings
        {
            "_id": f"buy:{req_buy_id}",
            "side": "buy",
            "group_id": GID_STORE,
            "counterpart_group_id": GID_SUPPLIER,
            "counterpart_name": "Refacciones Del Valle",
            "source": "marketplace",
            "request_id": req_buy_id,
            "order_id": ord_buy_id,
            "vehicle_id": "veh-1",
            "outcome": "bought",
            "outcome_at": now - timedelta(days=3),
            "part": {"tipo_parte_id": "tp-2", "name": "Bomba de gasolina", "categoria_id": 4, "categoria_name": "Motor", "quantity": 2},
            "vehicle": {"maker": "VW", "model": "Jetta", "year": "2018"},
            "your_unit_price": 600.0,
            "has_price": True,
            "other_prices": [750.0, 800.0],
            "other_offers_count": 2,
            "quotes_count": 3,
            "your_rank": 1,
            "amount": 1200.0,
            "saved_amount": 350.0,
            "first_offer_minutes": 9.0,
            "reach_count": 15,
            "actor_uid": UID_MEMBER,
            "actor_name": "Luis Pérez",
            "delivery": {"promised_at": now - timedelta(days=2, hours=18), "received_at": now - timedelta(days=2, hours=19), "late_minutes": 0.0, "failures": 1, "last_failure_reason": "store_closed"},
            "search_text": "bomba de gasolina vw jetta 2018 refacciones del valle",
            "created_at": now - timedelta(days=3),
            "updated_at": now - timedelta(days=2),
        },
        # Commission 1: closed
        {
            "_id": f"com:{req_com_id}",
            "side": "commission",
            "group_id": GID_STORE,
            "counterpart_group_id": GID_TALLER,
            "counterpart_name": "Taller Central",
            "supplier_group_id": GID_SUPPLIER,
            "supplier_name": "Refacciones Del Valle",
            "source": "marketplace",
            "request_id": req_com_id,
            "order_id": str(ObjectId()),
            "outcome": "closed",
            "outcome_at": now - timedelta(days=2),
            "part": {"name": "Alternador", "categoria_id": 3, "categoria_name": "Eléctrico", "quantity": 1},
            "vehicle": {"maker": "Nissan", "model": "Versa", "year": "2020"},
            "your_unit_price": 1560.0,
            "has_price": True,
            "quotes_count": 3,
            "your_rank": 1,
            "amount": 240.0,
            "taller_paid": 1560.0,
            "supplier_cost": 1320.0,
            "commission_amount": 240.0,
            "commission_pct": 18.2,
            "price_index": 0.92,
            "wait_minutes": 12.0,
            "actor_uid": UID_MEMBER,
            "actor_name": "Luis Pérez",
            "delivery": {"failures": 0},
            "search_text": "alternador nissan versa 2020 taller central refacciones del valle",
            "created_at": now - timedelta(days=2),
            "updated_at": now - timedelta(days=2),
        },
        # Callcenter 1: sold (NO buyer identity!)
        {
            "_id": f"cc:{off_cc_id}",
            "side": "callcenter",
            "group_id": GID_STORE,
            "counterpart_group_id": None,
            "counterpart_name": "",
            "store_group_id": GID_SUPPLIER,
            "store_name": "Refacciones Del Valle",
            "source": "marketplace",
            "offer_id": off_cc_id,
            "outcome": "sold",
            "outcome_at": now - timedelta(days=1),
            "part": {"name": "Radiador", "categoria_id": 5, "categoria_name": "Enfriamiento", "quantity": 1},
            "vehicle": {"maker": "Honda", "model": "Civic", "year": "2016"},
            "your_unit_price": 2100.0,
            "has_price": True,
            "amount": 2100.0,
            "response_minutes": 8.0,
            "approval_wait_minutes": 5.0,
            "sent_at": now - timedelta(days=1, hours=2),
            "actor_uid": UID_MEMBER,
            "actor_name": "Luis Pérez",
            "delivery": {"failures": 0},
            "search_text": f"radiador honda civic 2016 refacciones del valle luis perez {off_cc_id}",
            "created_at": now - timedelta(days=1, hours=3),
            "updated_at": now - timedelta(days=1),
        },
    ]
    for rec in records:
        db[repo.RECORDS].insert_one(rec)

    # Market doc (status == insufficient to verify no band/delta leaked; plus an ok doc on buy)
    db[repo.MARKET].insert_one({
        "_id": f"{GID_STORE}:sell:30",
        "group_id": GID_STORE,
        "side": "sell",
        "days": 30,
        "status": "insufficient",
        "zone_stores_count": 3,
        "radius_km": 15,
        "by_categoria": [
            {
                "categoria_id": 1,
                "categoria_name": "Suspensión",
                "sample_count": 4,
                "status": "insufficient",
                "peer_stores_count": 3,
                "your_median_index": 1.05,
                "zone_p25": 0.9,  # should be stripped when peer_stores_count < 5!
                "zone_median": 1.0,
                "zone_p75": 1.1,
                "delta_pct": 5.0,
            }
        ],
        "computed_at": now,
    })
    db[repo.MARKET].insert_one({
        "_id": f"{GID_STORE}:buy:30",
        "group_id": GID_STORE,
        "side": "buy",
        "days": 30,
        "status": "ok",
        "zone_stores_count": 7,
        "radius_km": 15,
        "by_categoria": [
            {
                "categoria_id": 4,
                "categoria_name": "Motor",
                "sample_count": 5,
                "status": "ok",
                "peer_stores_count": 6,
                "your_median_index": 0.92,
                "zone_p25": 0.95,
                "zone_median": 1.0,
                "zone_p75": 1.08,
                "delta_pct": -8.0,
            }
        ],
        "computed_at": now,
    })

    return db


@pytest.fixture
def env():
    db = _seed_db()
    grants_holder = {"keys": frozenset({
        g.REPORTS_VIEW,
        g.REPORTS_VIEW_ALL,
        g.REPORTS_VIEW_AMOUNTS,
        g.REPORTS_VIEW_MARKET,
        g.REPORTS_VIEW_COMMISSIONER,
        g.REPORTS_VIEW_CALLCENTER,
        g.PRICES_VIEW,
    })}

    def _effective_grants(uid, gid, req=None):
        return grants_holder["keys"]

    def _belongs(uid, gid, group_doc=None):
        if gid == GID_STORE:
            return uid in {UID_OWNER, UID_MEMBER, UID_OTHER}
        if gid == GID_FOREIGN:
            return uid == UID_FOREIGN
        return False

    def _is_owner(uid, gid, group_doc=None):
        return gid == GID_STORE and uid == UID_OWNER

    def _find_group(gid, projection=None):
        return db["groups"].find_one({"_id": ObjectId(gid)}, projection)

    def _find_user(flt):
        return db["Users"].find_one(flt)

    def _find_names(gids):
        out = {}
        for gid in gids:
            try:
                doc = db["groups"].find_one({"_id": ObjectId(gid)}, {"name": 1})
                if doc:
                    out[gid] = doc["name"]
            except Exception:
                pass
        return out

    with patch.object(repo.database, "db", db), \
         patch.object(aws_mod, "db", db), \
         patch.object(scope_mod.authz, "effective_grants", side_effect=_effective_grants), \
         patch.object(scope_mod.group_auth, "user_belongs_to_group", side_effect=_belongs), \
         patch.object(scope_mod.group_auth, "is_group_owner", side_effect=_is_owner), \
         patch.object(scope_mod.group_repo, "find_by_id", side_effect=_find_group), \
         patch.object(scope_mod.user_repo, "find_one", side_effect=_find_user), \
         patch.object(AdminActivityRouter.group_repo, "find_names_by_ids", side_effect=_find_names):
        yield db, grants_holder


# ---------------------------------------------------------------------------
# Strict authz & check order tests (401 -> 400 -> 403 member -> 404 disabled -> 403 grant)
# ---------------------------------------------------------------------------


def test_unauthenticated_401_across_all_routes(env):
    anon = AsgiClient(_build_app(user_state=None, group_selected=GID_STORE))
    for path in (
        "/actividad/status",
        "/actividad/resumen?vista=venta&days=30",
        "/actividad/historial?vista=venta",
        f"/actividad/records/sell:abc:{GID_STORE}?vista=venta",
        "/actividad/mercado?vista=venta&days=30",
        "/actividad/red?vista=comision&kind=talleres&days=30",
        "/actividad/tiendas?vista=callcenter&days=30",
        "/actividad/equipo?vista=callcenter&days=30",
        "/admin/actividad/settings",
        "/admin/actividad/stores",
        "/admin/actividad/runs",
    ):
        assert anon.get(path).status_code == 401, path

    assert anon.request("PUT", "/admin/actividad/settings", json={"enabled": True}).status_code == 401
    assert anon.request("PUT", f"/admin/actividad/stores/{GID_STORE}", json={"enabled": True}).status_code == 401
    assert anon.request("DELETE", f"/admin/actividad/stores/{GID_STORE}").status_code == 401
    assert anon.post(f"/admin/actividad/recalculate/{GID_STORE}").status_code == 401
    assert anon.post("/admin/actividad/recalculate-all").status_code == 401


def test_bad_inputs_return_400(env):
    c_bad_gid = AsgiClient(_build_app(user_state={"uid": UID_OWNER}, group_selected="not-an-oid"))
    assert c_bad_gid.get("/actividad/status").status_code == 400

    c_missing_gid = AsgiClient(_build_app(user_state={"uid": UID_OWNER}, group_selected=None))
    assert c_missing_gid.get("/actividad/status").status_code == 400

    c_ok = AsgiClient(_build_app(user_state={"uid": UID_OWNER}, group_selected=GID_STORE))
    assert c_ok.get("/actividad/resumen?vista=invalida&days=30").status_code == 400
    assert c_ok.get("/actividad/resumen?vista=venta&days=14").status_code == 400
    assert c_ok.get("/actividad/records/bad-id-no-colon?vista=venta").status_code == 400
    assert c_ok.get("/actividad/red?vista=comision&kind=otro&days=30").status_code == 400

    c_admin = AsgiClient(_build_app(user_state={"uid": UID_ADMIN, "super_admin": True}))
    assert c_admin.request("PUT", "/admin/actividad/stores/not-an-oid", json={"enabled": True}).status_code == 400
    assert c_admin.request("DELETE", "/admin/actividad/stores/not-an-oid").status_code == 400
    assert c_admin.post("/admin/actividad/recalculate/not-an-oid").status_code == 400


def test_foreign_group_returns_403_even_when_kill_switch_is_off(env):
    db, _ = env
    db[repo.SETTINGS].update_one({"_id": repo.SETTINGS_ID}, {"$set": {"enabled": False}})
    # Caller does NOT belong to GID_FOREIGN -> MUST get 403, NOT 404 actividad_disabled!
    c = AsgiClient(_build_app(user_state={"uid": UID_MEMBER}, group_selected=GID_FOREIGN))
    res = c.get("/actividad/status")
    assert res.status_code == 403


def test_kill_switch_off_returns_404_actividad_disabled_for_member_and_super_admin(env):
    db, _ = env
    db[repo.SETTINGS].update_one({"_id": repo.SETTINGS_ID}, {"$set": {"enabled": False}})

    member = AsgiClient(_build_app(user_state={"uid": UID_MEMBER}, group_selected=GID_STORE))
    res = member.get("/actividad/status")
    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "actividad_disabled"

    # Non-member super_admin is denied with 403 (no ambient bypass on tenant /actividad)
    admin = AsgiClient(_build_app(user_state={"uid": UID_ADMIN, "super_admin": True}, group_selected=GID_STORE))
    res_admin = admin.get("/actividad/status")
    assert res_admin.status_code == 403

    # Per-store override turns it ON for pilot store even when global is False
    db[repo.SETTINGS_OVERRIDES].insert_one({"_id": GID_STORE, "group_id": GID_STORE, "enabled": True})
    assert member.get("/actividad/status").status_code == 200


def test_missing_reports_view_returns_403_with_owner_name(env):
    _, grants_holder = env
    grants_holder["keys"] = frozenset({g.OFFERS_CREATE})
    c = AsgiClient(_build_app(user_state={"uid": UID_MEMBER}, group_selected=GID_STORE))
    res = c.get("/actividad/status")
    assert res.status_code == 403
    detail = res.json()["detail"]
    assert detail["code"] == "missing_grant"
    assert detail["owner_name"] == "Ramón Del Valle"


def test_view_and_tab_grants_enforced_server_side(env):
    _, grants_holder = env
    grants_holder["keys"] = frozenset({g.REPORTS_VIEW})
    c = AsgiClient(_build_app(user_state={"uid": UID_MEMBER}, group_selected=GID_STORE))

    # Mercado 403 without reports.view_market
    assert c.get("/actividad/mercado?vista=venta&days=30").status_code == 403
    # Disallowed views 403
    assert c.get("/actividad/resumen?vista=comision&days=30").status_code == 403
    assert c.get("/actividad/red?vista=comision&kind=talleres&days=30").status_code == 403
    assert c.get("/actividad/tiendas?vista=callcenter&days=30").status_code == 403

    # With callcenter grant but WITHOUT reports.view_all -> tiendas 200, equipo 403
    grants_holder["keys"] = frozenset({g.REPORTS_VIEW, g.REPORTS_VIEW_CALLCENTER})
    assert c.get("/actividad/tiendas?vista=callcenter&days=30").status_code == 200
    assert c.get("/actividad/equipo?vista=callcenter&days=30").status_code == 403


def test_cross_group_and_other_actor_records_return_404(env):
    db, grants_holder = env
    c = AsgiClient(_build_app(user_state={"uid": UID_MEMBER}, group_selected=GID_STORE))

    # Foreign group record returns 404
    foreign_rec = db[repo.RECORDS].find_one({"group_id": GID_FOREIGN})
    assert c.get(f"/actividad/records/{foreign_rec['_id']}?vista=venta").status_code == 404

    # Without reports.view_all, another actor's record returns 404 and historial omits it
    grants_holder["keys"] = frozenset({g.REPORTS_VIEW})
    other_rec = db[repo.RECORDS].find_one({"group_id": GID_STORE, "actor_uid": UID_OTHER})
    assert c.get(f"/actividad/records/{other_rec['_id']}?vista=venta").status_code == 404

    hist = c.get("/actividad/historial?vista=venta").json()["body"]
    assert all(item["actor_uid"] == UID_MEMBER for item in hist["items"])


# ---------------------------------------------------------------------------
# Redaction & privacy tests
# ---------------------------------------------------------------------------


def test_redactions_amounts_prices_and_min_quotes_winning_price(env):
    db, grants_holder = env
    c = AsgiClient(_build_app(user_state={"uid": UID_MEMBER}, group_selected=GID_STORE))

    # 1. Without amounts & without prices
    grants_holder["keys"] = frozenset({
        g.REPORTS_VIEW,
        g.REPORTS_VIEW_ALL,
        g.REPORTS_VIEW_COMMISSIONER,
        g.REPORTS_VIEW_CALLCENTER,
    })
    resumen = c.get("/actividad/resumen?vista=venta&days=30").json()["body"]
    assert resumen["amounts"] is None
    assert resumen["market_preview"] is None
    assert all(b["amount"] is None for b in resumen["weekly_buckets"])

    hist_sell = c.get("/actividad/historial?vista=venta").json()["body"]
    for item in hist_sell["items"]:
        for key in ("amount", "saved_amount", "taller_paid", "supplier_cost", "commission_amount"):
            assert key not in item
        for key in ("your_unit_price", "winning_unit_price", "winning_brand", "winning_delivery", "other_prices", "min_price", "max_price"):
            assert key not in item

    red_res = c.get("/actividad/red?vista=comision&kind=talleres&days=30").json()["body"]
    assert red_res["items"]
    assert "commission_amount" not in red_res["items"][0]

    tiendas_res = c.get("/actividad/tiendas?vista=callcenter&days=30").json()["body"]
    assert tiendas_res["items"]
    assert "sales_amount" not in tiendas_res["items"][0]

    # 2. With prices.view: quotes_count >= 3 exposes winning_*, quotes_count < 3 omits winning_*!
    grants_holder["keys"] = frozenset({g.REPORTS_VIEW, g.REPORTS_VIEW_ALL, g.PRICES_VIEW})
    rec_4 = db[repo.RECORDS].find_one({"group_id": GID_STORE, "quotes_count": 4})
    rec_2 = db[repo.RECORDS].find_one({"group_id": GID_STORE, "quotes_count": 2})

    d4 = c.get(f"/actividad/records/{rec_4['_id']}?vista=venta").json()["body"]
    assert d4["record"]["your_unit_price"] == 1420.0
    assert d4["record"]["winning_unit_price"] == 1240.0
    assert d4["comparison"]["winning_unit_price"] == 1240.0
    assert d4["comparison"]["winning_brand"] == "Monroe"

    d2 = c.get(f"/actividad/records/{rec_2['_id']}?vista=venta").json()["body"]
    assert d2["record"]["your_unit_price"] == 680.0
    for rec_key in ("winning_unit_price", "winning_brand", "winning_delivery"):
        assert rec_key not in d2["record"]
        assert rec_key not in d2["comparison"]
    assert d2["comparison"]["winning_price_hidden"] is True


def test_mercado_anonymity_and_callcenter_buyer_privacy(env):
    db, _ = env
    c = AsgiClient(_build_app(user_state={"uid": UID_OWNER}, group_selected=GID_STORE))

    # Mercado insufficient strips zone bands & deltas, never leaks store IDs/names
    m_sell = c.get("/actividad/mercado?vista=venta&days=30")
    assert m_sell.status_code == 200
    body_m = m_sell.json()["body"]
    assert body_m["status"] == "insufficient"
    row = body_m["by_categoria"][0]
    assert row["status"] == "insufficient"
    assert row["zone_p25"] is None
    assert row["zone_median"] is None
    assert row["zone_p75"] is None
    assert row["delta_pct"] is None
    assert "Tienda Ajena" not in m_sell.text
    assert GID_FOREIGN not in m_sell.text

    # Callcenter never leaks buyer identities anywhere
    cc_rec = db[repo.RECORDS].find_one({"side": "callcenter"})
    for url in (
        "/actividad/resumen?vista=callcenter&days=30",
        "/actividad/historial?vista=callcenter",
        f"/actividad/records/{cc_rec['_id']}?vista=callcenter",
        "/actividad/tiendas?vista=callcenter&days=30",
        "/actividad/equipo?vista=callcenter&days=30",
    ):
        res = c.get(url)
        assert res.status_code == 200, url
        assert GID_BUYER not in res.text
        assert "Taller López" not in res.text
        assert "Taller Central" not in res.text

    cc_detail = c.get(f"/actividad/records/{cc_rec['_id']}?vista=callcenter").json()["body"]
    assert cc_detail["comparison"] is None
    assert cc_detail["record"]["counterpart_group_id"] is None
    assert cc_detail["record"]["counterpart_name"] == ""


# ---------------------------------------------------------------------------
# Happy-path real service flows (search, pagination, timelines, insights, admin)
# ---------------------------------------------------------------------------


def test_resumen_historial_and_live_timelines(env):
    db, _ = env
    c = AsgiClient(_build_app(user_state={"uid": UID_OWNER}, group_selected=GID_STORE))

    # Status
    st = c.get("/actividad/status").json()["body"]
    assert st["enabled"] is True
    assert st["ready"] is True
    assert st["is_owner"] is True
    assert {v["key"] for v in st["views"]} == {"compra", "venta", "comision", "callcenter"}

    # Buying Resumen: needs_decision_count + counterparts_preview + market_preview
    buy_res = c.get("/actividad/resumen?vista=compra&days=30").json()["body"]
    assert buy_res["needs_decision_count"] == 1
    assert "Bomba de agua" in (buy_res["needs_decision_summary"] or "")
    assert buy_res["savings_measurable"] is True
    assert buy_res["amounts"]["spent"] == 1200.0
    assert buy_res["amounts"]["saved"] == 350.0
    assert len(buy_res["counterparts_preview"]) == 1
    assert len(buy_res["market_preview"]) == 1
    assert len(buy_res["weekly_buckets"]) == 12

    # Historial: accent-stripped multi-word q, unlimited days, cursor pagination
    h1 = c.get("/actividad/historial?vista=venta&q=bateria+tsuru").json()["body"]
    assert h1["total_matching"] == 1
    assert h1["items"][0]["source"] == "mostrador"

    p1 = c.get("/actividad/historial?vista=venta&limit=2").json()["body"]
    assert len(p1["items"]) == 2
    assert p1["next_cursor"] is not None
    p2 = c.get(f"/actividad/historial?vista=venta&limit=2&cursor={p1['next_cursor']}").json()["body"]
    assert len(p2["items"]) == 1
    assert p2["next_cursor"] is None

    # Live-read timelines
    buy_rec = db[repo.RECORDS].find_one({"side": "buy"})
    buy_detail = c.get(f"/actividad/records/{buy_rec['_id']}?vista=compra").json()["body"]
    kinds = [e["kind"] for e in buy_detail["timeline"]]
    assert "delivery_failure" in kinds
    assert "ready_for_pickup" in kinds
    assert "picked_up" in kinds
    assert buy_detail["primary_action"]["kind"] == "repeat_part"

    pos_rec = db[repo.RECORDS].find_one({"source": "mostrador"})
    pos_detail = c.get(f"/actividad/records/{pos_rec['_id']}?vista=venta").json()["body"]
    folio_logs = [e for e in pos_detail["timeline"] if e["kind"] == "folio_log"]
    assert [e["title"] for e in folio_logs] == ["Folio compartido", "Batería cotizada"]
    assert folio_logs[0]["subtitle"] == "Refacciones Norte"
    assert folio_logs[0]["at"] is not None

    com_rec = db[repo.RECORDS].find_one({"side": "commission"})
    com_detail = c.get(f"/actividad/records/{com_rec['_id']}?vista=comision").json()["body"]
    assert com_detail["commission_breakdown"]["commission_amount"] == 240.0
    assert com_detail["primary_action"]["kind"] == "view_order"

    # Proveedores red endpoint: commission_amount != supplier_cost, price_vs_quotes_pct computed
    red_prov = c.get("/actividad/red?vista=comision&kind=proveedores&days=30").json()["body"]
    assert len(red_prov["items"]) == 1
    prov = red_prov["items"][0]
    assert prov["commission_amount"] == 240.0
    assert prov["supplier_cost"] == 1320.0
    assert prov["price_vs_quotes_pct"] == -8.0

    # Comision resumen commission_pct rounds to 1 decimal matching classifier
    com_res = c.get("/actividad/resumen?vista=comision&days=30").json()["body"]
    assert com_res["amounts"]["commission_pct"] == 18.2


def test_admin_actividad_endpoints_and_audit_log(env):
    db, _ = env
    member = AsgiClient(_build_app(user_state={"uid": UID_MEMBER}, group_selected=GID_STORE))
    assert member.get("/admin/actividad/settings").status_code == 403

    admin = AsgiClient(_build_app(user_state={"uid": UID_ADMIN, "super_admin": True}))

    # Settings GET/PUT
    s_get = admin.get("/admin/actividad/settings")
    assert s_get.status_code == 200
    assert s_get.json()["body"]["enabled"] is True

    s_put = admin.request("PUT", "/admin/actividad/settings", json={"min_stores": 6, "enabled": False})
    assert s_put.status_code == 200
    assert s_put.json()["body"]["min_stores"] == 6
    assert s_put.json()["body"]["enabled"] is False

    # Store overrides PUT/GET/DELETE
    ov_put = admin.request("PUT", f"/admin/actividad/stores/{GID_STORE}", json={"enabled": True, "market_enabled": False})
    assert ov_put.status_code == 200
    assert ov_put.json()["body"]["store_name"] == "Refacciones Norte"

    ov_list = admin.get("/admin/actividad/stores")
    assert ov_list.status_code == 200
    assert len(ov_list.json()["body"]["items"]) == 1

    ov_del = admin.request("DELETE", f"/admin/actividad/stores/{GID_STORE}")
    assert ov_del.status_code == 200
    assert admin.get("/admin/actividad/stores").json()["body"]["items"] == []

    # Runs list
    runs = admin.get("/admin/actividad/runs?limit=10")
    assert runs.status_code == 200
    assert len(runs.json()["body"]["runs"]) >= 1

    # Recalculate single group
    with patch.object(projector, "recalculate_group", return_value={"run_id": "g-run", "status": "ok", "records_upserted": 4, "records_deleted": 0}):
        rg = admin.post(f"/admin/actividad/recalculate/{GID_STORE}")
    assert rg.status_code == 200
    assert rg.json()["body"]["records_upserted"] == 4

    # Recalculate-all async 202
    with patch.object(projector, "run_full", return_value={"run_id": "all-run", "status": "ok"}) as run_full_mock:
        ra = admin.post("/admin/actividad/recalculate-all")
    assert ra.status_code == 202
    assert ra.json()["body"]["status"] == "started"
    assert ra.json()["body"]["run_id"]

    # Already running when active lease exists
    db[repo.JOB_LEASE].insert_one({
        "_id": repo.LEASE_ID,
        "holder": "full:running-1",
        "kind": "full",
        "acquired_at": datetime.now(timezone.utc),
        "lease_until": datetime.now(timezone.utc) + timedelta(minutes=10),
    })
    ra2 = admin.post("/admin/actividad/recalculate-all")
    assert ra2.status_code == 202
    assert ra2.json()["body"]["status"] == "already_running"

    # AdminAuditLog recorded mutations
    actions = [doc["action"] for doc in db["AdminAuditLog"].docs]
    assert "update_activity_settings" in actions
    assert "set_activity_store_override" in actions
    assert "clear_activity_store_override" in actions
    assert "recalculate_activity_group" in actions
    assert "recalculate_activity_all" in actions


def test_two_store_lost_quote_does_not_leak_competitor_price_via_min_other_or_gap(env):
    db, _ = env
    # Isolate selling lost_price to ONLY the 2-store record (quotes_count == 2 < min_quotes_for_winning_price == 3)
    db[repo.RECORDS].delete_many({"group_id": GID_STORE, "side": "sell", "quotes_count": 4})
    rec_2_doc = db[repo.RECORDS].find_one({"group_id": GID_STORE, "side": "sell", "quotes_count": 2})
    assert rec_2_doc is not None
    rec_2_id = rec_2_doc["_id"]

    c = AsgiClient(_build_app(user_state={"uid": UID_OWNER}, group_selected=GID_STORE))

    hist = c.get("/actividad/historial?vista=venta").json()["body"]
    rec_2 = next(item for item in hist["items"] if item["_id"] == rec_2_id)
    assert "winning_unit_price" not in rec_2
    assert "min_price" not in rec_2
    assert "other_prices" not in rec_2

    det = c.get(f"/actividad/records/{rec_2_id}?vista=venta").json()["body"]
    comp = det["comparison"] or {}
    assert comp.get("winning_price_hidden") is True
    assert "winning_unit_price" not in comp
    assert "min_price" not in comp
    assert not comp.get("other_prices")

    resumen = c.get("/actividad/resumen?vista=venta&days=30").json()["body"]
    assert (resumen.get("amounts") or {}).get("lost_price_avg_gap") is None


def test_historial_no_offers_focus_insight_preserves_store_avg_reach_with_offers(env):
    db, _ = env
    now = datetime.now(timezone.utc)
    db[repo.RECORDS].delete_many({"group_id": GID_STORE, "side": "buy"})
    db[repo.RECORDS].insert_one({
        "_id": "buy:req_b_no_offers",
        "side": "buy",
        "group_id": GID_STORE,
        "source": "marketplace",
        "request_id": "req_b_no_offers",
        "outcome": "no_offers",
        "part": {"name": "Filtro aire", "categoria_id": 4, "categoria_name": "Motor", "quantity": 1},
        "vehicle": {"maker": "VW", "model": "Jetta", "year": "2018"},
        "quotes_count": 0,
        "reach_count": 4,
        "actor_uid": UID_OWNER,
        "search_text": "filtro aire vw jetta 2018",
        "created_at": now - timedelta(days=3),
        "updated_at": now - timedelta(days=3),
    })
    db[repo.RECORDS].insert_one({
        "_id": "buy:req_b_with_offers_reach",
        "side": "buy",
        "group_id": GID_STORE,
        "source": "marketplace",
        "request_id": "req_b_with_offers_reach",
        "outcome": "bought",
        "part": {"name": "Bujia", "categoria_id": 4, "categoria_name": "Motor", "quantity": 1},
        "vehicle": {"maker": "VW", "model": "Jetta", "year": "2018"},
        "your_unit_price": 120.0,
        "has_price": True,
        "amount": 120.0,
        "quotes_count": 3,
        "reach_count": 18,
        "actor_uid": UID_OWNER,
        "search_text": "bujia vw jetta 2018",
        "created_at": now - timedelta(days=2),
        "updated_at": now - timedelta(days=2),
    })
    c = AsgiClient(_build_app(user_state={"uid": UID_OWNER}, group_selected=GID_STORE))
    hist = c.get("/actividad/historial?vista=compra&outcome=no_offers&days=30").json()["body"]
    fi = hist.get("focus_insight") or {}
    assert fi.get("type") == "no_offers"
    assert (fi.get("params") or {}).get("avg_reach_with_offers") == 18


def test_historial_outcome_counts_all_stays_zero_when_only_removed_parts_exist(env):
    db, _ = env
    now = datetime.now(timezone.utc)
    db[repo.RECORDS].delete_many({"group_id": GID_STORE, "side": "buy"})
    db[repo.RECORDS].insert_one({
        "_id": "buy:removed-only",
        "side": "buy",
        "group_id": GID_STORE,
        "source": "marketplace",
        "request_id": "removed-only",
        "outcome": "removed",
        "removed": True,
        "part": {"name": "Pieza quitada", "categoria_id": 4, "categoria_name": "Motor", "quantity": 1},
        "vehicle": {"maker": "VW", "model": "Jetta", "year": "2018"},
        "actor_uid": UID_OWNER,
        "search_text": "pieza quitada vw jetta 2018",
        "created_at": now - timedelta(days=1),
        "updated_at": now - timedelta(days=1),
    })
    c = AsgiClient(_build_app(user_state={"uid": UID_OWNER}, group_selected=GID_STORE))
    hist = c.get("/actividad/historial?vista=compra").json()["body"]
    assert hist["outcome_counts"]["all"] == 0
    assert hist["outcome_counts"]["removed"] == 1


