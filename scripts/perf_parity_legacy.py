"""Frozen pre-change copies of functions the performance plan rewrote.

They are test and parity oracles (tests/ and scripts/check_perf_parity.py compare new output against them).
Never import this module from app/. Do not edit a copy to make a difference go away.
"""
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status
from pymongo.errors import PyMongoError

from app.repositories import ChatRepository as chatRepository
from app.repositories import ConversationRepository as repo
from app.repositories import GroupRepository as groupRepository
from app.repositories import OfferRepository as offerRepository
from app.repositories import PartRequestRepository as partRequestRepository
from app.repositories import RequestStatusByGroupRepository as requestStatusByGroupRepository
from app.schemas.Groups import GroupSchema
from app.schemas.Offer import OfferStatus
from app.schemas.PartRequest import PartRequest
from app.services import OfferService as _offer_service


def _find_existing_order_for_selection(request_id):
    # Resolved at call time so a test patching OfferService's helper patches the legacy copy too.
    return _offer_service._find_existing_order_for_selection(request_id)


def _status_value(status):
    return _offer_service._status_value(status)


def find_request_offers_by_groups_legacy(request_id: str):
    part_request_data = partRequestRepository.find_one_by_id(request_id)
    part_request = PartRequest(**part_request_data)
    # Selected sellers plus the buyer's followers, each store once.
    store_ids = dict.fromkeys([*(part_request.subscribedSellers or []), *(part_request.subscribedFollowers or [])])

    seller_dict = list(map(lambda seller_id: {
        "seller_id": seller_id,
        "has_offered": False,
        "no_stock": False,
        "rejected": False,
        "offer_summary": None,
    }, store_ids))

    active_order = _find_existing_order_for_selection(request_id)
    ordered_group = str((active_order or {}).get("offer", {}).get("group_id") or "")

    for seller in seller_dict:
        offers = list(offerRepository.find_by_request_id_and_group(
            request_id, [seller["seller_id"]]))

        # Offers the store withdrew (No_Inventory, e.g. it canceled the order) or that were rejected don't count.
        live = [o for o in offers if _status_value(o.get("status")) != "No_Inventory"]
        if live:
            seller["has_offered"] = True
            best = min(live, key=lambda o: o.get("price") if o.get("price") is not None else float("inf"))
            created = best.get("createdAt")
            seller["offer_summary"] = {
                "offer_id": str(best["_id"]) if best.get("_id") is not None else None,
                "price": best.get("price"),
                "created_at": created.isoformat() if hasattr(created, "isoformat") else (str(created) if created else ""),
                "ordered": bool(active_order) and str(seller["seller_id"]) == ordered_group,
                "order_id": str(active_order["_id"]) if active_order and str(seller["seller_id"]) == ordered_group else None,
            }
        elif offers:
            seller["no_stock"] = True  # every offer this store made was withdrawn (it canceled)

        request_status = requestStatusByGroupRepository.find_by_group_and_request_id(
            seller["seller_id"], request_id)

        if request_status is not None:
            if request_status.status == OfferStatus.no_inventory:
                seller["no_stock"] = True
            elif request_status.status == OfferStatus.rejected:
                seller["rejected"] = True

    have_offered = []
    have_not_offered = []
    no_stock = []
    rejected = []

    for seller in seller_dict:
        group_data = groupRepository.find_by_id(seller["seller_id"])
        if group_data is None:
            continue

        group_json = GroupSchema(**group_data).toJson()

        if seller["has_offered"]:
            have_offered.append({**group_json, "offer_summary": seller["offer_summary"]})
        elif not seller["no_stock"] and not seller["rejected"]:
            have_not_offered.append(group_json)

        if seller["no_stock"]:
            no_stock.append(group_json)
        if seller["rejected"]:
            rejected.append(group_json)

    return {
        "have_offered": have_offered,
        "have_not_offered": have_not_offered,
        "no_stock": no_stock,
        "rejected": rejected,
    }



# ---- Task 4: unread counts (frozen copies of ConversationService / ChatService before the server-side count) ----

OPEN_REQUEST_STATUSES = {"Created", "Pending"}
CLOSED_ORDER_STATUSES = {"RECIEVED", "CANCELED", "IN_PERSON_COMPLETED", "IN_PERSON_CANCELED"}


ORDER_STATUS_LABELS = {
    "WAITING_FOR_CONFIRMATION": "Por confirmar",
    "CONFIRMED": "Confirmada",
    "READY_TO_BE_DISPATCHED": "Lista para envío",
    "WAITING_FOR_CUSTOMER_PICKUP": "Lista para recoger",
    "WAITING_FOR_COLLECTION": "Lista para recoger",
    "IN_PERSON_READY_FOR_PICKUP": "Lista para recoger",
    "DISPATCHED": "En camino",
    "RECIEVED": "Entregada",
    "IN_PERSON_COMPLETED": "Entregada",
    "CANCELED": "Cancelada",
    "IN_PERSON_CANCELED": "Cancelada",
    "IN_PERSON_PENDING": "En mostrador",
}


ATTACHMENT_PREVIEW = {"image": "Foto", "video": "Video", "file": "Archivo", "link": "Enlace"}


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _sort_key(value: Optional[str]) -> float:
    """Parse ISO strings (with or without Z) to a timestamp; unknown dates sort last."""
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _request_context(request: dict) -> str:
    part = (request.get("part") or {}).get("tipoParteDescripcion")
    vehicle = request.get("vehicleInformation") or {}
    bits = [str(b) for b in (part, vehicle.get("maker"), vehicle.get("model"), vehicle.get("year")) if b]
    return "Solicitud · " + " ".join(bits) if bits else "Solicitud"


def _order_context(order: dict) -> str:
    label = ORDER_STATUS_LABELS.get(str(order.get("status") or ""), "")
    title = f"Orden #{order.get('order_id') or ''}".rstrip()
    return f"{title} · {label}" if label else title


def _request_is_open(request: dict) -> bool:
    return request.get("isActive", True) is not False and request.get("status") in OPEN_REQUEST_STATUSES


def _last_message(messages: List[dict], group_id: str) -> Optional[Dict[str, Any]]:
    if not messages:
        return None
    last = messages[-1]
    kind = str(last.get("type") or "text")
    text = (last.get("content") or "").strip() or ATTACHMENT_PREVIEW.get(kind, "Mensaje")
    return {
        "kind": kind,
        "text": text,
        "at": _iso(last.get("createdAt")),
        "from_me": str(last.get("groupId") or "") == str(group_id),
    }


def _unread_count(messages: List[dict], uid: str, group_id: str) -> int:
    key = _user_group_read_key(uid, group_id)
    return sum(1 for msg in messages if _message_is_unread_for_user(msg, key, group_id))


def _latest_other_group(messages: List[dict], group_id: str) -> Optional[Dict[str, str]]:
    for msg in reversed(messages):
        sender = str(msg.get("groupId") or "")
        if sender and sender != str(group_id):
            name = (msg.get("metaData") or {}).get("groupName") or ""
            return {"group_id": sender, "name": name}
    return None


def _build_items(group_id: str, uid: str) -> List[Dict[str, Any]]:
    gid = str(group_id)
    requests = {str(r["_id"]): r for r in repo.request_docs_for_group(gid)}
    orders = {str(o["_id"]): o for o in repo.order_docs_for_group(gid)}
    chats = repo.chats_for(requests.keys(), orders.keys())

    creator_ids = {str(r.get("creatorGroup")) for r in requests.values() if str(r.get("creatorGroup")) != gid}
    names = repo.group_names(creator_ids) if creator_ids else {}

    # Only chats that have messages: a request nobody has written on is not a conversation
    items: List[Dict[str, Any]] = []

    for chat in chats:
        messages = chat.get("messages") or []
        request_id = chat.get("requestId")
        order_id = chat.get("orderId")

        if request_id:
            request = requests.get(str(request_id))
            if not request or not messages:
                continue
            creator = str(request.get("creatorGroup") or "")
            if creator == gid:
                counterpart = _latest_other_group(messages, gid)
            else:
                counterpart = {"group_id": creator, "name": names.get(creator, "")}
            context = _request_context(request)
            if counterpart and not counterpart["name"]:
                counterpart = None
            items.append({
                "id": str(chat.get("_id")),
                "kind": "chat",
                "type": "request",
                "entity_id": str(request_id),
                "counterpart": counterpart,
                "context_title": context,
                "status": request.get("status"),
                "is_closed": not _request_is_open(request),
                "last_message": _last_message(messages, gid),
                "unread_count": _unread_count(messages, uid, gid),
                "activity_at": _iso(messages[-1].get("createdAt")),
            })
        elif order_id:
            order = orders.get(str(order_id))
            if not order or not messages:
                continue
            seller = str((order.get("offer") or {}).get("group_id") or "")
            other = order.get("request_group") if seller == gid else order.get("offer_group")
            other = other or {}
            items.append({
                "id": str(chat.get("_id")),
                "kind": "chat",
                "type": "order",
                "entity_id": str(order_id),
                "counterpart": {"group_id": str(other.get("_id") or ""), "name": other.get("name") or ""} if other.get("name") else None,
                "context_title": _order_context(order),
                "status": order.get("status"),
                "is_closed": str(order.get("status") or "") in CLOSED_ORDER_STATUSES,
                "last_message": _last_message(messages, gid),
                "unread_count": _unread_count(messages, uid, gid),
                "activity_at": _iso(messages[-1].get("createdAt")),
            })

    items.sort(key=lambda i: (i["unread_count"] > 0, _sort_key(i["activity_at"]), i["id"]), reverse=True)
    return items

def unread_summary_legacy(group_id: str, uid: str) -> Dict[str, int]:
    items = _build_items(group_id, uid)
    return {"unread_conversations": sum(1 for i in items if i["unread_count"] > 0)}


def _user_group_read_key(user_uid: str, group_id: Optional[str]) -> str:
    """Stable key for usersThatRead; group_id must be present (from header or chat)."""
    if not user_uid or not str(user_uid).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="user_uid is required to mark or count read messages",
        )
    if not group_id or not str(group_id).strip() or str(group_id).strip().lower() == "none":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="groupselected header is required for chat read state",
        )
    return f"{str(user_uid).strip()}-{str(group_id).strip()}"


def _legacy_none_group_read_key(group_id: str) -> str:
    return f"None-{str(group_id).strip()}"


def _message_is_unread_for_user(msg: Dict[str, Any], user_group_key: str, group_id: str) -> bool:
    users_that_read = msg.get("usersThatRead") or {}
    if users_that_read.get(user_group_key) is True:
        return False
    # Legacy rows written when GroupSelected header was missing on read-messages
    if users_that_read.get(_legacy_none_group_read_key(group_id)) is True:
        return False
    return True


def to_be_read_v2_legacy(ids: List[str], group_id: str, user_uid: str, type = 'request') -> dict:
    """Unread counts per request/order id; source of truth is usersThatRead, not isRead."""
    try:
        result = {id: 0 for id in ids}

        if type is None:
            type = 'request'
        
        chats = []
        if type == 'request':
            chats = list(chatRepository.find_by_request_ids(ids))

        if type == 'order':
            chats = list(chatRepository.find_by_order_ids(ids))

        id_field = "orderId" if type == "order" else "requestId"
        user_group_key = _user_group_read_key(user_uid, group_id)

        for chat in chats:
            request_id = chat.get(id_field)
            if request_id not in result:
                continue
            messages = chat.get("messages") or []

            result[request_id] = sum(
                1 for msg in messages
                if _message_is_unread_for_user(msg, user_group_key, group_id)
            )
        return result
    except PyMongoError as err:
        raise HTTPException(
            status_code=500, detail=f'Error while finding chat to be read messages {err}')


# --- Task 5: authz._compute before the group was read once and the catalog and roles were cached ---
def _active_catalog_keys_legacy() -> set:
    from app.authz.grant_keys import ALL_KEYS
    from app.repositories import GrantRepository

    active = GrantRepository.active_keys()
    if active or GrantRepository.find({}):
        return active
    return set(ALL_KEYS)


def _compute_legacy(uid: str, group_id: str) -> frozenset:
    from bson.errors import InvalidId

    from app.authz.legacy_roles import legacy_grants
    from app.dependencies import group_auth
    from app.repositories import RolesRepository
    from app.repositories import UserRolesRepository as userRolesRepository
    from app.services import authz

    try:
        if not group_auth.user_belongs_to_group(uid, group_id):
            return frozenset()
        active = _active_catalog_keys_legacy()
        is_owner = group_auth.is_group_owner(uid, group_id)
        rows = userRolesRepository.find({"user_uid": uid, "group": group_id, "active": True})
    except InvalidId:
        return frozenset()
    values = sorted({str(r.role) for r in rows})
    roles = [r for r in (RolesRepository.find_by_values(values) if values else []) if authz._is_active(r)]
    if any(r.get("all_grants") for r in roles):
        return frozenset(active)
    if is_owner:
        return authz._assignable_keys(active)
    granted = set()
    for role in roles:
        if "grants" in role:
            granted.update(role.get("grants") or [])
        else:
            granted.update(legacy_grants(role.get("value")) or [])
    return authz._assignable_keys(granted & active)


# ---- Task 6: dashboard window and group join (PartRequestRepository, before the index-friendly rewrite) ----

_SORT_AT_LEGACY = {"$convert": {"input": "$createdAt", "to": "date", "onError": None, "onNull": None}}


def created_since_legacy(cutoff: datetime) -> dict:
    """Match clause: createdAt (date or ISO text) at or after `cutoff`."""
    return {"$expr": {"$gte": [_SORT_AT_LEGACY, cutoff]}}


def find_grouped_legacy(filters, skip: int = 0, limit: int = 10):
    from app.config import database
    return database.db["PartRequests"].aggregate([
        {
            "$match": filters
        },
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_id": {"$toObjectId": "$creatorGroup"}},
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
        },
        # Some requests stored createdAt as ISO text: read both forms as a date so the order is true.
        {"$addFields": {"_sortAt": _SORT_AT_LEGACY}},
        {"$sort": {"_sortAt": -1, "_id": -1}},
        {
            "$skip": skip
        },
        {
            "$limit": limit
        },
        {"$project": {"_sortAt": 0}},
    ])


def find_unquoted_legacy(filters, excluded_ids, limit: int = 200):
    """Newest first, with the buyer's group as group_info (same lookup as find_grouped)."""
    from app.config import database
    return database.db["PartRequests"].aggregate([
        {"$match": partRequestRepository._unquoted_match(filters, excluded_ids)},
        {"$addFields": {"_sortAt": _SORT_AT_LEGACY}},
        {"$sort": {"_sortAt": -1, "_id": -1}},
        {"$limit": limit},
        {
            "$lookup": {
                "from": "groups",
                "let": {"group_id": {"$toObjectId": "$creatorGroup"}},
                "pipeline": [{"$match": {"$expr": {"$eq": ["$_id", "$$group_id"]}}}],
                "as": "group_info",
            }
        },
        {"$unwind": {"path": "$group_info", "preserveNullAndEmptyArrays": True}},
        {"$project": {"_sortAt": 0}},
    ])
