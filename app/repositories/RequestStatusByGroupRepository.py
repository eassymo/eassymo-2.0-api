from app.config import database
from app.schemas.RequestStatusByGroup import RequestStatusByGroup
from pymongo.errors import PyMongoError
from pymongo import ReturnDocument
from bson import ObjectId
from typing import List

db = database.db["RequestStatusByGroup"]


def insert(payload: RequestStatusByGroup) -> RequestStatusByGroup:
    try:   
        insert_obj = payload.toJson()
        insert_obj.pop('_id')
    
        inserted_id = db.insert_one(insert_obj).inserted_id
        payload.id = str(inserted_id)
        return payload
    except PyMongoError as e:
        raise PyMongoError(f"Error while inserting request status by group: {str(e)}")


def find_by_id(id: str) -> RequestStatusByGroup | None:
    try:
        if not ObjectId.is_valid(str(id)):
            return None
        found_doc = db.find_one({"_id": ObjectId(str(id))})
        if found_doc is not None:
            return RequestStatusByGroup(**found_doc)
        return None
    except PyMongoError as e:
        raise PyMongoError(f"Error while finding request status by id={id}: {str(e)}")


def find_by_group_and_request_id(group_id: str, request_id: str) -> RequestStatusByGroup | None:
    try:
        found_doc = db.find_one({"group_id": group_id, "request_id": request_id})

        if found_doc != None:
            request_status = RequestStatusByGroup(**found_doc)
            return request_status

        return None
    except PyMongoError as e:
        raise PyMongoError(f"Error while finding request status by group_id={group_id} and request_id={request_id}: {str(e)}")


def find_by_request_id_and_groups(request_id: str, group_ids: List[str]) -> List[RequestStatusByGroup]:
    """The status docs of `group_ids` for one request, in one query. [] without querying when `group_ids` is empty."""
    if not group_ids:
        return []
    try:
        return [RequestStatusByGroup(**doc)
                for doc in db.find({"request_id": request_id, "group_id": {"$in": list(group_ids)}})]
    except PyMongoError as e:
        raise PyMongoError(f"Error while finding request statuses for request_id={request_id}: {str(e)}")


def update(id: str, payload: RequestStatusByGroup) -> RequestStatusByGroup | None:
    try:
        request_status_id = ObjectId(id)
        payload_json = payload.toJson()
        payload_json.pop("_id", None)

        updated_doc = db.find_one_and_update(
            {"_id": request_status_id},
            {"$set": payload_json},
            return_document=ReturnDocument.AFTER
        )

        if updated_doc is not None:
            return RequestStatusByGroup(**updated_doc)

        return None
    except PyMongoError as e:
        raise PyMongoError(f"Error while updating request status by group id={id}: {str(e)}")


def delete(id: str) -> bool:
    try:
        result = db.delete_one({"_id": ObjectId(id)})
        return result.deleted_count == 1
    except PyMongoError as e:
        raise PyMongoError(f"Error while deleting request status {id}")


def distinct_request_ids_for_group(group_id: str, request_ids) -> list:
    """Which of `request_ids` this seller group discarded in the cotizador (has a status doc for)."""
    ids = {str(rid) for rid in request_ids or []}
    if not ids:
        return []
    candidates = [*ids, *(ObjectId(rid) for rid in ids if ObjectId.is_valid(rid))]
    try:
        return db.distinct("request_id", {"group_id": group_id, "request_id": {"$in": candidates}})
    except PyMongoError as e:
        raise PyMongoError(f"Error while finding request statuses for group_id={group_id}: {str(e)}")
