"""The selling store backs out of an order that has not been delivered.

The order flips to CANCELED with one conditional update (so two members acting at once cannot both win),
and only then does the buyer's request reopen and the notices go out.
"""
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional, get_args

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import HTTPException

from app.repositories import GroupRepository as groupRepository
from app.repositories import OfferRepository as offerRepository
from app.repositories import OrderRepository as orderRepository
from app.repositories import PartRequestRepository as partRequestRepository
from app.repositories import RequestStatusByGroupRepository as requestStatusByGroupRepository
from app.schemas.Offer import OfferStatus
from app.schemas.Order import CancelReason, Order, OrderCancellation, OrderStatus, is_mostrador_order
from app.schemas.RequestStatusByGroup import RequestStatusByGroup
from app.services import MostradorFolioService, NotificationService, PickupCodeService, notification_fanout
from app.utils.display_text import display_name

logger = logging.getLogger(__name__)

SELLER_CANCELABLE = frozenset({
    OrderStatus.WAITING_FOR_CONFIRMATION,
    OrderStatus.CONFIRMED,
    OrderStatus.READY_TO_BE_DISPATCHED,
    OrderStatus.WAITING_FOR_COLLECTION,
    OrderStatus.WAITING_FOR_CUSTOMER_PICKUP,
    OrderStatus.DISPATCHED,
})
MOSTRADOR_CANCELABLE = frozenset({
    OrderStatus.IN_PERSON_PENDING,
    OrderStatus.IN_PERSON_READY_FOR_PICKUP,
})
NOTE_MAX = 200
ALREADY_DELIVERED = "Esta orden ya se entregó."
CHANGED_MEANWHILE = "La orden cambió mientras la cancelabas. Revisa su estado."


def _user_in_group(uid: Optional[str], group_id: Optional[str]) -> bool:
    return PickupCodeService._user_in_group(uid, group_id)


def _alert(name: str, oid: Any, **kwargs) -> None:
    try:
        getattr(notification_fanout, name)(**kwargs)
    except Exception as exc:
        logger.warning("cancel alert %s failed for order %s: %s", name, oid, type(exc).__name__)


def _validate(reason: str, note: Optional[str]) -> Optional[str]:
    if reason not in get_args(CancelReason):
        raise HTTPException(status_code=422, detail="Motivo no válido.")
    clean = (note or "").strip()
    if len(clean) > NOTE_MAX:
        raise HTTPException(status_code=422, detail=f"La nota no puede pasar de {NOTE_MAX} caracteres.")
    return clean or None


def _mark_group_without_stock(group_id: str, request_id: str) -> None:
    existing = requestStatusByGroupRepository.find_by_group_and_request_id(group_id, request_id)
    if existing is not None:
        existing.status = OfferStatus.no_inventory
        requestStatusByGroupRepository.update(existing.id, existing)
    else:
        requestStatusByGroupRepository.insert(
            RequestStatusByGroup(group_id=group_id, request_id=request_id, status=OfferStatus.no_inventory))


def _reflect_on_folio(doc: Dict[str, Any], oid: ObjectId, at: datetime) -> None:
    """Mark the folio piece canceled (idempotent) and re-project the folio to its buyer when it is assigned."""
    folio_id = doc.get("mostrador_folio_id")
    if not folio_id:
        logger.warning("counter order %s has no folio id; its piece was not marked", oid)
        return
    try:
        MostradorFolioService.mark_piece_order_canceled(str(folio_id), str(oid), at)
    except InvalidId:
        logger.warning("counter order %s has a malformed folio id; its piece was not marked", oid)
        return
    try:
        MostradorFolioService.sync_assigned_folio(str(folio_id))
    except Exception as exc:
        logger.warning("folio sync failed after canceling order %s: %s", oid, type(exc).__name__)


def _delete_pickup_code(oid: ObjectId) -> None:
    """A canceled counter order can no longer be picked up; a cleanup failure never fails the cancel."""
    try:
        PickupCodeService.delete_code(str(oid))
    except Exception as exc:
        logger.warning("pickup code cleanup failed for order %s: %s", oid, type(exc).__name__)


def _cancel_mostrador(oid: ObjectId, doc: Dict[str, Any], order: Order, status: str,
                      cancellation: OrderCancellation) -> Dict[str, Any]:
    """A counter order is canceled in place: its folio piece is marked, and nothing reopens or notifies."""
    order.change_status(OrderStatus.IN_PERSON_CANCELED.name)
    order_json = order.toJson()
    updated = orderRepository.cancel_if_status(oid, [status], {
        "status": order_json["status"],
        "status_history": order_json["status_history"],
        "updated_at": order_json["updated_at"],
        "cancellation": cancellation.model_dump(),
    })
    if updated is None:
        raise HTTPException(status_code=409, detail=CHANGED_MEANWHILE)
    # the piece first: if marking it fails, a retry still finds the order canceled and repairs the folio
    try:
        _reflect_on_folio(doc, oid, cancellation.at)
    finally:
        _delete_pickup_code(oid)
    return Order(**updated).toJson()


def cancel_by_seller(order_id: str, uid: str, reason: str, note: Optional[str]) -> Dict[str, Any]:
    clean_note = _validate(reason, note)
    try:
        oid = ObjectId(order_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Order not found")
    docs = list(orderRepository.find_by_id(oid))
    if not docs:
        raise HTTPException(status_code=404, detail="Order not found")
    doc = docs[0]

    offer = doc.get("offer") or {}
    seller_group = str(offer.get("group_id") or "")
    if not _user_in_group(uid, seller_group):
        raise HTTPException(status_code=403, detail="Solo la tienda que vende puede cancelar esta orden.")

    status = doc.get("status")
    status = status.value if isinstance(status, OrderStatus) else status
    is_mostrador = is_mostrador_order(doc.get("origin"), doc.get("mostrador_folio_id"))
    if status == OrderStatus.IN_PERSON_CANCELED.value and is_mostrador:
        # a retry after a partial failure: make sure the folio piece says canceled and the code is gone
        try:
            _reflect_on_folio(doc, oid, (doc.get("cancellation") or {}).get("at") or datetime.now(timezone.utc))
        finally:
            _delete_pickup_code(oid)
    if status in (OrderStatus.CANCELED.value, OrderStatus.IN_PERSON_CANCELED.value):
        raise HTTPException(status_code=409, detail="Esta orden ya fue cancelada.")
    cancelable = MOSTRADOR_CANCELABLE if is_mostrador else SELLER_CANCELABLE
    if status not in {s.value for s in cancelable}:
        raise HTTPException(status_code=409, detail=ALREADY_DELIVERED)

    cancellation = OrderCancellation(by="seller", group_id=seller_group, user_id=uid, reason=reason,
                                     note=clean_note, at=datetime.now(timezone.utc))
    order = Order(**doc)
    if is_mostrador:
        return _cancel_mostrador(oid, doc, order, status, cancellation)
    order.change_status("CANCELED")
    order_json = order.toJson()
    request_id = str((doc.get("part_request") or {}).get("_id") or offer.get("request_id"))
    offer_group = groupRepository.find_by_id(seller_group) or {}
    last_cancellation = {
        "order_id": str(oid),
        "store_group_id": seller_group,
        "store_name": display_name(offer_group.get("name")),
        "reason": reason,
        "note": clean_note,
        "at": cancellation.at,
    }
    # Only the status we just read may be canceled: if a teammate moved it meanwhile, we lose and change nothing.
    updated = orderRepository.cancel_if_status(oid, [status], {
        "status": order_json["status"],
        "status_history": order_json["status_history"],
        "updated_at": order_json["updated_at"],
        "cancellation": cancellation.model_dump(),
        # the order carries a snapshot of its request; the buyer's Comprando reads the cancel from it
        "part_request.last_cancellation": last_cancellation,
        "part_request.isActive": True,
    })
    if updated is None:
        raise HTTPException(status_code=409, detail=CHANGED_MEANWHILE)

    offer_id = offer.get("_id")
    offerRepository.edit_offer(str(offer_id), {"status": OfferStatus.no_inventory.value})
    _mark_group_without_stock(seller_group, request_id)

    partRequestRepository.edit_part_request(request_id, {
        "status": "Created",
        "isActive": True,
        "last_cancellation": last_cancellation,
    })
    PickupCodeService.delete_code(str(oid))

    result = Order(**updated).toJson()
    if doc.get("delivery_assignment"):
        # the rider's copy keeps the assignment; a dispatched order is already on the road, so the part goes back
        _alert("fanout_delivery_canceled", oid, order={**result, "delivery_assignment": doc["delivery_assignment"]},
               left_store=status == OrderStatus.DISPATCHED.value)
    try:
        NotificationService.resolve_decisions(f"order:{oid}:confirm")
    except Exception as exc:
        logger.warning("resolve decisions failed for order %s: %s", oid, type(exc).__name__)
    remaining = len(list(offerRepository.find(
        {"request_id": request_id, "status": {"$in": [OfferStatus.created.value, OfferStatus.pending_approval.value]}})))
    _alert("fanout_order_canceled", oid, order=result, remaining_offers=remaining)
    return result
