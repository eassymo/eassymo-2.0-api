from app.config import database
from bson import ObjectId
from pymongo import ReturnDocument
from typing import Any, Dict, List, Optional

COLLECTION = "MostradorFolios"


def _col():
    return database.db[COLLECTION]


def insert(folio: dict):
    return _col().insert_one(folio)


def find_by_id(id: str) -> Optional[dict]:
    try:
        return _col().find_one({"_id": ObjectId(id)})
    except Exception:
        return None


def find_by_folio_code(folio_code: str) -> Optional[dict]:
    return _col().find_one({"folio_code": folio_code})


def find_by_share_token(share_token: str) -> Optional[dict]:
    return _col().find_one({"share_token": share_token})


def find_by_sibling_uid(sibling_uid: str) -> List[dict]:
    if not sibling_uid:
        return []
    return list(
        _col().find(
            {"sibling_uid": sibling_uid, "status": {"$ne": "canceled"}}
        ).sort("created_at", 1)
    )


def find_by_clarify_message_sid(message_sid: str) -> Optional[dict]:
    if not message_sid:
        return None
    return _col().find_one(
        {
            "whatsapp_pending_questions.asked_message_sid": message_sid,
            "status": "draft",
        }
    )


def find_drafts_with_open_questions(
    *,
    origin_group_id: str,
    creator_uid: Optional[str] = None,
    limit: int = 10,
) -> List[dict]:
    query: Dict[str, Any] = {
        "source": "whatsapp",
        "status": "draft",
        "origin_group_id": origin_group_id,
        "whatsapp_pending_questions": {"$elemMatch": {"status": "open"}},
        # A quote already shown to the customer is no longer the bot's to edit.
        "customer_ready": {"$ne": True},
        "customer.user_uid": {"$in": [None, ""]},
        "customer.group_id": {"$in": [None, ""]},
    }
    if creator_uid:
        query["creator_user"] = creator_uid
    return list(_col().find(query).sort("updated_at", -1).limit(limit))


def find_by_tube_token(tube_token: str) -> Optional[dict]:
    return _col().find_one({"participant_shops.tube_token": tube_token})


def find(filters: Dict[str, Any], skip: int = 0, limit: int = 0):
    """limit=0 means no limit. _id breaks updated_at ties so pages don't overlap."""
    cursor = _col().find(filters).sort([("updated_at", -1), ("_id", -1)])
    if skip:
        cursor = cursor.skip(skip)
    if limit:
        cursor = cursor.limit(limit)
    return cursor


def find_by_customer_phone(phone: str, limit: int = 25) -> List[dict]:
    """Folios shared with a guest/customer phone (E.164 or local variants)."""
    filters = {
        "customer.phone": phone,
        "status": {"$ne": "canceled"},
        "share_token": {"$exists": True, "$ne": None},
    }
    return list(_col().find(filters).sort("updated_at", -1).limit(limit))


def find_orphans(group_id: str, limit: int = 20):
    """POS folios owned by the seller with no linked Eassymo buyer business."""
    filters = {
        "origin_group_id": group_id,
        "status": {"$ne": "canceled"},
        "$and": [
            {
                "$or": [
                    {"customer": None},
                    {"customer": {"$exists": False}},
                    {
                        "$and": [
                            {"$or": [
                                {"customer.group_id": None},
                                {"customer.group_id": {"$exists": False}},
                            ]},
                            {"$or": [
                                {"part_request_ids": {"$exists": False}},
                                {"part_request_ids": []},
                                {"part_request_ids": None},
                            ]},
                        ]
                    },
                ],
            },
        ],
    }
    return _col().find(filters).sort("updated_at", -1).limit(limit)


def edit(id: str, new_data: dict) -> Optional[dict]:
    return _col().find_one_and_update(
        {"_id": ObjectId(id)},
        {"$set": new_data},
        return_document=ReturnDocument.AFTER,
    )


def set_pieces(id: str, pieces: List[dict], updated_at) -> Optional[dict]:
    return _col().find_one_and_update(
        {"_id": ObjectId(id)},
        {"$set": {"pieces": pieces, "updated_at": updated_at}},
        return_document=ReturnDocument.AFTER,
    )


def set_piece_options(id: str, piece_id: str, options: List[dict], status: str, updated_at) -> Optional[dict]:
    """Targeted update of a single piece's options to avoid clobbering concurrent shops."""
    return _col().find_one_and_update(
        {"_id": ObjectId(id), "pieces.piece_id": piece_id},
        {"$set": {
            "pieces.$.options": options,
            "pieces.$.status": status,
            "updated_at": updated_at,
        }},
        return_document=ReturnDocument.AFTER,
    )


def set_piece_order(id: str, piece_id: str, order: Optional[dict], updated_at) -> Optional[dict]:
    return _col().find_one_and_update(
        {"_id": ObjectId(id), "pieces.piece_id": piece_id},
        {"$set": {
            "pieces.$.order": order,
            "updated_at": updated_at,
        }},
        return_document=ReturnDocument.AFTER,
    )


def set_piece_order_fields(id: str, match: Dict[str, Any], fields: Dict[str, Any], updated_at) -> Optional[dict]:
    """
    Set fields on the order embed of the one piece that matches (e.g. {"piece_id": x} or
    {"order.order_doc_id": y}), leaving every other piece untouched. None when no piece matches.
    """
    sets = {f"pieces.$[p].order.{key}": value for key, value in fields.items()}
    sets["updated_at"] = updated_at
    return _col().find_one_and_update(
        {"_id": ObjectId(id), "pieces": {"$elemMatch": match}},
        {"$set": sets},
        array_filters=[{f"p.{key}": value for key, value in match.items()}],
        return_document=ReturnDocument.AFTER,
    )


def mark_piece_order_canceled(id: str, order_id: str, at, updated_at) -> Optional[dict]:
    """Flag the piece order that points at this Order doc as canceled, keeping the rest of the embed."""
    return set_piece_order_fields(
        id, {"order.order_doc_id": order_id}, {"status": "cancelada", "canceled_at": at}, updated_at)


def set_piece_orders(
    id: str,
    orders: Dict[str, dict],
    *,
    expected_updated_at,
    attempt_id: str,
    customer: Optional[dict],
    now,
) -> Optional[dict]:
    """Order several pieces in one write; None when the folio changed or the attempt already landed."""
    sets: Dict[str, Any] = {"updated_at": now}
    array_filters = []
    for i, (piece_id, order) in enumerate(orders.items()):
        sets[f"pieces.$[p{i}].order"] = order
        array_filters.append({f"p{i}.piece_id": piece_id})
    if customer is not None:
        sets["customer"] = customer
    return _col().find_one_and_update(
        {
            "_id": ObjectId(id),
            "updated_at": expected_updated_at,
            "order_attempts": {"$ne": attempt_id},
        },
        {
            "$set": sets,
            "$push": {"order_attempts": {"$each": [attempt_id], "$slice": -20}},
        },
        array_filters=array_filters,
        return_document=ReturnDocument.AFTER,
    )


def move_origin_store(
    id: str,
    *,
    from_group_id: str,
    to_group_id: str,
    to_group_name: str,
    now,
) -> Optional[dict]:
    """Move a draft to another store, carrying its captured prices; None when it changed."""
    return _col().find_one_and_update(
        {
            "_id": ObjectId(id),
            "origin_group_id": from_group_id,
            "status": "draft",
            # A live order that lands after the service's check keeps the quote where it is; a canceled one does not.
            "pieces": {"$not": {"$elemMatch": {"order": {"$ne": None}, "order.status": {"$ne": "cancelada"}}}},
            # Part requests out to the network keep the quote where it is (missing, null and empty all pass).
            "part_request_ids.0": {"$exists": False},
        },
        {
            "$set": {
                "origin_group_id": to_group_id,
                "updated_at": now,
                "pieces.$[].options.$[o].source_shop_id": to_group_id,
                "pieces.$[].options.$[o].source_shop_name": to_group_name,
            }
        },
        array_filters=[{"o.source_shop_id": from_group_id}],
        return_document=ReturnDocument.AFTER,
    )


def push_activity_log(id: str, entry: dict, updated_at) -> Optional[dict]:
    return _col().find_one_and_update(
        {"_id": ObjectId(id)},
        {"$push": {"activity_log": entry}, "$set": {"updated_at": updated_at}},
        return_document=ReturnDocument.AFTER,
    )


def mark_activity_entries_migrated(id: str, entry_ids: List[str], updated_at) -> Optional[dict]:
    if not entry_ids:
        return find_by_id(id)
    return _col().find_one_and_update(
        {"_id": ObjectId(id)},
        {
            "$set": {
                "activity_log.$[e].migrated": True,
                "updated_at": updated_at,
            }
        },
        array_filters=[{"e.id": {"$in": entry_ids}}],
        return_document=ReturnDocument.AFTER,
    )


def push_participant_shop(id: str, shop: dict, visible_piece_ids: Optional[List[str]], updated_at) -> Optional[dict]:
    update: Dict[str, Any] = {
        "$push": {"participant_shops": shop},
        "$set": {"updated_at": updated_at},
    }
    return _col().find_one_and_update(
        {"_id": ObjectId(id)},
        update,
        return_document=ReturnDocument.AFTER,
    )
