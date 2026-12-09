from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from app.config import database
from app.schemas.Order import live_order_status_filter
from bson import ObjectId


def _object_id_eq_expr(var_name: str) -> Dict[str, Any]:
    """Match groups._id to a string variable; empty/invalid ids never match."""
    return {
        "$eq": [
            "$_id",
            {
                "$convert": {
                    "input": f"$${var_name}",
                    "to": "objectId",
                    "onError": None,
                    "onNull": None,
                }
            },
        ]
    }


def _updated_at_completion_match_expr(start_utc: datetime, end_utc: datetime) -> Dict[str, Any]:
    """
    Orders usually store updated_at as a string (Order.toJson uses str(datetime)).
    Comparing that field to BSON dates in a plain $match never matches; parse in $expr instead.
    Handles updated_at stored as date or as Python's default str (space between date and time).
    """
    return {
        "$expr": {
            "$let": {
                "vars": {
                    "parsed": {
                        "$switch": {
                            "branches": [
                                {
                                    "case": {"$eq": [{"$type": "$updated_at"}, "date"]},
                                    "then": "$updated_at",
                                },
                            ],
                            "default": {
                                "$dateFromString": {
                                    "dateString": {
                                        "$replaceOne": {
                                            "input": {"$toString": "$updated_at"},
                                            "find": " ",
                                            "replacement": "T",
                                        }
                                    },
                                    "onError": None,
                                    "onNull": None,
                                }
                            },
                        }
                    }
                },
                "in": {
                    "$and": [
                        {"$ne": ["$$parsed", None]},
                        {"$gte": ["$$parsed", start_utc]},
                        {"$lte": ["$$parsed", end_utc]},
                    ]
                },
            }
        }
    }


def insert(order: dict):
    return database.db["Orders"].insert_one(order)


def find_by_id(id: ObjectId):
    return database.db["Orders"].aggregate([
        {
            "$match": {"_id": id}
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_id": "$offer.group_id"},
                "pipeline": [
                    {"$match": {"$expr": _object_id_eq_expr("group_id")}}
                ],
                "as": "offer_group"
            }
        },
        {
            "$unwind": {
                "path": "$offer_group",
                "preserveNullAndEmptyArrays": True
            }
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"creator_group": "$part_request.creatorGroup"},
                "pipeline": [
                    {"$match": {"$expr": _object_id_eq_expr("creator_group")}}
                ],
                "as": "request_group"
            }
        },
        {
            "$unwind": {
                "path": "$request_group",
                "preserveNullAndEmptyArrays": True
            }
        },
    ])


def find(
    filters: Dict[str, Any],
    updated_at_completion_bounds: Optional[Tuple[datetime, datetime]] = None,
):
    match_stage = dict(filters)
    if updated_at_completion_bounds:
        start_utc, end_utc = updated_at_completion_bounds
        if "$expr" in match_stage:
            raise ValueError("filters cannot contain $expr when using updated_at_completion_bounds")
        match_stage.update(_updated_at_completion_match_expr(start_utc, end_utc))

    return database.db["Orders"].aggregate([
        {
            "$match": match_stage
        },
        {
            "$lookup": {
                "from": "users",
                "localField": "creator_user",
                "foreignField": "uid",
                "as": "user"
            }
        },
        {
            "$unwind": {
                "path": "$user",
                "preserveNullAndEmptyArrays": True
            }
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_id": "$offer.group_id"},
                "pipeline": [
                    {"$match": {"$expr": _object_id_eq_expr("group_id")}}
                ],
                "as": "offer_group"
            }
        },
        {
            "$unwind": {
                "path": "$offer_group",
                "preserveNullAndEmptyArrays": True
            }
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"creator_group": "$part_request.creatorGroup"},
                "pipeline": [
                    {"$match": {"$expr": _object_id_eq_expr("creator_group")}}
                ],
                "as": "request_group"
            }
        },
        {
            "$unwind": {
                "path": "$request_group",
                "preserveNullAndEmptyArrays": True
            }
        },
        {
            "$sort": {"created_at": -1}
        }
    ])


def find_one(filters):
    return database.db["Orders"].find_one(filters)


def clear_request_cancellation(request_id: str, *, closed: bool = False):
    """The orders carry a snapshot of their request: keep its cancel marker in step with the live request."""
    update = {"part_request.last_cancellation": None}
    if closed:
        update["part_request.isActive"] = False
    return database.db["Orders"].update_many(
        {"$or": [{"part_request._id": request_id}, {"part_request.id": request_id}]}, {"$set": update})


def edit(id: ObjectId, new_data, *, unless_canceled: bool = False):
    # delivery_failures is append-only through push_delivery_failure; a whole-order save
    # built from an older read must never write back (and erase) a newer attempt.
    new_data = {k: v for k, v in new_data.items() if k != "delivery_failures"}
    # unless_canceled: a save built from an older read must not bring a canceled order back.
    query = {"_id": id, "status": live_order_status_filter()} if unless_canceled else {"_id": id}
    return database.db["Orders"].find_one_and_update(
        query,
        {"$set": new_data},
        return_document=True
    )


def push_delivery_failure(id: ObjectId, failure: dict, client_attempt_id: Optional[str] = None):
    """Appends one failed attempt atomically. With a client_attempt_id the filter skips
    orders that already hold it, so offline replays record once (returns None then)."""
    filters: Dict[str, Any] = {"_id": id}
    if client_attempt_id:
        filters["delivery_failures.client_attempt_id"] = {"$ne": client_attempt_id}
    return database.db["Orders"].find_one_and_update(
        filters,
        {"$push": {"delivery_failures": failure}},
        return_document=True,
    )


def mark_return_requested(id: ObjectId, failure_id: str):
    """The store asked the rider to bring the parcel back; the issue stays open."""
    return database.db["Orders"].find_one_and_update(
        {"_id": id, "delivery_failures": {"$elemMatch": {"id": failure_id, "resolution": None}}},
        {"$set": {"delivery_failures.$.return_requested": True}},
        return_document=True,
    )


def apply_update(id: ObjectId, set_: Optional[Dict[str, Any]] = None, unset: Optional[list] = None):
    """Targeted update (dotted keys allowed); unlike edit() it can also remove fields."""
    update: Dict[str, Any] = {}
    if set_:
        update["$set"] = set_
    if unset:
        update["$unset"] = {k: "" for k in unset}
    if not update:
        return find_one({"_id": id})
    return database.db["Orders"].find_one_and_update({"_id": id}, update, return_document=True)


def resolve_delivery_failure(id: ObjectId, failure_id: str, resolution: dict):
    """Marks one open failure resolved (positional update); None when it was already resolved."""
    return database.db["Orders"].find_one_and_update(
        {"_id": id, "delivery_failures": {"$elemMatch": {"id": failure_id, "resolution": None}}},
        {"$set": {"delivery_failures.$.resolution": resolution}},
        return_document=True,
    )


def aggregate(pipeline: list):
    return list(database.db["Orders"].aggregate(pipeline))


def edit_if_status(id: ObjectId, allowed: list, set_: Dict[str, Any]):
    """Saves only while the order is still in one of the allowed statuses; None when someone got there first."""
    set_ = {k: v for k, v in set_.items() if k != "delivery_failures"}  # append-only, see edit
    return database.db["Orders"].find_one_and_update(
        {"_id": id, "status": {"$in": allowed}}, {"$set": set_}, return_document=True)


def cancel_if_status(id: ObjectId, allowed: list, set_: Dict[str, Any]):
    """Cancels only while the order is still in one of the allowed statuses; None when someone got there first."""
    return edit_if_status(id, allowed, set_)


def cancel_if_status_unassigned(id: ObjectId, allowed: list, set_: Dict[str, Any]):
    """Like cancel_if_status, and only while no rider is assigned; None when someone got there first."""
    set_ = {k: v for k, v in set_.items() if k != "delivery_failures"}
    return database.db["Orders"].find_one_and_update(
        {"_id": id, "status": {"$in": allowed}, "delivery_assignment": None}, {"$set": set_}, return_document=True)
