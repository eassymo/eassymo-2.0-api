"""Close a notice's action once the thing it asks for can no longer be done.

Actions are normally closed by the event that settles them (an offer sent, an order confirmed). Some paths never
fire that event, so before an inbox is read its open actions are checked against the live state and the stale
ones get `resolved_at`. Only kinds with a rule here are checked; the rest stay with their events.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Set, Tuple

from bson import ObjectId
from bson.errors import InvalidId

from app.config import database
from app.repositories import NotificationRepository

logger = logging.getLogger(__name__)
db = database.db

# A quote ask (a reminder the buyer sent) stops asking this long after it was sent.
QUOTE_ASK_DAYS = 7

OPEN_REQUEST_STATUSES = {"Created", "Pending"}
DEAD_ORDER_STATUSES = ["CANCELED", "IN_PERSON_CANCELED"]
DONE_FOLIO_STATUSES = {"confirmed", "closed", "canceled"}
AWAITING_APPROVAL = {"Pending_Approval", "Workshop_Approval_Pending"}
DRAFT_OFFER = "Pending_Changes"
DECLINED_STATUSES = ["No_Inventory", "Rejected"]


@dataclass
class DecisionState:
    """What the rules need to know, keyed by the ids inside the decision keys."""
    requests: Dict[str, dict] = field(default_factory=dict)
    quoted: Set[Tuple[str, str]] = field(default_factory=set)         # (request id, group) with a sent offer
    declined: Set[Tuple[str, str]] = field(default_factory=set)       # (request id, group) that said no stock / no
    ordered_requests: Set[str] = field(default_factory=set)           # requests with an order that is not canceled
    orders: Dict[str, dict] = field(default_factory=dict)
    folios: Dict[str, dict] = field(default_factory=dict)
    offers: Dict[str, dict] = field(default_factory=dict)
    commissioner_invites: Dict[str, dict] = field(default_factory=dict)


def _parse(key: str) -> Tuple[str, List[str]]:
    parts = (key or "").split(":")
    if parts[0] == "request" and len(parts) == 4 and parts[2] == "quote":
        return "quote", [parts[1], parts[3]]
    if parts[0] == "request" and len(parts) == 3 and parts[2] == "choose":
        return "choose", [parts[1]]
    if parts[0] == "order" and len(parts) == 3 and parts[2] == "confirm":
        return "confirm", [parts[1]]
    if parts[0] == "folio" and len(parts) == 3 and parts[2] == "open":
        return "folio", [parts[1]]
    if parts[0] == "offer" and len(parts) == 3 and parts[2] == "approve":
        return "approve", [parts[1]]
    if parts[0] == "offer" and len(parts) == 3 and parts[2] == "workshop_approve":
        return "workshop_approve", [parts[1]]
    if parts[0] == "commissioner_invite" and len(parts) == 2 and parts[1]:
        return "commissioner_invite", [parts[1]]
    return "", []


def is_settled(key: str, state: DecisionState, now: datetime, asked_at: Optional[datetime] = None) -> bool:
    kind, ids = _parse(key)
    if kind == "quote":
        rid, group = ids
        request = state.requests.get(rid)
        if request is None or request.get("status") not in OPEN_REQUEST_STATUSES:
            return True
        if (rid, group) in state.quoted or (rid, group) in state.declined or rid in state.ordered_requests:
            return True
        return asked_at is not None and now - asked_at >= timedelta(days=QUOTE_ASK_DAYS)
    if kind == "choose":
        rid = ids[0]
        request = state.requests.get(rid)
        return request is None or request.get("status") not in OPEN_REQUEST_STATUSES or rid in state.ordered_requests
    if kind == "confirm":
        order = state.orders.get(ids[0])
        return order is None or order.get("status") != "WAITING_FOR_CONFIRMATION"
    if kind == "folio":
        folio = state.folios.get(ids[0])
        return folio is None or folio.get("status") in DONE_FOLIO_STATUSES
    if kind == "approve":
        offer = state.offers.get(ids[0])
        return offer is None or offer.get("status") not in AWAITING_APPROVAL
    if kind == "workshop_approve":
        offer = state.offers.get(ids[0])
        return offer is None or offer.get("status") != "Workshop_Approval_Pending"
    if kind == "commissioner_invite":
        invite = state.commissioner_invites.get(ids[0])
        return invite is None or invite.get("status") != "PENDING"
    return False


def _object_ids(ids: Iterable[str]) -> List[ObjectId]:
    out = []
    for raw in ids:
        try:
            out.append(ObjectId(raw))
        except (InvalidId, TypeError):
            continue
    return out


def _by_id(collection: str, ids: Set[str]) -> Dict[str, dict]:
    oids = _object_ids(ids)
    if not oids:
        return {}
    return {str(doc["_id"]): {"status": doc.get("status")}
            for doc in db[collection].find({"_id": {"$in": oids}}, {"status": 1})}


def load_state(keys: Iterable[str]) -> DecisionState:
    """One batched read per collection for every id the keys mention."""
    request_ids: Set[str] = set()
    quote_pairs: Set[Tuple[str, str]] = set()
    order_ids: Set[str] = set()
    folio_ids: Set[str] = set()
    offer_ids: Set[str] = set()
    commissioner_invite_ids: Set[str] = set()
    for key in keys:
        kind, ids = _parse(key)
        if kind == "quote":
            request_ids.add(ids[0])
            quote_pairs.add((ids[0], ids[1]))
        elif kind == "choose":
            request_ids.add(ids[0])
        elif kind == "confirm":
            order_ids.add(ids[0])
        elif kind == "folio":
            folio_ids.add(ids[0])
        elif kind in ("approve", "workshop_approve"):
            offer_ids.add(ids[0])
        elif kind == "commissioner_invite":
            commissioner_invite_ids.add(ids[0])

    request_ids = {rid for rid in request_ids if _object_ids([rid])}
    state = DecisionState(requests=_by_id("PartRequests", request_ids))

    if quote_pairs:
        quote_requests = sorted({rid for rid, _ in quote_pairs})
        quote_groups = sorted({group for _, group in quote_pairs})
        for doc in db["Offers"].find(
            {"request_id": {"$in": quote_requests}, "group_id": {"$in": quote_groups}, "status": {"$ne": DRAFT_OFFER}},
            {"request_id": 1, "group_id": 1},
        ):
            state.quoted.add((str(doc.get("request_id")), str(doc.get("group_id"))))
        for doc in db["RequestStatusByGroup"].find(
            {"request_id": {"$in": quote_requests}, "group_id": {"$in": quote_groups}, "status": {"$in": DECLINED_STATUSES}},
            {"request_id": 1, "group_id": 1},
        ):
            state.declined.add((str(doc.get("request_id")), str(doc.get("group_id"))))

    if request_ids:
        rids = sorted(request_ids)
        for doc in db["Orders"].find(
            {"$or": [{"offer.request_id": {"$in": rids}}, {"part_request._id": {"$in": rids}}],
             "status": {"$nin": DEAD_ORDER_STATUSES}},
            {"offer.request_id": 1, "part_request._id": 1},
        ):
            for rid in ((doc.get("offer") or {}).get("request_id"), (doc.get("part_request") or {}).get("_id")):
                if rid and str(rid) in request_ids:
                    state.ordered_requests.add(str(rid))

    if order_ids:
        state.orders = _by_id("Orders", order_ids)
    if folio_ids:
        state.folios = _by_id("MostradorFolios", folio_ids)
    if offer_ids:
        state.offers = _by_id("Offers", offer_ids)
    if commissioner_invite_ids:
        state.commissioner_invites = _by_id("CommissionerInvites", commissioner_invite_ids)
    return state


def _asked_at(doc: dict) -> Optional[datetime]:
    """When the notice was sent: its id carries the time."""
    try:
        return ObjectId(doc["_id"]).generation_time
    except (InvalidId, TypeError, KeyError):
        return None


def _inbox():
    return db[NotificationRepository.COLLECTION]


def settle_stale(owner: str, owner_group: str, *, now: Optional[datetime] = None) -> int:
    """Close the stale actions in one inbox. Never raises: a failed check leaves the inbox as it was."""
    now = now or datetime.now(timezone.utc)
    try:
        inbox = _inbox()
        open_docs = list(inbox.find(
            {"owner": owner, "ownerGroup": owner_group, "decision_key": {"$ne": None}, "resolved_at": None},
            {"decision_key": 1},
        ))
        if not open_docs:
            return 0
        state = load_state([doc["decision_key"] for doc in open_docs])
        stale = [doc["_id"] for doc in open_docs
                 if is_settled(doc["decision_key"], state, now, asked_at=_asked_at(doc))]
        if not stale:
            return 0
        result = inbox.update_many(
            {"_id": {"$in": stale}, "resolved_at": None},
            {"$set": {"resolved_at": int(now.timestamp() * 1000), "updatedAt": now}},
        )
        return result.modified_count
    except Exception:
        logger.exception("decision check failed for %s / %s", owner, owner_group)
        return 0
