from app.config import database
from app.repositories.ConversationRepository import unread_messages_expr
from bson import ObjectId
from typing import List, Tuple


def insert(chat_payload):
    return database.db["Chats"].insert_one(chat_payload)

def insert_missing_for_requests(requests: List[Tuple[str, str]]) -> int:
    """Create an empty chat for each (request_id, group_id) that has none: one read, one insert_many."""
    if not requests:
        return 0
    ids = [request_id for request_id, _ in requests]
    existing = {doc["requestId"] for doc in database.db["Chats"].find(
        {"requestId": {"$in": ids}}, {"requestId": 1})}
    docs = [
        {"requestId": request_id, "messages": [], "groupId": group_id}
        for request_id, group_id in requests
        if request_id not in existing
    ]
    if docs:
        database.db["Chats"].insert_many(docs, ordered=True)
    return len(docs)


def delete_by_request_ids(ids: List[str]) -> None:
    """Roll back chats made for a batch that failed before anyone was notified."""
    if ids:
        database.db["Chats"].delete_many({"requestId": {"$in": list(ids)}})


def find(filters):
    return database.db["Chats"].find(filters)

def find_by_id(id: ObjectId):
    return database.db["Chats"].find_one({"_id": id})


def find_by_request_id(request_id: str):
    aggregation = [
        {
            "$match": {"requestId": request_id}
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_id": {"$toObjectId": "$groupId"}},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {"$eq": ["$_id", "$$group_id"]}
                        }
                    }
                ],
                "as": "group_info"
            }
        },
        {
            "$unwind": {
                "path": "$group_info",
                "preserveNullAndEmptyArrays": True
            }
        }
    ]
    return database.db["Chats"].aggregate(aggregation)


def find_by_order_id(order_id: str):
    aggregation = [
        {
            "$match": {"orderId": order_id}
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_id": {"$toObjectId": "$groupId"}},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {"$eq": ["$_id", "$$group_id"]}
                        }
                    }
                ],
                "as": "group_info"
            }
        },
        {
            "$unwind": {
                "path": "$group_info",
                "preserveNullAndEmptyArrays": True
            }
        }
    ]
    return database.db["Chats"].aggregate(aggregation)


def find_by_request_ids(ids: list):
    return database.db["Chats"].find(
        {"requestId": {"$in": ids}},
        {"requestId": 1, "messages": 1, "groupId": 1},
    )

def find_by_order_ids(ids: list):
    return database.db["Chats"].find(
        {"orderId": {"$in": ids}},
        {"orderId": 1, "messages": 1, "groupId": 1},
    )

def unread_by_chat(ids: List[str], id_field: str, read_key: str, legacy_key: str) -> List[Tuple[str, int]]:
    """(entity id, unread message count) for each chat of the given requests/orders, in natural order."""
    if not ids:
        return []
    pipeline = [
        {"$match": {id_field: {"$in": list(ids)}}},
        {"$project": {id_field: 1, "unread": unread_messages_expr(read_key, legacy_key)}},
    ]
    return [(doc.get(id_field), doc["unread"]) for doc in database.db["Chats"].aggregate(pipeline)]


def update_chat(id: ObjectId, chat_payload: dict):
    return database.db["Chats"].update_one({"_id": id}, {"$set": {**chat_payload}})
