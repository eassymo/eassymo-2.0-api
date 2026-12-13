from app.config import database
from typing import Dict, Any, List, Optional
from pymongo import ReturnDocument

def find_one(filters: Dict[str, Any]):
    return database.db["Users"].find_one(filters)


def find(filters: Dict[str, Any], limit: Optional[int] = 30):
    return database.db["Users"].find(filters).limit(limit)

def find_all(filters: Dict[str, Any], projection: Optional[Dict[str, int]] = None) -> List[dict]:
    """Every match, unlike `find` (which caps at 30 by default)."""
    return list(database.db["Users"].find(filters, projection))


def find_by_phone(phone: str):
    return database.db["Users"].find_one({"phone": phone})


def find_by_uid(uid: str):
    return database.db["Users"].aggregate([
        {
            "$match": {"uid": uid}
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_ids": {"$ifNull": ["$groups", []]}},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {
                                "$in": [
                                    "$_id",
                                    {
                                        "$filter": {
                                            "input": {
                                                "$map": {
                                                    "input": "$$group_ids",
                                                    "as": "groupId",
                                                    "in": {
                                                        "$cond": [
                                                            {"$eq": [{"$type": "$$groupId"}, "objectId"]},
                                                            "$$groupId",
                                                            {
                                                                "$convert": {
                                                                    "input": "$$groupId",
                                                                    "to": "objectId",
                                                                    "onError": None,
                                                                    "onNull": None,
                                                                }
                                                            },
                                                        ]
                                                    },
                                                }
                                            },
                                            "as": "gid",
                                            "cond": {"$ne": ["$$gid", None]},
                                        }
                                    },
                                ]
                            }
                        }
                    }
                ],
                "as": "groups"
            }
        },
    ])


def insert_user(user):
    return database.db["Users"].insert_one(user)


def update_user(uid: str, user):
    return database.db["Users"].find_one_and_update({"uid": uid}, {"$set": user}, return_document=ReturnDocument.AFTER)


def add_user_group(uid: str, group_id):
    return database.db["Users"].update_one({"uid": uid}, {"$addToSet": {"groups": group_id}})
