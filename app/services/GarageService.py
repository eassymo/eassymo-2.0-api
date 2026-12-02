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
    """One page of the shop's garage. Fixed number of queries: cars, request stats, requests, offers, orders."""
    now = now or datetime.now(timezone.utc)
    q = (q or "").strip()
    try:
        cars = GroupCarRepository.find_for_garage(group_id, include_hidden=bool(q))
        if q:
            cars = [c for c in cars if matches_query(c, q)]
        ids = [str(c["_id"]) for c in cars]
        stats = GarageRequestsRepository.stats_by_vehicle(ids) if ids else {}
        requests = GarageRequestsRepository.requests_for_vehicles(group_id, ids) if ids else []
        request_ids = [str(r["_id"]) for r in requests]
        offers = GarageRequestsRepository.offers_for_requests(request_ids) if request_ids else []
        orders = GarageRequestsRepository.orders_for_requests(request_ids) if request_ids else []
    except PyMongoError:
        logger.exception("Garage list failed for group %s", group_id)
        raise HTTPException(status_code=500, detail={"code": "garage_list_failed"})

    requests_by_car = _group_by(requests, lambda r: str(r.get("vehicleId")))
    offers_by_req = _group_by(offers, lambda o: str(o.get("request_id")))
    order_by_req: dict = {}
    for order in sorted(orders, key=lambda o: _utc(o.get("updated_at")) or _utc(o.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc)):
        rid = _order_request_id(order)
        if rid:
            order_by_req[rid] = order  # newest order of the part wins

    cutoff = now - timedelta(days=STALE_DAYS)
    rows: List[dict] = []
    stale_count = 0
    for car in cars:
        cid = str(car["_id"])
        hidden = car.get("active") is False
        summary = _summarize(car, requests_by_car.get(cid, []), offers_by_req, order_by_req)
        last_request = (stats.get(cid) or {}).get("lastCreatedAt")
        last_request_at = _utc(last_request) or (_object_time({"_id": stats[cid].get("lastId")}) if cid in stats else None)
        if not hidden and (last_request_at or _car_time(car) or now) < cutoff:
            stale_count += 1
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
