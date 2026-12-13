import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from typing import Any, Dict, List, Optional

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING

from app.config import database
from app.utils.datetime_utils import serialize_datetime, utc_timestamp_ms

COLLECTION = "notifications"
db = database.db
logger = logging.getLogger(__name__)

# Wait before the next delivery attempt, by how many attempts have failed so far (the last delay repeats).
RETRY_DELAY_SECONDS = [5, 30, 120, 600, 1800]
MAX_DELIVERY_ATTEMPTS = 8


def _now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_indexes() -> None:
    if db is None:
        return
    db[COLLECTION].create_index([("owner", ASCENDING), ("ownerGroup", ASCENDING), ("createdAt", DESCENDING)])
    db[COLLECTION].create_index([("owner", ASCENDING), ("read", ASCENDING)])
    db[COLLECTION].create_index([("uid", ASCENDING)], unique=True, sparse=True)
    db[COLLECTION].create_index([("decision_key", ASCENDING), ("resolved_at", ASCENDING)], sparse=True)
    db[COLLECTION].create_index([("guest_token", ASCENDING), ("createdAt", DESCENDING)], sparse=True)


def ensure_outbox_index() -> None:
    """The delivery outbox index: only notices still waiting for (or in the middle of) delivery are indexed."""
    if db is None:
        return
    try:
        db[COLLECTION].create_index(
            [("delivery.state", ASCENDING), ("delivery.lease_until", ASCENDING)],
            partialFilterExpression={"delivery.state": {"$in": ["pending", "sending"]}},
        )
    except Exception:
        logger.warning("could not create the notification outbox index; claim queries will not be indexed", exc_info=True)


def insert(doc: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    payload = {**doc, "createdAt": doc.get("createdAt") or now}
    result = db[COLLECTION].insert_one(payload)
    payload["_id"] = str(result.inserted_id)
    return payload


def insert_many(docs: List[Dict[str, Any]], state: str = "pending") -> List[Dict[str, Any]]:
    """Saves many notices with their delivery bookkeeping: "pending" for the outbox, "delivered" when sent inline."""
    if not docs:
        return []
    now = _now()
    delivery: Dict[str, Any] = {"state": state, "attempts": 0}
    if state == "delivered":
        delivery["delivered_at"] = now
    payloads = [
        {**doc, "createdAt": doc.get("createdAt") or now, "delivery": dict(delivery)}
        for doc in docs
    ]
    result = db[COLLECTION].insert_many(payloads)
    for idx, inserted_id in enumerate(result.inserted_ids):
        payloads[idx]["_id"] = str(inserted_id)
    return payloads


def _object_ids(ids: List[str]) -> List[Any]:
    out: List[Any] = []
    for raw in ids:
        try:
            out.append(ObjectId(raw))
        except Exception:
            out.append(raw)
    return out


def claim_pending(limit: int, lease_seconds: int, now: datetime) -> List[Dict[str, Any]]:
    """Takes up to `limit` notices to deliver: pending ones, plus ones whose delivery lease expired (a dead worker).

    The claim is the update, not the read: it only touches the ids found here that still match the filter, and stamps
    a fresh token, so a second dispatcher racing us gets the notices we did not win.
    """
    waiting = {
        "$or": [
            {
                "delivery.state": "pending",
                "$or": [{"delivery.next_attempt_at": None}, {"delivery.next_attempt_at": {"$lte": now}}],
            },
            {"delivery.state": "sending", "delivery.lease_until": {"$lt": now}},
        ]
    }
    candidates = db[COLLECTION].find(waiting, {"_id": 1}).sort("createdAt", ASCENDING).limit(max(limit, 1))
    ids = [doc["_id"] for doc in candidates]
    if not ids:
        return []
    token = uuid4().hex
    db[COLLECTION].update_many(
        {"_id": {"$in": ids}, **waiting},
        {"$set": {
            "delivery.state": "sending",
            "delivery.lease_until": now + timedelta(seconds=lease_seconds),
            "delivery.claim": token,
        }},
    )
    claimed = []
    for doc in db[COLLECTION].find({"_id": {"$in": ids}, "delivery.claim": token}):
        doc["_id"] = str(doc["_id"])
        claimed.append(doc)
    return claimed


def mark_delivered(ids: List[str], claim: str) -> None:
    """Marks delivered only the notices still held by this claim (a worker whose lease expired changes nothing)."""
    if not ids:
        return
    db[COLLECTION].update_many(
        {"_id": {"$in": _object_ids(ids)}, "delivery.claim": claim},
        {
            "$set": {"delivery.state": "delivered", "delivery.delivered_at": _now()},
            "$unset": {"delivery.lease_until": "", "delivery.claim": ""},
        },
    )


def release_failed(
    ids: List[str],
    error: str,
    claim: str,
    max_attempts: int = MAX_DELIVERY_ATTEMPTS,
    now: Optional[datetime] = None,
) -> None:
    """Counts a failed attempt and puts the notices back in line after a growing delay, or gives up at `max_attempts`.

    Only notices still held by `claim` are touched.
    """
    if not ids:
        return
    now = now or _now()
    held = list(db[COLLECTION].find({"_id": {"$in": _object_ids(ids)}, "delivery.claim": claim}))
    by_attempts: Dict[int, List[Any]] = {}
    for doc in held:
        attempts = ((doc.get("delivery") or {}).get("attempts") or 0) + 1
        by_attempts.setdefault(attempts, []).append(doc["_id"])
    gave_up = 0
    for attempts, doc_ids in by_attempts.items():
        flt = {"_id": {"$in": doc_ids}, "delivery.claim": claim}
        if attempts >= max_attempts:
            gave_up += len(doc_ids)
            update_set = {"delivery.state": "failed"}
        else:
            delay = RETRY_DELAY_SECONDS[min(attempts, len(RETRY_DELAY_SECONDS)) - 1]
            update_set = {"delivery.state": "pending", "delivery.next_attempt_at": now + timedelta(seconds=delay)}
        update_set["delivery.last_error"] = error[:500]
        db[COLLECTION].update_many(
            flt,
            {
                "$inc": {"delivery.attempts": 1},
                "$set": update_set,
                "$unset": {"delivery.lease_until": "", "delivery.claim": ""},
            },
        )
    if gave_up:
        logger.warning("notification delivery gave up on %d notices after %d attempts: %s", gave_up, max_attempts, error[:200])


def find_for_user(
    *,
    owner: str,
    owner_group: str,
    callcenter_only: Optional[bool] = None,
    skip: int = 0,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    query: Dict[str, Any] = {"owner": owner, "ownerGroup": owner_group}
    if callcenter_only is True:
        query["callcenterId"] = {"$exists": True, "$ne": None}
    elif callcenter_only is False:
        query["$or"] = [{"callcenterId": {"$exists": False}}, {"callcenterId": None}]

    cursor = (
        db[COLLECTION]
        .find(query)
        .sort("createdAt", DESCENDING)
        .skip(max(skip, 0))
        .limit(min(max(limit, 1), 500))
    )
    return [_serialize(doc) for doc in cursor]


def find_by_id(notification_id: str, owner: str) -> Optional[Dict[str, Any]]:
    try:
        oid = ObjectId(notification_id)
    except Exception:
        return None
    doc = db[COLLECTION].find_one({"_id": oid, "owner": owner})
    return _serialize(doc) if doc else None


def mark_read(notification_id: str, owner: str) -> bool:
    try:
        oid = ObjectId(notification_id)
    except Exception:
        return False
    result = db[COLLECTION].update_one(
        {"_id": oid, "owner": owner},
        {"$set": {"read": True, "updatedAt": _now()}},
    )
    # Some notices are decisions that opening them settles (a folio you were shown, a handoff you saw).
    db[COLLECTION].update_one(
        {"_id": oid, "owner": owner, "resolved_at": None, "$or": OPENED_IS_RESOLVED},
        {"$set": {"resolved_at": utc_timestamp_ms(_now())}},
    )
    return result.modified_count > 0


OPENED_IS_RESOLVED = [
    {"type": {"$in": ["MOSTRADOR_FOLIO_SHARED", "MOSTRADOR_FOLIO_ASSIGNED"]}},
    {"type": "DELIVERY_HANDED_OFF", "decision_key": {"$ne": None}},
]


def resolve_by_decision_key(key: str, at_ms: int) -> int:
    result = db[COLLECTION].update_many(
        {"decision_key": key, "resolved_at": None},
        {"$set": {"resolved_at": at_ms, "updatedAt": _now()}},
    )
    return result.modified_count


def resolve_by_decision_key_for_owner(key: str, owner: str, owner_group: str, at_ms: int) -> int:
    """Close one inbox's open action with this key (another inbox with the same key keeps its own)."""
    result = db[COLLECTION].update_many(
        {"decision_key": key, "owner": owner, "ownerGroup": owner_group, "resolved_at": None},
        {"$set": {"resolved_at": at_ms, "updatedAt": _now()}},
    )
    return result.modified_count


def resolve_by_decision_prefix(prefix: str, at_ms: int) -> int:
    import re
    result = db[COLLECTION].update_many(
        {"decision_key": {"$regex": "^" + re.escape(prefix)}, "resolved_at": None},
        {"$set": {"resolved_at": at_ms, "updatedAt": _now()}},
    )
    return result.modified_count


def summary_for_user(owner: str, owner_group: str) -> Dict[str, int]:
    base: Dict[str, Any] = {"owner": owner, "ownerGroup": owner_group}
    unread = {**base, "read": False}
    return {
        "unread_buy": db[COLLECTION].count_documents({**unread, "side": "buy"}),
        "unread_sell": db[COLLECTION].count_documents({**unread, "side": "sell"}),
        "unread_total": db[COLLECTION].count_documents(unread),
        "decisions_open": db[COLLECTION].count_documents(
            {**base, "decision_key": {"$ne": None}, "resolved_at": None}
        ),
    }


def mark_all_read(owner: str, owner_group: str, callcenter_only: Optional[bool] = None) -> int:
    query: Dict[str, Any] = {"owner": owner, "ownerGroup": owner_group, "read": False}
    if callcenter_only is True:
        query["callcenterId"] = {"$exists": True, "$ne": None}
    elif callcenter_only is False:
        query["$or"] = [{"callcenterId": {"$exists": False}}, {"callcenterId": None}]

    result = db[COLLECTION].update_many(
        query,
        {"$set": {"read": True, "updatedAt": _now()}},
    )
    return result.modified_count


# Guest riders (no account): every query is pinned to the token, so one guest never
# reads or touches another guest's or an account's notifications.

def find_for_guest(token: str, skip: int = 0, limit: int = 50) -> List[Dict[str, Any]]:
    if not token:
        return []
    cursor = (
        db[COLLECTION]
        .find({"guest_token": token})
        .sort("createdAt", DESCENDING)
        .skip(max(skip, 0))
        .limit(min(max(limit, 1), 100))
    )
    return [_serialize(doc) for doc in cursor]


def count_unread_for_guest(token: str) -> int:
    if not token:
        return 0
    return db[COLLECTION].count_documents({"guest_token": token, "read": False})


def mark_read_for_guest(token: str, ids: Optional[List[str]] = None) -> int:
    if not token:
        return 0
    query: Dict[str, Any] = {"guest_token": token, "read": False}
    if ids is not None:
        oids = []
        for raw in ids:
            try:
                oids.append(ObjectId(raw))
            except Exception:
                continue
        if not oids:
            return 0
        query["_id"] = {"$in": oids}
    result = db[COLLECTION].update_many(query, {"$set": {"read": True, "updatedAt": _now()}})
    return result.modified_count


def _utc_timestamp_ms(value: datetime) -> int:
    return utc_timestamp_ms(value)


def _serialize(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not doc:
        return None
    out = dict(doc)
    out.pop("delivery", None)  # outbox bookkeeping (claim token, lease) is not for clients
    if "_id" in out:
        out["id"] = str(out.pop("_id"))
    if isinstance(out.get("createdAt"), datetime):
        out["timestamp"] = _utc_timestamp_ms(out["createdAt"])
    return out


try:
    ensure_indexes()
except Exception:
    pass
