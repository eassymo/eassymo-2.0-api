"""Garage list: one row per car with its pending parts, last activity and section."""
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional

from bson import ObjectId
from pymongo.errors import PyMongoError
from fastapi import HTTPException

from app.repositories import GarageRequestsRepository, GroupCarRepository
from app.schemas.GroupVehicle import iso_utc_z
from app.services.group_car_keys import plate_key

PAGE_SIZE = 30
STALE_DAYS = 180

PartState = Literal["waiting", "has_offers", "ordered", "delivered", "canceled", "closed"]

_DELIVERED = {"RECIEVED", "IN_PERSON_COMPLETED"}
_CANCELED = {"CANCELED", "IN_PERSON_CANCELED"}
logger = logging.getLogger(__name__)
_NOT_ALNUM = re.compile(r"[^A-Z0-9]")


def _enum_value(value):
    return getattr(value, "value", value)


def _has_id(group) -> bool:
    return isinstance(group, dict) and bool(str(group.get("_id") or group.get("id") or "").strip())


def counted_offers(request: dict, offers: list) -> int:
    """Offers the buyer sees on a part: same rule as the dashboard's offers_amount (PartRequestService
    __count_offers_for_grouped_dashboard): Created, Workshop_Approval_Pending, and Pending_Approval only when the
    request has a commissioner_group or the offer was posted by a call center."""
    has_commissioner = bool(str(request.get("commissioner_group") or "").strip())
    n = 0
    for offer in offers:
        status = _enum_value(offer.get("status"))
        if status in ("Created", "Workshop_Approval_Pending"):
            n += 1
        elif status == "Pending_Approval" and (has_commissioner or _has_id(offer.get("call_center_that_posted_offer"))):
            n += 1
    return n


def part_state(request: dict, offers: list, order: Optional[dict]) -> PartState:
    """State of one part for the buyer (design section 10)."""
    status = _enum_value(request.get("status"))
    order_status = _enum_value(order.get("status")) if order else None
    if order_status in _DELIVERED:
        return "delivered"
    if status in ("No_Inventory", "Rejected") or request.get("isActive") is False:
        return "closed"
    if status == "Offer_selected":
        return "canceled" if order_status in _CANCELED else "ordered"
    return "has_offers" if counted_offers(request, offers) else "waiting"


def is_pending(state: str, order: Optional[dict]) -> bool:
    """Waiting, with offers, or ordered and not yet received or canceled."""
    if state in ("waiting", "has_offers"):
        return True
    if state == "ordered":
        return _enum_value(order.get("status")) not in (_DELIVERED | _CANCELED) if order else True
    return False


def _utc(value) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _object_time(doc: dict) -> Optional[datetime]:
    oid = doc.get("_id")
    return oid.generation_time if isinstance(oid, ObjectId) else None


def _request_time(request: dict) -> Optional[datetime]:
    return _utc(request.get("createdAt")) or _object_time(request)


def _car_time(car: dict) -> Optional[datetime]:
    return _utc(car.get("createdAt")) or _object_time(car)


def _part_name(request: dict) -> str:
    part = request.get("part") or {}
    return (part.get("tipoParteDescripcion") or part.get("name") or "Pieza").strip() or "Pieza"


def _key(raw) -> str:
    return _NOT_ALNUM.sub("", str(raw or "").upper())


def matches_query(car: dict, q: str) -> bool:
    """Plate or VIN prefix ignoring case, dashes and spaces, or every word of the query inside maker, model or version."""
    key = _key(q)
    if key:
        plate = car.get("plateKey") or _key(car.get("licensePlate"))
        vin = car.get("vinKey") or _key(car.get("vin"))
        if plate.startswith(key) or vin.startswith(key):
            return True
    words = [w.lower() for w in q.split()]
    if not words:
        return False
    text = " ".join(str(car.get(f) or "") for f in ("maker", "model", "subModel")).lower()
    return all(w in text for w in words)


def _cover_url(car: dict) -> Optional[str]:
    cover = car.get("coverPhotoId")
    if not cover:
        return None
    for photo in car.get("photos") or []:
        if photo.get("id") == cover and not photo.get("removedAt"):
            return photo.get("url")
    return None


def _vin_tail(car: dict) -> Optional[str]:
    vin = car.get("vinKey") or _key(car.get("vin"))
    return vin[-6:] if vin else None


def _offset(cursor: Optional[str]) -> int:
    try:
        return max(int(cursor), 0) if cursor else 0
    except (TypeError, ValueError):
        return 0


def _group_by(rows: list, key) -> dict:
    grouped: dict = {}
    for row in rows:
        grouped.setdefault(key(row), []).append(row)
    return grouped


def _order_request_id(order: dict) -> Optional[str]:
    part_request = order.get("part_request") or {}
    raw = part_request.get("_id") or part_request.get("id")
    return str(raw) if raw else None


def _summarize(car: dict, requests: list, offers_by_req: dict, order_by_req: dict) -> dict:
    """Pending counts, last finished part and last activity of one car."""
    counts = {"waiting": 0, "withOffers": 0, "offers": 0, "inTransit": 0, "inTransitPart": None}
    last_done = None
    last_done_at = None
    transit_at = None
    activity = []
    for req in requests:
        rid = str(req["_id"])
        offers = offers_by_req.get(rid, [])
        order = order_by_req.get(rid)
        state = part_state(req, offers, order)
        times = [_request_time(req)] + [_utc(o.get("createdAt")) for o in offers]
        if order:
            times.append(_utc(order.get("updated_at")) or _utc(order.get("created_at")))
        times = [t for t in times if t]
        activity.extend(times)
        at = max(times) if times else None
        if is_pending(state, order):
            if state == "waiting":
                counts["waiting"] += 1
            elif state == "has_offers":
                counts["withOffers"] += 1
                counts["offers"] += counted_offers(req, offers)
            else:
                counts["inTransit"] += 1
                if counts["inTransitPart"] is None or (at and (transit_at is None or at > transit_at)):
                    counts["inTransitPart"], transit_at = _part_name(req), at
        elif state in ("delivered", "canceled", "closed"):
            if last_done is None or (at and (last_done_at is None or at > last_done_at)):
                last_done, last_done_at = {"part": _part_name(req), "state": state}, at
    activity = [t for t in activity if t] or [_car_time(car)]  # a car with no requests dates from its creation
    activity = [t for t in activity if t]
    return {"pending": counts, "lastDone": last_done, "lastActivityAt": max(activity) if activity else None}


def list(group_id: str, q: Optional[str] = None, cursor: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """One page of the shop's garage. Fixed number of queries: cars, requests, offers, orders."""
    now = now or datetime.now(timezone.utc)
    q = (q or "").strip()
    try:
        cars = GroupCarRepository.find_for_garage(group_id, include_hidden=bool(q))
        if q:
            cars = [c for c in cars if matches_query(c, q)]
        ids = [str(c["_id"]) for c in cars]
        requests = GarageRequestsRepository.requests_for_vehicles(group_id, ids) if ids else []
        request_ids = [str(r["_id"]) for r in requests]
        offers = GarageRequestsRepository.offers_for_requests(request_ids) if request_ids else []
        orders = GarageRequestsRepository.orders_for_requests(request_ids) if request_ids else []
    except PyMongoError:
        logger.exception("Garage list failed for group %s", group_id)
        raise HTTPException(status_code=500, detail={"code": "garage_list_failed"})

    requests_by_car = _group_by(requests, lambda r: str(r.get("vehicleId")))
    offers_by_req = _group_by(offers, lambda o: str(o.get("request_id")))
    order_by_req = _newest_order_by_request(orders)

    cutoff = now - timedelta(days=STALE_DAYS)
    rows: List[dict] = []
    stale_count = 0
    for car in cars:
        cid = str(car["_id"])
        hidden = car.get("active") is False
        summary = _summarize(car, requests_by_car.get(cid, []), offers_by_req, order_by_req)
        last_request_at = max((t for t in (_request_time(r) for r in requests_by_car.get(cid, [])) if t), default=None)
        stale = not hidden and (last_request_at or _car_time(car) or now) < cutoff
        stale_count += stale
        pending = summary["pending"]
        has_pending = bool(pending["waiting"] or pending["withOffers"] or pending["inTransit"])
        rows.append({
            "_id": cid,
            "maker": car.get("maker"),
            "model": car.get("model"),
            "year": car.get("year"),
            "subModel": car.get("subModel"),
            "engine": car.get("engine"),
            "licensePlate": car.get("licensePlate"),
            "vinTail": _vin_tail(car),
            "coverUrl": _cover_url(car),
            "hidden": hidden,
            "pending": pending,
            "lastDone": summary["lastDone"],
            "_at": summary["lastActivityAt"],
            "section": "pending" if has_pending and not hidden else "idle",
            "stale": stale,
        })

    epoch = datetime.min.replace(tzinfo=timezone.utc)
    rows.sort(key=lambda r: r["_at"] or epoch, reverse=True)
    rows.sort(key=lambda r: r["section"] != "pending")
    start = _offset(cursor)
    page = rows[start:start + PAGE_SIZE]
    for row in page:
        at = row.pop("_at")
        row["lastActivityAt"] = iso_utc_z(at) if at else None
    next_cursor = str(start + PAGE_SIZE) if start + PAGE_SIZE < len(rows) else None
    return {"items": page, "nextCursor": next_cursor, "staleCount": stale_count, "staleSince": iso_utc_z(cutoff)}


HISTORY_PAGE = 20


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Vehicle not found")


def _label(car: dict) -> str:
    return " ".join(str(car.get(k)) for k in ("maker", "model", "year") if car.get(k))


def _quantity(request: dict) -> int:
    try:
        return max(int((request.get("part") or {}).get("amount") or 1), 1)
    except (TypeError, ValueError):
        return 1


def _newest_order_by_request(orders: list) -> dict:
    out: dict = {}
    for order in sorted(orders, key=lambda o: _utc(o.get("updated_at")) or _utc(o.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc)):
        rid = _order_request_id(order)
        if rid:
            out[rid] = order  # newest order of the part wins
    return out


def _line_total(order: dict, request: dict) -> Optional[float]:
    """Offer unit price at order time x the part's quantity (ruling R8)."""
    price = (order.get("offer") or {}).get("price")
    if not isinstance(price, (int, float)) or isinstance(price, bool):
        return None
    return round(price * _quantity(request), 2)


def _car_json(car: dict) -> dict:
    """The car as the client reads it: id as string, every datetime as ISO UTC with Z, no removed photos."""
    out = {k: v for k, v in car.items() if k != "photos"}
    out["_id"] = str(car["_id"])
    for field, value in out.items():
        if isinstance(value, datetime):
            out[field] = iso_utc_z(value)
    out["createdAt"] = out.get("createdAt") or (iso_utc_z(_car_time(car)) if _car_time(car) else None)
    out["photos"] = _visible_photos(car)
    return out


def _visible_photos(car: dict) -> list:
    photos = []
    for photo in car.get("photos") or []:
        if photo.get("removedAt"):
            continue
        photo = dict(photo)
        for field in ("takenAt", "removedAt"):
            if isinstance(photo.get(field), datetime):
                photo[field] = iso_utc_z(photo[field])
        photos.append(photo)
    return photos


def _plate_conflict(group_id: str, car: dict) -> Optional[dict]:
    """The car that kept this plate (visible or hidden); only looked up for cars the backfill flagged."""
    if not car.get("plateConflict"):
        return None
    key = car.get("plateKey") or plate_key(car.get("licensePlate"))
    if not key:
        return None
    other = GroupCarRepository.find_by_plate_key(group_id, key, str(car["_id"]))
    return {"vehicleId": str(other["_id"]), "label": _label(other)} if other else None


def detail(group_id: str, vehicle_id: str) -> dict:
    """Car page data. Fixed number of queries: car, requests, offers, orders, the request count and one plate lookup."""
    try:
        car = GroupCarRepository.find_in_group(group_id, vehicle_id)
        if car is None:
            raise _not_found()
        cid = str(car["_id"])
        requests = GarageRequestsRepository.requests_for_vehicles(group_id, [cid])
        request_ids = [str(r["_id"]) for r in requests]
        offers = GarageRequestsRepository.offers_for_requests(request_ids) if request_ids else []
        orders = GarageRequestsRepository.orders_for_requests(request_ids) if request_ids else []
        conflict = _plate_conflict(group_id, car)
        locked = GarageRequestsRepository.count_for_vehicle(cid) > 0  # same rule as the PATCH identity lock
    except PyMongoError:
        logger.exception("Garage detail failed for group %s", group_id)
        raise HTTPException(status_code=500, detail={"code": "garage_detail_failed"})

    offers_by_req = _group_by(offers, lambda o: str(o.get("request_id")))
    order_by_req = _newest_order_by_request(orders)
    ordered, spent = 0, 0.0
    in_transit = None
    with_offers_part = None
    with_offers_request_id = None
    in_transit_order_id = None
    transit_at = None
    counts = {"pending": 0, "waiting": 0, "withOffers": 0, "offers": 0}
    for req in requests:
        rid = str(req["_id"])
        order = order_by_req.get(rid)
        state = part_state(req, offers_by_req.get(rid, []), order)
        if order and state in ("ordered", "delivered"):
            ordered += 1
            spent += _line_total(order, req) or 0
        if not is_pending(state, order):
            continue
        counts["pending"] += 1
        if state == "waiting":
            counts["waiting"] += 1
        elif state == "has_offers":
            counts["withOffers"] += 1
            counts["offers"] += counted_offers(req, offers_by_req.get(rid, []))
            with_offers_part = _part_name(req)
            with_offers_request_id = rid
        else:
            at = _utc(order.get("updated_at")) if order else None
            if in_transit is None or (at and (transit_at is None or at > transit_at)):
                in_transit, transit_at = _part_name(req), at
                in_transit_order_id = str(order["_id"]) if order and order.get("_id") else None
    first = min((t for t in (_request_time(r) for r in requests) if t), default=None)
    return {
        "car": _car_json(car),
        "photos": _visible_photos(car),
        "coverPhotoId": car.get("coverPhotoId") if _cover_url(car) else None,
        "identityLocked": locked,
        "summary": {**counts, "withOffersPart": with_offers_part if counts["withOffers"] == 1 else None,
                    "withOffersRequestId": with_offers_request_id if counts["withOffers"] == 1 else None,
                    "inTransitPart": in_transit, "inTransitOrderId": in_transit_order_id,
                    "total": len(requests), "ordered": ordered,
                    "spent": round(spent, 2), "firstRequestAt": iso_utc_z(first) if first else None},
        "openParts": counts["waiting"] + counts["withOffers"],
        "plateConflictWith": conflict,
    }


def _history_item(req: dict, offers: list, order: Optional[dict]) -> dict:
    state = part_state(req, offers, order)
    shown = [o for o in offers if counted_offers(req, [o])]
    prices = [o["price"] for o in shown if isinstance(o.get("price"), (int, float)) and not isinstance(o.get("price"), bool)]
    order_json = None
    if order and state in ("ordered", "delivered", "canceled"):
        store = (order.get("offer_group") or {}).get("name") or ((order.get("offer") or {}).get("group_info") or {}).get("name")
        order_json = {
            "orderId": str(order["_id"]) if order.get("_id") is not None else None,
            "store": store,
            "price": _line_total(order, req),
            "status": _enum_value(order.get("status")),
        }
    created = _request_time(req)
    return {
        "requestId": str(req["_id"]),
        "part": _part_name(req),
        "quantity": _quantity(req),
        "createdAt": iso_utc_z(created) if created else None,
        "state": state,
        "offersCount": len(shown),
        "lowestPrice": min(prices) if prices else None,
        "order": order_json,
        "notifiedStores": len(req.get("subscribedSellers") or []),
    }


def history(group_id: str, vehicle_id: str, cursor: Optional[str] = None) -> dict:
    """One page (20) of the car's parts, newest first. Fixed queries: car, requests, then offers and orders of the page."""
    try:
        car = GroupCarRepository.find_in_group(group_id, vehicle_id)
        if car is None:
            raise _not_found()
        requests = GarageRequestsRepository.requests_for_vehicles(group_id, [str(car["_id"])], with_sellers=True)
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        requests.sort(key=lambda r: (_request_time(r) or epoch, str(r["_id"])), reverse=True)
        start = _offset(cursor)
        page = requests[start:start + HISTORY_PAGE]
        page_ids = [str(r["_id"]) for r in page]
        offers = GarageRequestsRepository.offers_for_requests(page_ids) if page_ids else []
        orders = GarageRequestsRepository.orders_for_requests(page_ids) if page_ids else []
    except PyMongoError:
        logger.exception("Garage history failed for group %s", group_id)
        raise HTTPException(status_code=500, detail={"code": "garage_history_failed"})

    offers_by_req = _group_by(offers, lambda o: str(o.get("request_id")))
    order_by_req = _newest_order_by_request(orders)
    items = [_history_item(r, offers_by_req.get(str(r["_id"]), []), order_by_req.get(str(r["_id"]))) for r in page]
    next_cursor = str(start + HISTORY_PAGE) if start + HISTORY_PAGE < len(requests) else None
    return {"items": items, "nextCursor": next_cursor, "total": len(requests)}
