from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from app.config import database
from app.schemas.CallCenterManagementList import CallCenterManagementList
from app.schemas.Groups import GroupSchema


def _hydrate_doc(callcenter_data: Dict[str, Any]) -> CallCenterManagementList:
    doc = dict(callcenter_data)
    if "groups" in doc and doc["groups"]:
        group_ids = [
            ObjectId(group_id)
            for group_id in doc["groups"]
            if isinstance(group_id, str) and ObjectId.is_valid(group_id)
        ]

        if group_ids:
            group_info = list(database.db["groups"].find({"_id": {"$in": group_ids}}))

            group_dict = {}
            for group in group_info:
                group_obj = GroupSchema(**group).toJson()
                group_id = str(group["_id"])
                group_dict[group_id] = group_obj

            group_objects = []
            for group_id in doc["groups"]:
                if isinstance(group_id, str) and group_id in group_dict:
                    group_objects.append(group_dict[group_id])
                else:
                    group_objects.append(group_id)

            doc["groups"] = group_objects

    return CallCenterManagementList(**doc)


def insert(payload: Dict[str, Any]) -> CallCenterManagementList:
    try:
        doc = {
            **payload,
            "active": payload.get("active", True),
            "created_at": payload.get("created_at") or datetime.now(ZoneInfo("UTC")),
        }
        inserted_id = database.db["CallCenterManagementList"].insert_one(doc).inserted_id

        call_center_data = database.db["CallCenterManagementList"].find_one({"_id": inserted_id})

        return _hydrate_doc(call_center_data)
    except PyMongoError:
        raise PyMongoError("Error while inserting call center management list")


def find(filters: Dict[str, Any]) -> List[CallCenterManagementList]:
    try:
        callcenters_data = list(
            database.db["CallCenterManagementList"].aggregate([
                {
                    "$match": filters
                },
                {
                    "$addFields": {
                        "groups": {
                            "$map": {
                                "input": {"$ifNull": ["$groups", []]},
                                "as": "group",
                                "in": {
                                    "$convert": {
                                        "input": "$$group",
                                        "to": "objectId",
                                        "onError": None,
                                        "onNull": None,
                                    }
                                },
                            }
                        }
                    }
                },
                {
                    "$lookup": {
                        "from": "groups",
                        "localField": "groups",
                        "foreignField": "_id",
                        "as": "groupObjects"
                    }
                },
                {
                    "$addFields": {
                        "groups": "$groupObjects"
                    }
                },
            ])
        )

        call_center_management_lists: List[CallCenterManagementList] = []

        for callcenter_management_list_data in callcenters_data:
            call_center_management_lists.append(
                CallCenterManagementList(**callcenter_management_list_data))

        return call_center_management_lists
    except PyMongoError:
        raise PyMongoError("Error while finding call center management list")


def find_by_id(list_id: str) -> Optional[CallCenterManagementList]:
    try:
        callcenter_data = database.db["CallCenterManagementList"].find_one(
            {"_id": ObjectId(list_id)})

        if not callcenter_data:
            return None

        return _hydrate_doc(callcenter_data)
    except PyMongoError:
        raise PyMongoError("Error while fetching call center management list")


def update(list_id: str, update_fields: Dict[str, Any]) -> Optional[CallCenterManagementList]:
    try:
        updated_data = database.db["CallCenterManagementList"].find_one_and_update(
            {"_id": ObjectId(list_id), "active": {"$ne": False}},
            {"$set": update_fields},
            return_document=ReturnDocument.AFTER,
        )
        if not updated_data:
            return None
        return _hydrate_doc(updated_data)
    except PyMongoError:
        raise PyMongoError("Error while updating call center management list")


def soft_delete(list_id: str) -> Optional[CallCenterManagementList]:
    try:
        deleted_data = database.db["CallCenterManagementList"].find_one_and_update(
            {"_id": ObjectId(list_id), "active": {"$ne": False}},
            {"$set": {"active": False}},
            return_document=ReturnDocument.AFTER,
        )
        if not deleted_data:
            return None
        return CallCenterManagementList(**deleted_data)
    except PyMongoError:
        raise PyMongoError("Error while deleting call center management list")
