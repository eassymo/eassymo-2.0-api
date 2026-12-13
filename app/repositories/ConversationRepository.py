"""Read-only queries behind the messages inbox."""
from typing import Any, Dict, Iterable, List

from bson import ObjectId

from app.config import database

_REQUEST_PROJECTION = {
    "creatorGroup": 1,
    "subscribedSellers": 1,
    "subscribedFollowers": 1,
    "status": 1,
    "isActive": 1,
    "createdAt": 1,
    "part.tipoParteDescripcion": 1,
    "vehicleInformation.maker": 1,
    "vehicleInformation.model": 1,
    "vehicleInformation.year": 1,
}

_ORDER_PROJECTION = {
    "order_id": 1,
    "group": 1,
    "offer.group_id": 1,
    "status": 1,
    "offer_group._id": 1,
    "offer_group.name": 1,
    "request_group._id": 1,
    "request_group.name": 1,
}


def request_docs_for_group(group_id: str) -> List[dict]:
    gid = str(group_id)
    return list(
        database.db["PartRequests"].find(
            {"$or": [
                {"creatorGroup": gid},
                {"subscribedSellers": gid},
                {"subscribedFollowers": gid},
            ]},
            _REQUEST_PROJECTION,
        )
    )


def order_docs_for_group(group_id: str) -> List[dict]:
    gid = str(group_id)
    return list(
        database.db["Orders"].find(
            {"$or": [{"group": gid}, {"offer.group_id": gid}]},
            _ORDER_PROJECTION,
        )
    )


def request_ids_for_group(group_id: str) -> List[str]:
    gid = str(group_id)
    return [
        str(doc["_id"])
        for doc in database.db["PartRequests"].find(
            {"$or": [
                {"creatorGroup": gid},
                {"subscribedSellers": gid},
                {"subscribedFollowers": gid},
            ]},
            {"_id": 1},
        )
    ]


def order_ids_for_group(group_id: str) -> List[str]:
    gid = str(group_id)
    return [
        str(doc["_id"])
        for doc in database.db["Orders"].find(
            {"$or": [{"group": gid}, {"offer.group_id": gid}]},
            {"_id": 1},
        )
    ]


def unread_messages_expr(read_key: str, legacy_key: str) -> Dict[str, Any]:
    """Number of messages in `$messages` the user has not read: neither `read_key` nor the legacy key is true."""
    def not_true(key: str) -> Dict[str, Any]:
        return {"$ne": [
            {"$getField": {"field": {"$literal": key}, "input": {"$ifNull": ["$$m.usersThatRead", {}]}}},
            True,
        ]}

    return {"$size": {"$filter": {
        "input": {"$ifNull": ["$messages", []]},
        "as": "m",
        "cond": {"$and": [not_true(read_key), not_true(legacy_key)]},
    }}}


def count_unread_chats(request_ids: List[str], order_ids: List[str], read_key: str, legacy_key: str) -> int:
    """Chats with at least one unread message. A chat with a requestId is judged by its request only."""
    rids = [str(r) for r in request_ids]
    oids = [str(o) for o in order_ids]
    if not rids and not oids:
        return 0
    pipeline = [
        {"$match": {"$or": [
            {"requestId": {"$in": rids}},
            {"requestId": {"$in": [None, ""]}, "orderId": {"$in": oids}},
        ]}},
        {"$project": {"unread": unread_messages_expr(read_key, legacy_key)}},
        {"$match": {"unread": {"$gt": 0}}},
        {"$count": "n"},
    ]
    rows = list(database.db["Chats"].aggregate(pipeline))
    return rows[0]["n"] if rows else 0


def chats_for(request_ids: Iterable[str], order_ids: Iterable[str]) -> List[dict]:
    rids = [str(r) for r in request_ids]
    oids = [str(o) for o in order_ids]
    if not rids and not oids:
        return []
    return list(
        database.db["Chats"].find(
            {"$or": [{"requestId": {"$in": rids}}, {"orderId": {"$in": oids}}]},
            {"requestId": 1, "orderId": 1, "messages": 1},
        )
    )


def group_names(ids: Iterable[str]) -> Dict[str, str]:
    oids = []
    for value in ids:
        try:
            oids.append(ObjectId(str(value)))
        except Exception:
            continue
    if not oids:
        return {}
    return {
        str(doc["_id"]): doc.get("name") or ""
        for doc in database.db["groups"].find({"_id": {"$in": oids}}, {"name": 1})
    }
