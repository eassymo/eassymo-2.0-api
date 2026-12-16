from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from app.config import database

db = database.db["callcenterRequestStatus"]


def upsert(
    callcenter_id: str,
    group_id: str,
    request_id: str,
    status_value: str,
    user_uid: Optional[str] = None,
) -> Dict[str, Any]:
    try:
        now = datetime.now(ZoneInfo("UTC"))
        return db.find_one_and_update(
            {
                "callcenter_id": str(callcenter_id),
                "group_id": str(group_id),
                "request_id": str(request_id),
            },
            {
                "$set": {
                    "status": str(status_value),
                    "user_uid": user_uid,
                    "updatedAt": now,
                },
                "$setOnInsert": {
                    "callcenter_id": str(callcenter_id),
                    "group_id": str(group_id),
                    "request_id": str(request_id),
                    "createdAt": now,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as e:
        raise PyMongoError(f"Error upserting callcenter request status: {e}")


def find_many(filters: Dict[str, Any]) -> List[Dict[str, Any]]:
    try:
        return list(db.find(filters))
    except PyMongoError as e:
        raise PyMongoError(f"Error finding callcenter request statuses: {e}")


def find_one(callcenter_id: str, group_id: str, request_id: str) -> Optional[Dict[str, Any]]:
    try:
        return db.find_one(
            {
                "callcenter_id": str(callcenter_id),
                "group_id": str(group_id),
                "request_id": str(request_id),
            }
        )
    except PyMongoError as e:
        raise PyMongoError(f"Error finding callcenter request status: {e}")


def find_by_id(status_id: str) -> Optional[Dict[str, Any]]:
    try:
        if not ObjectId.is_valid(str(status_id)):
            return None
        return db.find_one({"_id": ObjectId(str(status_id))})
    except PyMongoError as e:
        raise PyMongoError(f"Error finding callcenter request status by id: {e}")


def delete_by_id(status_id: str) -> bool:
    try:
        if not ObjectId.is_valid(str(status_id)):
            return False
        result = db.delete_one({"_id": ObjectId(str(status_id))})
        return result.deleted_count == 1
    except PyMongoError as e:
        raise PyMongoError(f"Error deleting callcenter request status: {e}")


def delete_by_key(callcenter_id: str, group_id: str, request_id: str) -> bool:
    try:
        result = db.delete_one(
            {
                "callcenter_id": str(callcenter_id),
                "group_id": str(group_id),
                "request_id": str(request_id),
            }
        )
        return result.deleted_count == 1
    except PyMongoError as e:
        raise PyMongoError(f"Error deleting callcenter request status by key: {e}")
