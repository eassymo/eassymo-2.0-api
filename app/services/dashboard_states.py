"""Inicio filter states: one place decides where a request sits, for the list filter and the chip counts."""
from typing import Any, Iterable, List, Optional

from app.schemas.Groups import GroupType
from app.schemas.Offer import OfferStatus
from app.schemas.PartRequest import PartRequestStatus

BUYER_STATES = ("offers", "waiting")
SELLER_STATES = ("unquoted", "approval", "sent", "unsent")


def states_for_role(role: int) -> tuple:
    if role == GroupType.PARTS_STORE.value:
        return BUYER_STATES
    if role == GroupType.CAR_SHOP.value:
        return SELLER_STATES
    return ()


def _field(obj: Any, name: str):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def offer_status_value(offer: Any) -> str:
    status = _field(offer, "status")
    return status.value if isinstance(status, OfferStatus) else str(status)


def _request_status_value(request: Any) -> str:
    status = _field(request, "status")
    return status.value if isinstance(status, PartRequestStatus) else str(status)


def _group_nested_has_id(group_nested) -> bool:
    """True if nested group/call_center object carries an id (from DB _id)."""
    if group_nested is None:
        return False
    if isinstance(group_nested, dict):
        oid = group_nested.get("_id") or group_nested.get("id")
        return bool(oid is not None and str(oid).strip())
    oid = getattr(group_nested, "id", None)
    if oid is not None:
        return bool(str(oid).strip())
    alt = getattr(group_nested, "_id", None)
    return bool(str(alt or "").strip())


def offer_posted_via_call_center(offer: Any) -> bool:
    return _group_nested_has_id(_field(offer, "call_center_that_posted_offer"))


def part_request_has_commissioner(request: Any) -> bool:
    raw = _field(request, "commissioner_group")
    if raw is None:
        return False
    return len(str(raw).strip()) > 0


def count_offers_for_dashboard(offers_for_request: Iterable[Any], request: Any) -> int:
    """
    Dashboard list badge for GET /partRequest/grouped counts:
    - Created,
    - Pending_Approval only when the request has a commissioner (unapproved
      call-center offers remain hidden from the buyer until approved to Created),
    - Workshop_Approval_Pending (awaiting workshop technical validation).
    """
    has_commissioner = part_request_has_commissioner(request)
    n = 0
    for offer in offers_for_request:
        sv = offer_status_value(offer)
        if sv == OfferStatus.created.value:
            n += 1
        elif sv == OfferStatus.workshop_approval_pending.value:
            n += 1
        elif sv == OfferStatus.pending_approval.value:
            if has_commissioner:
                n += 1
    return n


def dashboard_state(request: Any, my_offers: List[Any], role: int) -> Optional[str]:
    """Buyer: offers | waiting. Seller: approval | unsent | sent | unquoted, or None when only "sin stock" was answered.
    `my_offers` are all the offers on the request for a buyer, and this seller group's offers for a seller."""
    if role == GroupType.PARTS_STORE.value:
        return "offers" if count_offers_for_dashboard(my_offers, request) > 0 else "waiting"
    if role != GroupType.CAR_SHOP.value:
        return None
    statuses = [offer_status_value(o) for o in my_offers]
    if not statuses:
        return "unquoted"
    if (
        OfferStatus.pending_approval.value in statuses
        or OfferStatus.workshop_approval_pending.value in statuses
        or _request_status_value(request) == PartRequestStatus.PENDING.value
    ):
        return "approval"
    if OfferStatus.pending_changes.value in statuses:
        return "unsent"
    if any(s != OfferStatus.no_inventory.value for s in statuses):
        return "sent"
    return None
