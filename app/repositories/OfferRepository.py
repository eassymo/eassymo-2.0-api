from app.config import database
from app.schemas.Offer import Offer
from typing import List, Dict, Any, Optional
from bson import ObjectId
from datetime import datetime
from pymongo import ReturnDocument, ASCENDING, DESCENDING
from app.schemas.Offer import OfferStatus


def insert(payload: Dict[str, Any]):
    return database.db["Offers"].insert_one(payload)


def find(filters, projection={}):
    return database.db["Offers"].find(filters, projection)


def find_by_request_id_and_group(
    request_id: str,
    group_ids: List[str],
    is_callcenter=False,
    callcenter_id: Optional[str] = None,
):

    filters: Dict[str, Any] = {
        "request_id": request_id
    }

    cc_id = str(callcenter_id).strip() if callcenter_id else ""
    if cc_id:
        filters["call_center_that_posted_offer._id"] = cc_id
        clean_group_ids = [
            str(g).strip()
            for g in (group_ids or [])
            if g is not None and str(g).strip()
        ]
        if clean_group_ids and set(clean_group_ids) != {cc_id}:
            filters["group_id"] = {"$in": clean_group_ids}
    elif group_ids is not None and len(group_ids) > 0:
        if is_callcenter is True:
            cc_key = str(group_ids[0]).strip()
            filters["$or"] = [
                {"call_center_that_posted_offer._id": cc_key},
                {"group_id": cc_key},
            ]
        else:
            filters["group_id"] = {"$in": group_ids}

    return database.db["Offers"].aggregate([
        {
            "$match": filters
        },
        {
            "$lookup": {
                "from": "Users",
                "localField": "user_uid",
                "foreignField": "uid",
                "as": "user_info"
            }
        },
        {
            "$unwind": {
                "path": "$user_info",
                "preserveNullAndEmptyArrays": True
            }
        },
        {
            "$project": {
                "_id": 1,
                "request_id": 1,
                "user_uid": 1,
                "group_id": 1,
                "brand": 1,
                "guarantee": 1,
                "price": 1,
                "unit_of_measure": 1,
                "to_be_delivered_time": 1,
                "code": 1,
                "location": 1,
                "photos": 1,
                "internalComments": 1,
                "publicComments": 1,
                "status": 1,
                "type": 1,
                "user_info.uid": 1,
                "user_info.name": 1,
                "createdAt": 1,
                "call_center_that_posted_offer": 1,
                "call_center_user_that_posted_offer": 1,
                "commissioner_price": 1,
                "before_change": 1,
            }
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_id": {"$toObjectId": "$group_id"}},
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
    ])


def find_by_request_ids(request_ids, group_id, additional_filters: None | Dict[str, any] = None):
    filters = {
        "request_id": {"$in": request_ids}
    }

    if additional_filters != None:
        filters = {**filters, **additional_filters}

    if group_id is not None and len(group_id) > 0:
        filters["group_id"] = group_id

    return database.db["Offers"].find(filters).sort("_id", DESCENDING)


def find_state_offers(request_ids, group_id=None):
    """Just what the dashboard state reads from each offer; one group's offers when `group_id` is given."""
    if not request_ids:
        return []
    filters = {"request_id": {"$in": list(request_ids)}}
    if group_id:
        filters["group_id"] = group_id
    return list(database.db["Offers"].find(
        filters, {"request_id": 1, "status": 1, "call_center_that_posted_offer": 1}))


def distinct_request_ids_for_group(group_id: str, request_ids):
    """Which of `request_ids` this seller group has answered (any offer status, "sin stock" included)."""
    if not request_ids:
        return []
    return database.db["Offers"].distinct("request_id", {"group_id": group_id, "request_id": {"$in": list(request_ids)}})


def build_filter(propName):
    return database.db["Offers"].distinct(propName)


def edit_offer(offer_uid: str, offer_data: dict):
    offer_id = ObjectId(offer_uid)

    return database.db["Offers"].find_one_and_update({"_id": offer_id}, {"$set": offer_data}, return_document=ReturnDocument.AFTER)


def edit_offer_from(offer_uid: str, offer_data: dict):
    """Apply the edit and return the offer as it was before it (None when it is gone), so the caller sees the status
    it moved from without a race: of two concurrent sends, only one finds the draft."""
    return database.db["Offers"].find_one_and_update(
        {"_id": ObjectId(offer_uid)}, {"$set": offer_data}, return_document=ReturnDocument.BEFORE)


def claim_status(offer_id: str, from_status: str, to_status: str) -> bool:
    """Move the offer to `to_status` only if it is still `from_status`; False when someone moved or removed it first."""
    return database.db["Offers"].find_one_and_update(
        {"_id": ObjectId(offer_id), "status": from_status}, {"$set": {"status": to_status}}) is not None


def delete_if_status(offer_id: str, status: str) -> bool:
    """Remove the offer only if it still has `status` (a teammate or the buyer may have moved it meanwhile)."""
    return database.db["Offers"].delete_one({"_id": ObjectId(offer_id), "status": status}).deleted_count == 1


def insert_with_id(doc: dict) -> None:
    database.db["Offers"].insert_one(doc)


def find_offer_by_id(offer_uid: str):
    offer_id = ObjectId(offer_uid)
    return database.db["Offers"].find_one({"_id": offer_id})


def find_with_part_request(filters):
    return database.db["Offers"].aggregate([
        {"$match": filters},
        {
            "$lookup": {
                "from": "PartRequests",
                "let": {"request_id": "$request_id"},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {
                                "$eq": [
                                    {"$toString": "$_id"},
                                    "$$request_id",
                                ]
                            }
                        }
                    },
                    {
                        "$project": {
                            "_id": 1,
                            "creatorGroup": 1,
                            "status": 1,
                            "part": 1,
                            "vehicleInformation": 1,
                            "createdAt": 1,
                        }
                    },
                ],
                "as": "part_request",
            }
        },
        {
            "$unwind": {
                "path": "$part_request",
                "preserveNullAndEmptyArrays": True,
            }
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_id": "$group_id"},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {
                                "$eq": [
                                    {"$toString": "$_id"},
                                    "$$group_id",
                                ]
                            }
                        }
                    },
                    {"$project": {"_id": 1, "name": 1, "type": 1, "city": 1, "state": 1}},
                ],
                "as": "group_info",
            }
        },
        {
            "$unwind": {
                "path": "$group_info",
                "preserveNullAndEmptyArrays": True,
            }
        },
        {"$sort": {"createdAt": -1}},
    ])


def find_by_ids_enriched(offer_ids: List[ObjectId]):
    if not offer_ids:
        return []
    return list(find_with_part_request({"_id": {"$in": offer_ids}}))


def get_ranked_offers(offer_ids: List[ObjectId], extra_status: Optional[List[Dict[str, Any]]] = None):

    status_list = [
        {"status": OfferStatus.created.value},
        {"status": OfferStatus.selected.value},
    ]

    if extra_status is not None:
        status_list.extend(extra_status)


    return database.db["Offers"].find(
        {
            "_id": {"$in": offer_ids},
            "$or": status_list
        }
    ).sort('price', ASCENDING)


def count(filters):
    return database.db["Offers"].count_documents(filters)


def live_offers_filter(request_id: str) -> Dict[str, Any]:
    """Offers still standing on a part: not rejected by the buyer, not withdrawn by the store."""
    return {"request_id": request_id,
            "status": {"$nin": [OfferStatus.rejected.value, OfferStatus.no_inventory.value]}}


def flag_before_change(request_id: str, at: datetime) -> int:
    """The buyer changed the part: every live offer on it was made before that change."""
    result = database.db["Offers"].update_many(
        live_offers_filter(request_id), {"$set": {"before_change": True, "before_change_at": at}})
    return result.modified_count


def confirm_current(offer_id: str, at: datetime) -> bool:
    """The store says its offer still stands after the buyer's change; False when the offer is gone."""
    result = database.db["Offers"].update_one(
        {"_id": ObjectId(offer_id)}, {"$set": {"before_change": False, "confirmed_current_at": at}})
    return result.matched_count == 1


def delete_many(filters: Dict[str, Any]):
    return database.db["Offers"].delete_many(filters)


def distinct(prop_name: str, filters):
    return database.db["Offers"].distinct(prop_name, filters)