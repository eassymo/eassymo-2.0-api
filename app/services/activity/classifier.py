"""Pure, deterministic, zero-DB classifiers for Actividad projection records.

Every function takes pre-loaded source dicts and returns plain `dict` documents matching
`ActivityRecord` (or `None` when no record applies). Bumping `CLASSIFIER_VERSION` in
`app/schemas/Activity.py` invalidates prior projections on the next full rebuild.
"""

from __future__ import annotations

import math
import statistics
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.schemas.Activity import CLASSIFIER_VERSION

_SENT_NOTIFICATION_TYPES = frozenset({
    "OFFER_CREATED",
    "WORKSHOP_PENDING_APPROVAL",
    "OFFER_APPROVAL_REQUEST",
})
_CANCELED_ORDER_STATUSES = frozenset({"CANCELED", "IN_PERSON_CANCELED"})
_COMPLETED_ORDER_STATUSES = frozenset({"RECIEVED", "IN_PERSON_COMPLETED"})
_WITHDRAWABLE_PREVIOUS_STATUSES = frozenset({
    "Created",
    "Selected",
    "Pending_Approval",
    "Workshop_Approval_Pending",
    "No_Inventory",
})
_BUYER_VISIBLE_STATUSES = frozenset({"Created", "Selected"})
_SENT_STATUSES = frozenset({
    "Created",
    "Selected",
    "Pending_Approval",
    "Workshop_Approval_Pending",
    "No_Inventory",
    "Rejected",
})


def _str_id(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"none", "null", "undefined"}:
        return ""
    return text


def _status_val(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value) or "").strip()


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            return None
        # Treat large numbers as epoch milliseconds
        sec = float(value) / 1000.0 if abs(float(value)) > 1e11 else float(value)
        return datetime.fromtimestamp(sec, tz=timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        # Date-only string ("YYYY-MM-DD") -> end of day UTC when used for delivery promises, or parsed cleanly
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            try:
                dt = datetime.fromisoformat(raw)
                return dt.replace(tzinfo=timezone.utc)
            except ValueError:
                return None
        text = raw.replace(" ", "T")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None


def _parse_promised_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, str):
        raw = value.strip()
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            try:
                dt = datetime.fromisoformat(raw)
                return dt.replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
            except ValueError:
                return None
    return _parse_dt(value)


def _setting(settings: Any, key: str, default: Any) -> Any:
    if settings is None:
        return default
    if isinstance(settings, dict):
        val = settings.get(key)
        return default if val is None else val
    val = getattr(settings, key, None)
    return default if val is None else val


def normalize_search_text(*parts: Any) -> str:
    """Lowercase, NFD accent-stripped single-spaced search string."""
    tokens: List[str] = []
    for part in parts:
        if part is None:
            continue
        text = str(part).strip()
        if not text:
            continue
        decomposed = unicodedata.normalize("NFD", text)
        stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
        collapsed = " ".join(stripped.lower().split())
        if collapsed:
            tokens.append(collapsed)
    return " ".join(tokens)


def _valid_price(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
    f = float(value)
    if not math.isfinite(f) or f <= 0.0:
        return None
    return f


def _has_valid_price(doc: Dict[str, Any]) -> bool:
    return _valid_price(doc.get("price")) is not None


def _is_rejected_callcenter_offer(offer_doc: Dict[str, Any]) -> bool:
    return _status_val(offer_doc.get("status")) == "Rejected" and bool(
        offer_doc.get("call_center_that_posted_offer")
    )


def _extract_part(request_doc: Dict[str, Any], category_names: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
    part_raw = request_doc.get("part")
    if not isinstance(part_raw, dict):
        part_raw = {}
    tipo_parte_id = _str_id(part_raw.get("tipoParteId")) or None
    name = str(part_raw.get("tipoParteDescripcion") or part_raw.get("name") or "").strip() or "Pieza"

    raw_qty = part_raw.get("amount")
    if raw_qty is None:
        raw_qty = part_raw.get("quantity")
    if raw_qty is None:
        raw_qty = part_raw.get("qty")
    try:
        qty = max(int(raw_qty), 1) if raw_qty is not None else 1
    except (TypeError, ValueError):
        qty = 1

    raw_cat = part_raw.get("categoriaId")
    cat_obj = part_raw.get("categoria") if isinstance(part_raw.get("categoria"), dict) else {}
    if raw_cat is None:
        raw_cat = cat_obj.get("categoriaId")

    categoria_id = 0
    if raw_cat is not None and not isinstance(raw_cat, bool):
        try:
            parsed_cat = int(raw_cat)
            if parsed_cat > 0:
                categoria_id = parsed_cat
        except (TypeError, ValueError):
            categoria_id = 0

    if categoria_id == 0:
        categoria_name = "Otras"
    else:
        cat_desc = (
            part_raw.get("categoriaDescripcion")
            or part_raw.get("categoriaName")
            or cat_obj.get("categoriaDescripcion")
            or cat_obj.get("name")
            or (category_names or {}).get(categoria_id)
        )
        categoria_name = str(cat_desc).strip() if cat_desc else f"Categoría {categoria_id}"

    return {
        "tipo_parte_id": tipo_parte_id,
        "name": name,
        "categoria_id": categoria_id,
        "categoria_name": categoria_name,
        "quantity": qty,
    }


def _extract_folio_part(piece: Dict[str, Any], category_names: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
    tipo_parte_id = _str_id(piece.get("tipoParteId")) or None
    name = str(piece.get("tipoParteDescripcion") or piece.get("name") or "").strip() or "Pieza"
    try:
        qty = max(int(piece.get("qty") or 1), 1)
    except (TypeError, ValueError):
        qty = 1

    raw_cat = piece.get("categoriaId")
    cat_obj = piece.get("categoria") if isinstance(piece.get("categoria"), dict) else {}
    if raw_cat is None:
        raw_cat = cat_obj.get("categoriaId")

    categoria_id = 0
    if raw_cat is not None and not isinstance(raw_cat, bool):
        try:
            parsed_cat = int(raw_cat)
            if parsed_cat > 0:
                categoria_id = parsed_cat
        except (TypeError, ValueError):
            categoria_id = 0

    if categoria_id == 0:
        categoria_name = "Otras"
    else:
        cat_desc = (
            piece.get("categoriaDescripcion")
            or piece.get("categoriaName")
            or cat_obj.get("categoriaDescripcion")
            or cat_obj.get("name")
            or (category_names or {}).get(categoria_id)
        )
        categoria_name = str(cat_desc).strip() if cat_desc else f"Categoría {categoria_id}"

    return {
        "tipo_parte_id": tipo_parte_id,
        "name": name,
        "categoria_id": categoria_id,
        "categoria_name": categoria_name,
        "quantity": qty,
    }


def _extract_vehicle(vehicle_raw: Any) -> Dict[str, str]:
    if not isinstance(vehicle_raw, dict):
        return {"maker": "", "model": "", "year": ""}
    return {
        "maker": str(vehicle_raw.get("maker") or "").strip(),
        "model": str(vehicle_raw.get("model") or "").strip(),
        "year": str(vehicle_raw.get("year") or "").strip(),
    }


def _resolve_group_name(
    group_id: Optional[str],
    embedded_info: Any = None,
    orders: Optional[Iterable[Dict[str, Any]]] = None,
    group_names: Optional[Dict[str, str]] = None,
) -> str:
    gid = _str_id(group_id)
    if gid and group_names and group_names.get(gid):
        return str(group_names[gid]).strip()
    if isinstance(embedded_info, dict) and embedded_info.get("name"):
        return str(embedded_info["name"]).strip()
    if gid and orders:
        for order in orders:
            for field in ("request_group", "offer_group"):
                grp = order.get(field)
                if isinstance(grp, dict) and _str_id(grp.get("_id") or grp.get("id")) == gid and grp.get("name"):
                    return str(grp["name"]).strip()
    return ""


def _resolve_actor_name(actor_uid: Optional[str], actor_names: Optional[Dict[str, str]] = None) -> str:
    uid = _str_id(actor_uid)
    if uid and actor_names and actor_names.get(uid):
        return str(actor_names[uid]).strip()
    return ""


def _notif_dt(notif: Dict[str, Any]) -> Optional[datetime]:
    return _parse_dt(notif.get("createdAt")) or _parse_dt(notif.get("timestamp"))


def _resolve_offer_sent_at(
    offer_id: str,
    offer_doc: Dict[str, Any],
    notifications: Optional[Iterable[Dict[str, Any]]],
    fallback_dt: datetime,
) -> Tuple[datetime, bool]:
    matching_times: List[datetime] = []
    if offer_id and notifications:
        for notif in notifications:
            meta = notif.get("metaData") or {}
            if _str_id(meta.get("offerId")) != offer_id:
                continue
            if _status_val(notif.get("type")) not in _SENT_NOTIFICATION_TYPES:
                continue
            dt = _notif_dt(notif)
            if dt is not None:
                matching_times.append(dt)
    if matching_times:
        return min(matching_times), False
    offer_created = _parse_dt(offer_doc.get("createdAt")) or fallback_dt
    return offer_created, True


def _status_history_at(order_doc: Dict[str, Any], target_statuses: Iterable[str]) -> Optional[datetime]:
    targets = set(target_statuses)
    latest: Optional[datetime] = None
    for entry in order_doc.get("status_history") or []:
        if not isinstance(entry, dict):
            continue
        if _status_val(entry.get("status")) in targets:
            ts = _parse_dt(entry.get("timestamp"))
            if ts is not None and (latest is None or ts > latest):
                latest = ts
    return latest


def _extract_delivery(order_doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not order_doc:
        return {
            "promised_at": None,
            "received_at": None,
            "late_minutes": None,
            "failures": 0,
            "last_failure_reason": None,
        }
    promised_at = _parse_promised_dt(order_doc.get("to_be_delivered_time"))
    status = _status_val(order_doc.get("status"))
    received_at: Optional[datetime] = None
    if status in _COMPLETED_ORDER_STATUSES:
        received_at = (
            _status_history_at(order_doc, _COMPLETED_ORDER_STATUSES)
            or _parse_dt(order_doc.get("picked_up_at"))
            or _parse_dt(order_doc.get("updated_at"))
        )

    pr = order_doc.get("part_request") or {}
    is_pickup = isinstance(pr, dict) and _status_val(pr.get("fulfillment_type")) == "pickup"
    ready_at = _parse_dt(order_doc.get("ready_at"))

    late_minutes: Optional[float] = None
    if promised_at is not None:
        actual_for_promise = ready_at if (is_pickup and ready_at is not None) else received_at
        if actual_for_promise is not None:
            diff_min = (actual_for_promise - promised_at).total_seconds() / 60.0
            late_minutes = round(max(diff_min, 0.0), 1)

    failures_list = order_doc.get("delivery_failures") or []
    failures_count = len(failures_list) if isinstance(failures_list, list) else 0
    last_reason: Optional[str] = None
    if failures_count > 0 and isinstance(failures_list[-1], dict):
        reason_val = _status_val(failures_list[-1].get("reason"))
        last_reason = reason_val or None

    return {
        "promised_at": promised_at,
        "received_at": received_at,
        "late_minutes": late_minutes,
        "failures": failures_count,
        "last_failure_reason": last_reason,
    }


def _latest_order(order_list: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not order_list:
        return None
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    return max(
        order_list,
        key=lambda o: (
            _parse_dt(o.get("created_at")) or _parse_dt(o.get("updated_at")) or epoch,
            _str_id(o.get("_id")),
        ),
    )


def _format_winning_delivery(order_doc: Dict[str, Any]) -> Optional[str]:
    raw = order_doc.get("to_be_delivered_time")
    if raw is None:
        raw = (order_doc.get("offer") or {}).get("to_be_delivered_time")
    dt = _parse_dt(raw)
    if dt is not None:
        return dt.isoformat().replace("+00:00", "Z")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _invite_arrival_for_group(
    gid: str,
    request_id: str,
    specific_order_uid: Optional[str],
    invites: Optional[Iterable[Dict[str, Any]]],
    request_created_at: datetime,
) -> datetime:
    if not invites:
        return request_created_at
    candidates: List[datetime] = []
    for inv in invites:
        if _str_id(inv.get("invited_group")) != gid:
            continue
        if _status_val(inv.get("status")) != "ACCEPTED":
            continue
        inv_req_id = _str_id(inv.get("request_id"))
        inv_parent_id = _str_id(inv.get("parent_request_id"))
        if inv_req_id and inv_req_id != request_id:
            continue
        if inv_parent_id and specific_order_uid and inv_parent_id != specific_order_uid:
            continue
        dt = _parse_dt(inv.get("accepted_at"))
        if dt is None:
            for hist in inv.get("status_history") or []:
                if isinstance(hist, dict) and _status_val(hist.get("status")) == "ACCEPTED":
                    ts = _parse_dt(hist.get("time"))
                    if ts is not None:
                        dt = ts
        if dt is None:
            dt = _parse_dt(inv.get("updated_at"))
        if dt is not None and dt > request_created_at:
            candidates.append(dt)
    return min(candidates) if candidates else request_created_at


def _buyer_visible_min_by_group(
    offers: Iterable[Dict[str, Any]],
    archived_offers: Iterable[Dict[str, Any]],
    has_commissioner: bool,
    active_order: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    """Distinct store cheapest priced buyer-visible offer map."""
    by_group: Dict[str, float] = {}
    allowed_live = _BUYER_VISIBLE_STATUSES | ({"Rejected"} if has_commissioner else set())

    for offer in offers or []:
        st = _status_val(offer.get("status"))
        if st not in allowed_live or _is_rejected_callcenter_offer(offer):
            continue
        price = _valid_price(offer.get("price"))
        gid = _str_id(offer.get("group_id"))
        if price is not None and gid:
            if gid not in by_group or price < by_group[gid]:
                by_group[gid] = price

    for arch in archived_offers or []:
        discard = arch.get("discard")
        if not isinstance(discard, dict) or discard.get("reason") != "part_removed":
            continue
        prev = _status_val(discard.get("previous_status"))
        if prev not in allowed_live or _is_rejected_callcenter_offer(arch):
            continue
        price = _valid_price(arch.get("price"))
        gid = _str_id(arch.get("group_id"))
        if price is not None and gid:
            if gid not in by_group or price < by_group[gid]:
                by_group[gid] = price

    if active_order:
        chosen = active_order.get("offer") or {}
        ogid = _str_id(chosen.get("group_id"))
        oprice = _valid_price(chosen.get("price"))
        if ogid and oprice is not None and ogid not in by_group:
            by_group[ogid] = oprice

    return by_group


def _base_record(
    *,
    record_id: str,
    side: str,
    group_id: str,
    counterpart_group_id: Optional[str],
    counterpart_name: str,
    source: str,
    request_id: Optional[str],
    specific_order_uid: Optional[str],
    folio_id: Optional[str],
    folio_code: Optional[str],
    piece_id: Optional[str],
    offer_id: Optional[str],
    order_id: Optional[str],
    vehicle_id: Optional[str],
    part: Dict[str, Any],
    vehicle: Dict[str, str],
    created_at: datetime,
    updated_at: datetime,
    now: datetime,
) -> Dict[str, Any]:
    return {
        "_id": record_id,
        "side": side,
        "group_id": group_id,
        "counterpart_group_id": counterpart_group_id,
        "counterpart_name": counterpart_name,
        "store_group_id": None,
        "store_name": None,
        "supplier_group_id": None,
        "supplier_name": None,
        "source": source,
        "request_id": request_id,
        "specific_order_uid": specific_order_uid,
        "folio_id": folio_id,
        "folio_code": folio_code,
        "piece_id": piece_id,
        "offer_id": offer_id,
        "order_id": order_id,
        "vehicle_id": vehicle_id,
        "outcome": "open",
        "outcome_at": None,
        "decided_by": None,
        "part": part,
        "vehicle": vehicle,
        "your_unit_price": None,
        "has_price": False,
        "winning_unit_price": None,
        "winning_brand": None,
        "winning_delivery": None,
        "other_prices": [],
        "other_offers_count": 0,
        "quotes_count": 0,
        "your_rank": None,
        "amount": None,
        "saved_amount": None,
        "taller_paid": None,
        "supplier_cost": None,
        "commission_amount": None,
        "commission_pct": None,
        "price_index": None,
        "response_minutes": None,
        "first_offer_minutes": None,
        "wait_minutes": None,
        "wait_estimated": False,
        "approval_wait_minutes": None,
        "approval_wait_estimated": False,
        "sent_at": None,
        "sent_at_estimated": False,
        "reach_count": 0,
        "last_widened_at": None,
        "actor_uid": None,
        "actor_name": "",
        "delivery": _extract_delivery(None),
        "removed": False,
        "search_text": "",
        "created_at": created_at,
        "updated_at": updated_at,
        "projected_at": now,
        "run_id": "",
        "classifier_version": CLASSIFIER_VERSION,
    }


def classify_selling(
    request: Dict[str, Any],
    offers: List[Dict[str, Any]],
    archived_offers: List[Dict[str, Any]],
    statuses_by_group: List[Dict[str, Any]],
    orders: List[Dict[str, Any]],
    notifications: List[Dict[str, Any]],
    invites: List[Dict[str, Any]],
    settings: Any,
    now: datetime,
    *,
    group_names: Optional[Dict[str, str]] = None,
    actor_names: Optional[Dict[str, str]] = None,
    category_names: Optional[Dict[int, str]] = None,
) -> List[Dict[str, Any]]:
    """Classify one PartRequest into one selling ActivityRecord per eligible seller group."""
    if request.get("origin") == "mostrador" or request.get("mostrador_folio_id"):
        return []

    request_id = _str_id(request.get("_id") or request.get("id"))
    if not request_id:
        return []

    not_ordered_days = int(_setting(settings, "not_ordered_days", 7))
    created_at = _parse_dt(request.get("createdAt")) or now
    updated_at = _parse_dt(request.get("updatedAt")) or created_at
    buyer_group_id = _str_id(request.get("creatorGroup")) or None
    buyer_name = _resolve_group_name(buyer_group_id, request.get("group_info"), orders, group_names)
    specific_order_uid = _str_id(request.get("specific_order_uid")) or None
    vehicle_id = _str_id(request.get("vehicleId")) or None
    part = _extract_part(request, category_names)
    qty = part["quantity"]
    vehicle = _extract_vehicle(request.get("vehicleInformation"))
    has_commissioner = bool(_str_id(request.get("commissioner_group")))
    is_removed = bool(request.get("removed"))
    req_status = _status_val(request.get("status"))
    is_closed = (request.get("isActive") is False) or is_removed or req_status in {"No_Inventory", "Rejected"}
    last_widened_at = _parse_dt(request.get("last_widened_at"))

    subscribed_sellers = [_str_id(g) for g in (request.get("subscribedSellers") or []) if _str_id(g)]
    subscribed_followers = [_str_id(g) for g in (request.get("subscribedFollowers") or []) if _str_id(g)]
    reach_count = len(set(subscribed_sellers + subscribed_followers))

    # Build seller group set: subscribedSellers + groups that have an offer/archive/status/order.
    # Groups ONLY in subscribedFollowers with no action get NO selling record.
    seller_group_ids: List[str] = []
    seen_groups = set()

    def _add_seller_group(raw_gid: Any) -> None:
        gid = _str_id(raw_gid)
        if not gid or gid in seen_groups:
            return
        seen_groups.add(gid)
        seller_group_ids.append(gid)

    for g in subscribed_sellers:
        if g != buyer_group_id:
            _add_seller_group(g)
    for o in offers or []:
        _add_seller_group(o.get("group_id"))
    for a in archived_offers or []:
        _add_seller_group(a.get("group_id"))
    for s in statuses_by_group or []:
        _add_seller_group(s.get("group_id"))
    for ord_doc in orders or []:
        _add_seller_group((ord_doc.get("offer") or {}).get("group_id"))

    active_orders = [o for o in (orders or []) if _status_val(o.get("status")) not in _CANCELED_ORDER_STATUSES]
    canceled_orders = [o for o in (orders or []) if _status_val(o.get("status")) in _CANCELED_ORDER_STATUSES]
    active_order = _latest_order(active_orders)

    winning_group_id = _str_id((active_order.get("offer") or {}).get("group_id")) if active_order else ""
    winning_unit_price = (
        _valid_price((active_order.get("offer") or {}).get("price")) if active_order else None
    )
    winning_brand = (active_order.get("offer") or {}).get("brand") if active_order else None
    winning_delivery = _format_winning_delivery(active_order) if active_order else None
    order_created_at = _parse_dt(active_order.get("created_at")) if active_order else None

    buyer_visible_map = _buyer_visible_min_by_group(
        offers, archived_offers, has_commissioner=has_commissioner, active_order=active_order
    )
    quotes_count = len(buyer_visible_map)

    status_doc_by_group: Dict[str, Dict[str, Any]] = {}
    for st_doc in statuses_by_group or []:
        gid = _str_id(st_doc.get("group_id"))
        if gid:
            status_doc_by_group[gid] = st_doc

    records: List[Dict[str, Any]] = []
    for gid in seller_group_ids:
        g_live = [o for o in (offers or []) if _str_id(o.get("group_id")) == gid]
        g_arch = [a for a in (archived_offers or []) if _str_id(a.get("group_id")) == gid]
        g_status_doc = status_doc_by_group.get(gid)
        g_orders = [o for o in (orders or []) if _str_id((o.get("offer") or {}).get("group_id")) == gid]
        g_active_order = _latest_order([o for o in g_orders if _status_val(o.get("status")) not in _CANCELED_ORDER_STATUSES])
        g_canceled_order = _latest_order([o for o in g_orders if _status_val(o.get("status")) in _CANCELED_ORDER_STATUSES])

        sent_live = [
            o for o in g_live
            if _status_val(o.get("status")) in _SENT_STATUSES and not _is_rejected_callcenter_offer(o)
        ]
        withdrawn_archived = [
            a for a in g_arch
            if isinstance(a.get("withdrawal"), dict)
            and _status_val(a["withdrawal"].get("previous_status")) in _WITHDRAWABLE_PREVIOUS_STATUSES
        ]
        discarded_sent_archived = [
            a for a in g_arch
            if isinstance(a.get("discard"), dict)
            and a["discard"].get("reason") == "part_removed"
            and _status_val(a["discard"].get("previous_status")) in _SENT_STATUSES
            and not _is_rejected_callcenter_offer(a)
        ]
        all_sent = sent_live + discarded_sent_archived

        arrival_at = _invite_arrival_for_group(gid, request_id, specific_order_uid, invites, created_at)

        sent_entries: List[Tuple[datetime, bool, Dict[str, Any]]] = []
        for off in all_sent:
            oid = _str_id(off.get("_id") or off.get("id"))
            sdt, est = _resolve_offer_sent_at(oid, off, notifications, created_at)
            sent_entries.append((sdt, est, off))

        first_sent_at: Optional[datetime] = None
        sent_at_estimated = False
        if sent_entries:
            earliest = min(sent_entries, key=lambda item: item[0])
            first_sent_at, sent_at_estimated = earliest[0], earliest[1]
        elif withdrawn_archived:
            w_entries = [
                (*_resolve_offer_sent_at(_str_id(w.get("_id") or w.get("id")), w, notifications, created_at), w)
                for w in withdrawn_archived
            ]
            earliest_w = min(w_entries, key=lambda item: item[0])
            first_sent_at, sent_at_estimated = earliest_w[0], earliest_w[1]

        response_minutes: Optional[float] = None
        if first_sent_at is not None:
            response_minutes = round(max((first_sent_at - arrival_at).total_seconds() / 60.0, 0.0), 1)

        priced_sent = [o for o in all_sent if _has_valid_price(o)]
        chosen_offer_doc: Optional[Dict[str, Any]] = None
        your_unit_price: Optional[float] = None
        if g_active_order is not None:
            chosen_offer_doc = g_active_order.get("offer") or {}
            your_unit_price = _valid_price(chosen_offer_doc.get("price"))
            if your_unit_price is None and priced_sent:
                best = min(priced_sent, key=lambda o: float(o["price"]))
                your_unit_price = float(best["price"])
        elif priced_sent:
            chosen_offer_doc = min(priced_sent, key=lambda o: float(o["price"]))
            your_unit_price = float(chosen_offer_doc["price"])
        elif all_sent:
            chosen_offer_doc = all_sent[0]
        elif withdrawn_archived:
            priced_w = [o for o in withdrawn_archived if _has_valid_price(o)]
            if priced_w:
                chosen_offer_doc = min(priced_w, key=lambda o: float(o["price"]))
                your_unit_price = float(chosen_offer_doc["price"])
            else:
                chosen_offer_doc = withdrawn_archived[0]

        has_price = your_unit_price is not None and your_unit_price > 0.0

        rec = _base_record(
            record_id=f"sell:{request_id}:{gid}",
            side="sell",
            group_id=gid,
            counterpart_group_id=buyer_group_id,
            counterpart_name=buyer_name,
            source="marketplace",
            request_id=request_id,
            specific_order_uid=specific_order_uid,
            folio_id=None,
            folio_code=None,
            piece_id=None,
            offer_id=_str_id((chosen_offer_doc or {}).get("_id") or (chosen_offer_doc or {}).get("id")) or None,
            order_id=None,
            vehicle_id=vehicle_id,
            part=dict(part),
            vehicle=dict(vehicle),
            created_at=created_at,
            updated_at=updated_at,
            now=now,
        )
        rec["your_unit_price"] = your_unit_price
        rec["has_price"] = has_price
        rec["quotes_count"] = quotes_count
        rec["sent_at"] = first_sent_at
        rec["sent_at_estimated"] = sent_at_estimated
        rec["response_minutes"] = response_minutes
        rec["reach_count"] = reach_count
        rec["last_widened_at"] = last_widened_at

        actor_uid = _str_id((chosen_offer_doc or {}).get("user_uid")) or None
        rec["actor_uid"] = actor_uid
        rec["actor_name"] = _resolve_actor_name(actor_uid, actor_names)

        other_prices = sorted(p for og, p in buyer_visible_map.items() if og != gid)
        rec["other_prices"] = other_prices
        rec["other_offers_count"] = len(other_prices)
        if has_price and gid in buyer_visible_map:
            rec["your_rank"] = 1 + sum(1 for p in other_prices if p < your_unit_price)
            if quotes_count >= 2:
                med = statistics.median(buyer_visible_map.values())
                if med > 0:
                    rec["price_index"] = round(your_unit_price / med, 4)

        g_status_val = _status_val((g_status_doc or {}).get("status"))

        # Classify outcome
        if g_active_order is not None:
            rec["outcome"] = "won"
            rec["outcome_at"] = _parse_dt(g_active_order.get("created_at")) or updated_at
            rec["order_id"] = _str_id(g_active_order.get("_id")) or None
            rec["decided_by"] = "commissioner" if has_commissioner else "buyer"
            rec["amount"] = round(your_unit_price * qty, 2) if has_price else None
            rec["delivery"] = _extract_delivery(g_active_order)
        elif g_canceled_order is not None:
            cancellation = g_canceled_order.get("cancellation")
            by = (cancellation or {}).get("by") if isinstance(cancellation, dict) else None
            if by == "seller":
                rec["outcome"] = "canceled_by_you"
            elif by in ("buyer", "support"):
                rec["outcome"] = "canceled_by_buyer"
            else:
                rec["outcome"] = "canceled_by_buyer"
            rec["outcome_at"] = (
                _parse_dt((cancellation or {}).get("at") if isinstance(cancellation, dict) else None)
                or _status_history_at(g_canceled_order, _CANCELED_ORDER_STATUSES)
                or _parse_dt(g_canceled_order.get("updated_at"))
                or updated_at
            )
            rec["order_id"] = _str_id(g_canceled_order.get("_id")) or None
            rec["delivery"] = _extract_delivery(g_canceled_order)
        elif g_status_val in {"No_Inventory", "Rejected"} and not all_sent:
            rec["outcome"] = "cannot_supply"
            rec["outcome_at"] = _parse_dt((g_status_doc or {}).get("updatedAt")) or updated_at
        elif active_order is not None and winning_group_id != gid:
            rec["winning_unit_price"] = winning_unit_price
            rec["winning_brand"] = winning_brand
            rec["winning_delivery"] = winning_delivery
            rec["decided_by"] = "commissioner" if has_commissioner else "buyer"
            if all_sent:
                if first_sent_at is not None and order_created_at is not None and first_sent_at > order_created_at:
                    rec["outcome"] = "lost_late"
                elif has_price and winning_unit_price is not None:
                    rec["outcome"] = "lost_price" if winning_unit_price < your_unit_price else "lost_other"
                else:
                    rec["outcome"] = "lost_other"
                rec["outcome_at"] = order_created_at or updated_at
            elif withdrawn_archived:
                rec["outcome"] = "withdrawn"
                rec["outcome_at"] = _parse_dt((withdrawn_archived[-1].get("withdrawal") or {}).get("at")) or updated_at
            else:
                rec["outcome"] = "no_quote"
                rec["outcome_at"] = order_created_at or updated_at
        elif withdrawn_archived and not all_sent:
            rec["outcome"] = "withdrawn"
            rec["outcome_at"] = _parse_dt((withdrawn_archived[-1].get("withdrawal") or {}).get("at")) or updated_at
        elif all_sent:
            deadline = created_at + timedelta(days=not_ordered_days)
            if is_closed or now >= deadline:
                removed_val = request.get("removed")
                removed_at = _parse_dt(removed_val.get("at") if isinstance(removed_val, dict) else None) or updated_at
                rec["outcome"] = "buyer_no_order"
                rec["outcome_at"] = removed_at if is_closed else deadline
            else:
                rec["outcome"] = "open"
                rec["outcome_at"] = None
        else:
            deadline = created_at + timedelta(days=not_ordered_days)
            if is_closed or now >= deadline:
                rec["outcome"] = "no_quote"
                rec["outcome_at"] = updated_at if is_closed else deadline
            else:
                rec["outcome"] = "open"
                rec["outcome_at"] = None

        rec["search_text"] = normalize_search_text(
            part["name"],
            vehicle["maker"],
            vehicle["model"],
            vehicle["year"],
            buyer_name,
        )
        records.append(rec)

    return records


def classify_buying(
    request: Dict[str, Any],
    offers: List[Dict[str, Any]],
    archived_offers: List[Dict[str, Any]],
    orders: List[Dict[str, Any]],
    notifications: List[Dict[str, Any]],
    settings: Any,
    now: datetime,
    *,
    group_names: Optional[Dict[str, str]] = None,
    actor_names: Optional[Dict[str, str]] = None,
    category_names: Optional[Dict[int, str]] = None,
) -> List[Dict[str, Any]]:
    """Classify one PartRequest from the buying store's perspective."""
    request_id = _str_id(request.get("_id") or request.get("id"))
    buyer_group_id = _str_id(request.get("creatorGroup"))
    if not request_id or not buyer_group_id:
        return []

    no_offers_hours = int(_setting(settings, "no_offers_hours", 48))
    not_ordered_days = int(_setting(settings, "not_ordered_days", 7))
    created_at = _parse_dt(request.get("createdAt")) or now
    updated_at = _parse_dt(request.get("updatedAt")) or created_at
    specific_order_uid = _str_id(request.get("specific_order_uid")) or None
    vehicle_id = _str_id(request.get("vehicleId")) or None
    source = "mostrador" if (request.get("origin") == "mostrador" or request.get("mostrador_folio_id")) else "marketplace"
    folio_id = _str_id(request.get("mostrador_folio_id")) or None
    piece_id = _str_id(request.get("mostrador_piece_id")) or None
    part = _extract_part(request, category_names)
    qty = part["quantity"]
    vehicle = _extract_vehicle(request.get("vehicleInformation"))
    has_commissioner = bool(_str_id(request.get("commissioner_group")))
    is_removed = bool(request.get("removed"))
    is_closed = (request.get("isActive") is False) and not is_removed

    subscribed_sellers = [_str_id(g) for g in (request.get("subscribedSellers") or []) if _str_id(g)]
    subscribed_followers = [_str_id(g) for g in (request.get("subscribedFollowers") or []) if _str_id(g)]
    reach_count = len(set(subscribed_sellers + subscribed_followers))
    last_widened_at = _parse_dt(request.get("last_widened_at"))

    active_orders = [o for o in (orders or []) if _status_val(o.get("status")) not in _CANCELED_ORDER_STATUSES]
    canceled_orders = [o for o in (orders or []) if _status_val(o.get("status")) in _CANCELED_ORDER_STATUSES]
    active_order = _latest_order(active_orders)
    latest_canceled = _latest_order(canceled_orders)

    buyer_visible_map = _buyer_visible_min_by_group(
        offers, archived_offers, has_commissioner=has_commissioner, active_order=active_order
    )

    # Sent offers for first_offer_minutes and offer-presence detection
    visible_offers_for_timing: List[Dict[str, Any]] = []
    for off in offers or []:
        st = _status_val(off.get("status"))
        if st == "Pending_Changes" or _is_rejected_callcenter_offer(off):
            continue
        if has_commissioner or st in _BUYER_VISIBLE_STATUSES:
            visible_offers_for_timing.append(off)
    for arch in archived_offers or []:
        discard = arch.get("discard")
        if not isinstance(discard, dict) or discard.get("reason") != "part_removed":
            continue
        prev = _status_val(discard.get("previous_status"))
        if prev == "Pending_Changes" or _is_rejected_callcenter_offer(arch):
            continue
        if has_commissioner or prev in _BUYER_VISIBLE_STATUSES:
            visible_offers_for_timing.append(arch)

    first_offer_minutes: Optional[float] = None
    if visible_offers_for_timing:
        sent_times = [
            _resolve_offer_sent_at(_str_id(o.get("_id") or o.get("id")), o, notifications, created_at)[0]
            for o in visible_offers_for_timing
        ]
        if sent_times:
            first_offer_minutes = round(max((min(sent_times) - created_at).total_seconds() / 60.0, 0.0), 1)

    rec = _base_record(
        record_id=f"buy:{request_id}",
        side="buy",
        group_id=buyer_group_id,
        counterpart_group_id=None,
        counterpart_name="",
        source=source,
        request_id=request_id,
        specific_order_uid=specific_order_uid,
        folio_id=folio_id,
        folio_code=None,
        piece_id=piece_id,
        offer_id=None,
        order_id=None,
        vehicle_id=vehicle_id,
        part=dict(part),
        vehicle=dict(vehicle),
        created_at=created_at,
        updated_at=updated_at,
        now=now,
    )
    rec["reach_count"] = reach_count
    rec["last_widened_at"] = last_widened_at
    rec["first_offer_minutes"] = first_offer_minutes
    rec["quotes_count"] = len(buyer_visible_map)
    actor_uid = _str_id(request.get("creatorUser")) or None
    rec["actor_uid"] = actor_uid
    rec["actor_name"] = _resolve_actor_name(actor_uid, actor_names)

    counterpart_name = ""

    if is_removed:
        removed_val = request.get("removed")
        rec["outcome"] = "removed"
        rec["removed"] = True
        rec["outcome_at"] = _parse_dt(removed_val.get("at") if isinstance(removed_val, dict) else None) or updated_at
        rec["amount"] = None
        rec["saved_amount"] = None
        rec["your_unit_price"] = None
        rec["has_price"] = False
    elif active_order is not None:
        rec["outcome"] = "bought"
        rec["outcome_at"] = _parse_dt(active_order.get("created_at")) or updated_at
        rec["order_id"] = _str_id(active_order.get("_id")) or None
        chosen = active_order.get("offer") or {}
        rec["offer_id"] = _str_id(chosen.get("_id") or chosen.get("id")) or None
        seller_gid = _str_id(chosen.get("group_id")) or None
        counterpart_name = _resolve_group_name(seller_gid, active_order.get("offer_group"), orders, group_names)
        rec["counterpart_group_id"] = seller_gid
        rec["counterpart_name"] = counterpart_name
        rec["decided_by"] = "commissioner" if has_commissioner else "buyer"

        comm_price = _valid_price(chosen.get("commissioner_price"))
        raw_price = _valid_price(chosen.get("price"))
        paid_unit_price = comm_price if comm_price is not None else raw_price
        has_price = paid_unit_price is not None and paid_unit_price > 0.0
        rec["your_unit_price"] = paid_unit_price
        rec["has_price"] = has_price
        rec["amount"] = round(paid_unit_price * qty, 2) if has_price else None
        rec["delivery"] = _extract_delivery(active_order)

        if not has_commissioner and has_price:
            other_prices = sorted(p for og, p in buyer_visible_map.items() if og != seller_gid)
            rec["other_prices"] = other_prices
            rec["other_offers_count"] = len(other_prices)
            rec["your_rank"] = 1 + sum(1 for p in other_prices if p < paid_unit_price)
            if len(other_prices) >= 1 and len(buyer_visible_map) >= 2:
                mean_other = sum(other_prices) / len(other_prices)
                rec["saved_amount"] = round((mean_other - paid_unit_price) * qty, 2)
                med = statistics.median(buyer_visible_map.values())
                if med > 0:
                    rec["price_index"] = round(paid_unit_price / med, 4)
        else:
            # Commissioner requests redact competing offers from buyer
            rec["saved_amount"] = None
    elif latest_canceled is not None:
        cancellation = latest_canceled.get("cancellation")
        by = (cancellation or {}).get("by") if isinstance(cancellation, dict) else None
        if by == "buyer":
            rec["outcome"] = "canceled_by_you"
        else:
            rec["outcome"] = "canceled_by_store"
        rec["outcome_at"] = (
            _parse_dt((cancellation or {}).get("at") if isinstance(cancellation, dict) else None)
            or _status_history_at(latest_canceled, _CANCELED_ORDER_STATUSES)
            or _parse_dt(latest_canceled.get("updated_at"))
            or updated_at
        )
        rec["order_id"] = _str_id(latest_canceled.get("_id")) or None
        chosen = latest_canceled.get("offer") or {}
        seller_gid = _str_id(chosen.get("group_id")) or None
        counterpart_name = _resolve_group_name(seller_gid, latest_canceled.get("offer_group"), orders, group_names)
        rec["counterpart_group_id"] = seller_gid
        rec["counterpart_name"] = counterpart_name
        rec["delivery"] = _extract_delivery(latest_canceled)
    else:
        has_any_offer = (len(buyer_visible_map) > 0) or (has_commissioner and len(visible_offers_for_timing) > 0)
        if has_any_offer:
            deadline = created_at + timedelta(days=not_ordered_days)
            if is_closed or now >= deadline:
                rec["outcome"] = "not_ordered"
                rec["outcome_at"] = updated_at if is_closed else deadline
            else:
                rec["outcome"] = "open"
                rec["outcome_at"] = None
        else:
            deadline = created_at + timedelta(hours=no_offers_hours)
            if is_closed or now >= deadline:
                rec["outcome"] = "no_offers"
                rec["outcome_at"] = updated_at if is_closed else deadline
            else:
                rec["outcome"] = "open"
                rec["outcome_at"] = None

    rec["search_text"] = normalize_search_text(
        part["name"],
        vehicle["maker"],
        vehicle["model"],
        vehicle["year"],
        counterpart_name,
    )
    return [rec]


def classify_folio_piece(
    folio: Dict[str, Any],
    piece: Dict[str, Any],
    linked_orders: List[Dict[str, Any]],
    settings: Any,
    now: datetime,
    *,
    group_names: Optional[Dict[str, str]] = None,
    actor_names: Optional[Dict[str, str]] = None,
    category_names: Optional[Dict[int, str]] = None,
) -> List[Dict[str, Any]]:
    """Classify one Mostrador folio piece. Truth for orders comes strictly from `linked_orders`."""
    folio_id = _str_id(folio.get("_id") or folio.get("id"))
    piece_id = _str_id(piece.get("piece_id"))
    origin_group_id = _str_id(folio.get("origin_group_id"))
    if not folio_id or not piece_id or not origin_group_id:
        return []

    not_ordered_days = int(_setting(settings, "not_ordered_days", 7))
    created_at = _parse_dt(folio.get("created_at")) or now
    updated_at = _parse_dt(folio.get("updated_at")) or created_at
    folio_code = folio.get("folio_code") or None
    specific_order_uid = _str_id(folio.get("specific_order_uid")) or None

    part = _extract_folio_part(piece, category_names)
    qty = part["quantity"]
    vehicle = _extract_vehicle(folio.get("vehicle"))
    vehicle_id = _str_id((folio.get("vehicle") or {}).get("group_vehicle_id")) or None

    customer = folio.get("customer") or {}
    customer_group_id = _str_id(customer.get("group_id")) or None
    customer_name = (
        str(customer.get("name") or "").strip()
        or _resolve_group_name(customer_group_id, None, linked_orders, group_names)
        or "Cliente mostrador"
    )
    origin_group_name = _resolve_group_name(origin_group_id, folio.get("origin_group"), linked_orders, group_names)
    actor_uid = _str_id(folio.get("creator_user")) or None
    actor_name = _resolve_actor_name(actor_uid, actor_names)

    order_embed_id = _str_id((piece.get("order") or {}).get("order_doc_id"))
    piece_orders = []
    for ord_doc in linked_orders or []:
        oid = _str_id(ord_doc.get("_id"))
        offer_piece_id = _str_id((ord_doc.get("offer") or {}).get("mostrador_piece_id"))
        pr_piece_id = _str_id((ord_doc.get("part_request") or {}).get("mostrador_piece_id"))
        if (order_embed_id and oid == order_embed_id) or (offer_piece_id == piece_id) or (pr_piece_id == piece_id):
            piece_orders.append(ord_doc)

    active_orders = [o for o in piece_orders if _status_val(o.get("status")) not in _CANCELED_ORDER_STATUSES]
    canceled_orders = [o for o in piece_orders if _status_val(o.get("status")) in _CANCELED_ORDER_STATUSES]
    active_order = _latest_order(active_orders)
    latest_canceled = _latest_order(canceled_orders)

    def _make_pos_record(
        record_id: str,
        owner_gid: str,
        c_gid: Optional[str],
        c_name: str,
    ) -> Dict[str, Any]:
        r = _base_record(
            record_id=record_id,
            side="sell",
            group_id=owner_gid,
            counterpart_group_id=c_gid,
            counterpart_name=c_name,
            source="mostrador",
            request_id=None,
            specific_order_uid=specific_order_uid,
            folio_id=folio_id,
            folio_code=folio_code,
            piece_id=piece_id,
            offer_id=None,
            order_id=None,
            vehicle_id=vehicle_id,
            part=dict(part),
            vehicle=dict(vehicle),
            created_at=created_at,
            updated_at=updated_at,
            now=now,
        )
        r["actor_uid"] = actor_uid
        r["actor_name"] = actor_name
        r["search_text"] = normalize_search_text(
            part["name"],
            vehicle["maker"],
            vehicle["model"],
            vehicle["year"],
            c_name,
            folio_code,
        )
        return r

    if active_order is not None:
        chosen = active_order.get("offer") or {}
        seller_gid = _str_id(chosen.get("group_id")) or origin_group_id
        unit_price = _valid_price(chosen.get("price"))
        has_price = unit_price is not None and unit_price > 0.0
        amount = round(unit_price * qty, 2) if has_price else None
        outcome_at = _parse_dt(active_order.get("created_at")) or updated_at
        order_id = _str_id(active_order.get("_id")) or None
        delivery = _extract_delivery(active_order)

        if seller_gid == origin_group_id:
            rec = _make_pos_record(f"pos:{folio_id}:{piece_id}", origin_group_id, customer_group_id, customer_name)
            rec["outcome"] = "won"
            rec["outcome_at"] = outcome_at
            rec["order_id"] = order_id
            rec["your_unit_price"] = unit_price
            rec["has_price"] = has_price
            rec["amount"] = amount
            rec["delivery"] = delivery
            return [rec]

        # Fulfilled by a participant shop
        participant_rec = _make_pos_record(
            f"pos:{folio_id}:{piece_id}:{seller_gid}",
            seller_gid,
            origin_group_id,
            origin_group_name,
        )
        participant_rec["outcome"] = "won"
        participant_rec["outcome_at"] = outcome_at
        participant_rec["order_id"] = order_id
        participant_rec["your_unit_price"] = unit_price
        participant_rec["has_price"] = has_price
        participant_rec["amount"] = amount
        participant_rec["delivery"] = delivery

        origin_rec = _make_pos_record(
            f"pos:{folio_id}:{piece_id}",
            origin_group_id,
            customer_group_id,
            customer_name,
        )
        origin_rec["outcome"] = "fulfilled_by_other"
        origin_rec["outcome_at"] = outcome_at
        origin_rec["order_id"] = order_id
        origin_rec["your_unit_price"] = None
        origin_rec["has_price"] = False
        origin_rec["amount"] = None

        return [participant_rec, origin_rec]

    if latest_canceled is not None:
        chosen = latest_canceled.get("offer") or {}
        seller_gid = _str_id(chosen.get("group_id")) or origin_group_id
        cancellation = latest_canceled.get("cancellation")
        by = (cancellation or {}).get("by") if isinstance(cancellation, dict) else None
        if by in ("seller", "support"):
            outcome = "canceled_by_you"
        elif by == "buyer":
            outcome = "canceled_by_buyer"
        else:
            outcome = "canceled_by_buyer" if seller_gid != origin_group_id else "canceled_by_you"

        is_origin = seller_gid == origin_group_id
        rec = _make_pos_record(
            f"pos:{folio_id}:{piece_id}" if is_origin else f"pos:{folio_id}:{piece_id}:{seller_gid}",
            seller_gid,
            customer_group_id if is_origin else origin_group_id,
            customer_name if is_origin else origin_group_name,
        )
        rec["outcome"] = outcome
        rec["outcome_at"] = (
            _parse_dt((cancellation or {}).get("at") if isinstance(cancellation, dict) else None)
            or _status_history_at(latest_canceled, _CANCELED_ORDER_STATUSES)
            or _parse_dt(latest_canceled.get("updated_at"))
            or updated_at
        )
        rec["order_id"] = _str_id(latest_canceled.get("_id")) or None
        unit_price = _valid_price(chosen.get("price"))
        rec["your_unit_price"] = unit_price
        rec["has_price"] = unit_price is not None and unit_price > 0.0
        rec["delivery"] = _extract_delivery(latest_canceled)
        return [rec]

    # No linked orders
    options = piece.get("options") or []
    priced_ready_options = [
        opt for opt in options
        if isinstance(opt, dict)
        and opt.get("ready")
        and _valid_price(opt.get("price")) is not None
        and _status_val(opt.get("availability_status")) not in {"agotada", "no_manejo"}
    ]
    min_opt_price = min((float(opt["price"]) for opt in priced_ready_options), default=None)

    rec = _make_pos_record(
        f"pos:{folio_id}:{piece_id}",
        origin_group_id,
        customer_group_id,
        customer_name,
    )
    rec["your_unit_price"] = min_opt_price
    rec["has_price"] = min_opt_price is not None and min_opt_price > 0.0

    piece_status = _status_val(piece.get("status"))
    folio_status = _status_val(folio.get("status"))
    was_shared_or_quoted = (
        folio_status in {"shared", "confirmed", "closed"}
        or bool(folio.get("customer_ready"))
        or len(priced_ready_options) > 0
    )

    if piece_status in {"agotada", "no_manejo"}:
        rec["outcome"] = "cannot_supply"
        rec["outcome_at"] = updated_at
    elif was_shared_or_quoted and (now - created_at) >= timedelta(days=not_ordered_days):
        rec["outcome"] = "buyer_no_order"
        rec["outcome_at"] = created_at + timedelta(days=not_ordered_days)
    else:
        rec["outcome"] = "open"
        rec["outcome_at"] = None

    return [rec]


def _commission_validation_ts(
    offer_doc: Dict[str, Any],
    commissioner_group_id: str,
    notifications: Optional[Iterable[Dict[str, Any]]],
    fallback_dt: datetime,
) -> Tuple[datetime, bool]:
    explicit = _parse_dt(offer_doc.get("validated_at") or offer_doc.get("pending_approval_at"))
    if explicit is not None:
        return explicit, False
    oid = _str_id(offer_doc.get("_id") or offer_doc.get("id"))
    if oid and notifications:
        matches: List[datetime] = []
        for notif in notifications:
            meta = notif.get("metaData") or {}
            if _str_id(meta.get("offerId")) != oid:
                continue
            if _str_id(notif.get("ownerGroup")) != commissioner_group_id:
                continue
            if _status_val(notif.get("type")) != "OFFER_CREATED":
                continue
            dt = _notif_dt(notif)
            if dt is not None:
                matches.append(dt)
        if matches:
            return min(matches), False
    return _parse_dt(offer_doc.get("updatedAt")) or fallback_dt, True


def classify_commission(
    request: Dict[str, Any],
    offers: List[Dict[str, Any]],
    archived_offers: List[Dict[str, Any]],
    orders: List[Dict[str, Any]],
    notifications: List[Dict[str, Any]],
    settings: Any,
    now: datetime,
    *,
    group_names: Optional[Dict[str, str]] = None,
    actor_names: Optional[Dict[str, str]] = None,
    category_names: Optional[Dict[int, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Classify one commissioner-managed PartRequest (`com:{request_id}`)."""
    request_id = _str_id(request.get("_id") or request.get("id"))
    commissioner_gid = _str_id(request.get("commissioner_group"))
    if not request_id or not commissioner_gid:
        return None

    no_offers_hours = int(_setting(settings, "no_offers_hours", 48))
    not_ordered_days = int(_setting(settings, "not_ordered_days", 7))
    created_at = _parse_dt(request.get("createdAt")) or now
    updated_at = _parse_dt(request.get("updatedAt")) or created_at
    taller_gid = _str_id(request.get("creatorGroup")) or None
    taller_name = _resolve_group_name(taller_gid, request.get("group_info"), orders, group_names)
    specific_order_uid = _str_id(request.get("specific_order_uid")) or None
    vehicle_id = _str_id(request.get("vehicleId")) or None
    part = _extract_part(request, category_names)
    qty = part["quantity"]
    vehicle = _extract_vehicle(request.get("vehicleInformation"))
    is_removed = bool(request.get("removed"))
    req_status = _status_val(request.get("status"))
    is_closed = (request.get("isActive") is False) or is_removed or req_status in {"No_Inventory", "Rejected"}

    rec = _base_record(
        record_id=f"com:{request_id}",
        side="commission",
        group_id=commissioner_gid,
        counterpart_group_id=taller_gid,
        counterpart_name=taller_name,
        source="marketplace",
        request_id=request_id,
        specific_order_uid=specific_order_uid,
        folio_id=None,
        folio_code=None,
        piece_id=None,
        offer_id=None,
        order_id=None,
        vehicle_id=vehicle_id,
        part=dict(part),
        vehicle=dict(vehicle),
        created_at=created_at,
        updated_at=updated_at,
        now=now,
    )

    active_orders = [o for o in (orders or []) if _status_val(o.get("status")) not in _CANCELED_ORDER_STATUSES]
    canceled_orders = [o for o in (orders or []) if _status_val(o.get("status")) in _CANCELED_ORDER_STATUSES]
    active_order = _latest_order(active_orders)
    latest_canceled = _latest_order(canceled_orders)

    store_prices = _buyer_visible_min_by_group(
        offers,
        archived_offers,
        has_commissioner=True,
        active_order=active_order or latest_canceled,
    )

    supplier_name = ""

    if active_order is not None:
        chosen = active_order.get("offer") or {}
        supplier_gid = _str_id(chosen.get("group_id")) or None
        supplier_name = _resolve_group_name(supplier_gid, active_order.get("offer_group"), orders, group_names)
        rec["supplier_group_id"] = supplier_gid
        rec["supplier_name"] = supplier_name
        rec["order_id"] = _str_id(active_order.get("_id")) or None
        rec["offer_id"] = _str_id(chosen.get("_id") or chosen.get("id")) or None
        rec["outcome"] = "closed"
        outcome_at = _parse_dt(active_order.get("created_at")) or updated_at
        rec["outcome_at"] = outcome_at

        taller_unit = _valid_price(chosen.get("commissioner_price"))
        supplier_unit = _valid_price(chosen.get("price"))
        if taller_unit is None:
            taller_unit = supplier_unit
        if supplier_unit is not None and taller_unit is not None:
            taller_paid = round(taller_unit * qty, 2)
            supplier_cost = round(supplier_unit * qty, 2)
            comm_amount = round((taller_unit - supplier_unit) * qty, 2)
            comm_pct = round(((taller_unit - supplier_unit) / supplier_unit) * 100.0, 1) if supplier_unit > 0 else 0.0
            rec["your_unit_price"] = taller_unit
            rec["has_price"] = True
            rec["taller_paid"] = taller_paid
            rec["supplier_cost"] = supplier_cost
            rec["commission_amount"] = comm_amount
            rec["commission_pct"] = comm_pct
            rec["amount"] = comm_amount

        if supplier_gid and supplier_unit is not None:
            store_prices[supplier_gid] = supplier_unit
            other_prices = sorted(p for og, p in store_prices.items() if og != supplier_gid)
            rec["other_prices"] = other_prices
            rec["other_offers_count"] = len(other_prices)
            rec["your_rank"] = 1 + sum(1 for p in other_prices if p < supplier_unit)
            if len(store_prices) >= 2:
                med = statistics.median(store_prices.values())
                if med > 0:
                    rec["price_index"] = round(supplier_unit / med, 4)
        rec["quotes_count"] = len(store_prices)

        # Wait minutes from taller validation to close
        matching_offer = next(
            (o for o in (offers or []) if _str_id(o.get("_id") or o.get("id")) == _str_id(rec["offer_id"])),
            chosen,
        )
        val_at, wait_est = _commission_validation_ts(matching_offer, commissioner_gid, notifications, created_at)
        rec["wait_minutes"] = round(max((outcome_at - val_at).total_seconds() / 60.0, 0.0), 1)
        rec["wait_estimated"] = wait_est
        rec["delivery"] = _extract_delivery(active_order)
    elif latest_canceled is not None:
        chosen = latest_canceled.get("offer") or {}
        supplier_gid = _str_id(chosen.get("group_id")) or None
        supplier_name = _resolve_group_name(supplier_gid, latest_canceled.get("offer_group"), orders, group_names)
        rec["supplier_group_id"] = supplier_gid
        rec["supplier_name"] = supplier_name
        rec["order_id"] = _str_id(latest_canceled.get("_id")) or None
        rec["offer_id"] = _str_id(chosen.get("_id") or chosen.get("id")) or None
        rec["outcome"] = "canceled"
        cancellation = latest_canceled.get("cancellation")
        rec["outcome_at"] = (
            _parse_dt((cancellation or {}).get("at") if isinstance(cancellation, dict) else None)
            or _status_history_at(latest_canceled, _CANCELED_ORDER_STATUSES)
            or _parse_dt(latest_canceled.get("updated_at"))
            or updated_at
        )
        supplier_unit = _valid_price(chosen.get("price"))
        if supplier_gid and supplier_unit is not None:
            store_prices[supplier_gid] = supplier_unit
            other_prices = sorted(p for og, p in store_prices.items() if og != supplier_gid)
            rec["other_prices"] = other_prices
            rec["other_offers_count"] = len(other_prices)
            rec["your_rank"] = 1 + sum(1 for p in other_prices if p < supplier_unit)
            if len(store_prices) >= 2:
                med = statistics.median(store_prices.values())
                if med > 0:
                    rec["price_index"] = round(supplier_unit / med, 4)
        rec["quotes_count"] = len(store_prices)
        rec["delivery"] = _extract_delivery(latest_canceled)
    else:
        rec["quotes_count"] = len(store_prices)
        all_non_draft = []
        for off in (offers or []):
            if _status_val(off.get("status")) != "Pending_Changes":
                all_non_draft.append(off)
        for arch in (archived_offers or []):
            discard = arch.get("discard")
            if isinstance(discard, dict) and discard.get("reason") == "part_removed":
                if _status_val(discard.get("previous_status")) != "Pending_Changes":
                    all_non_draft.append({**arch, "status": discard.get("previous_status")})

        validated: List[Tuple[Dict[str, Any], datetime, bool]] = []
        workshop_pending: List[Dict[str, Any]] = []

        for off in all_non_draft:
            st = _status_val(off.get("status"))
            oid = _str_id(off.get("_id") or off.get("id"))
            has_val_notif = any(
                _str_id((n.get("metaData") or {}).get("offerId")) == oid
                and _str_id(n.get("ownerGroup")) == commissioner_gid
                and _status_val(n.get("type")) == "OFFER_CREATED"
                for n in (notifications or [])
            )
            if st in {"Pending_Approval", "Created", "Selected"} or off.get("discarded_by_commissioner") is True or has_val_notif:
                val_at, est = _commission_validation_ts(off, commissioner_gid, notifications, created_at)
                validated.append((off, val_at, est))
            elif st == "Workshop_Approval_Pending":
                workshop_pending.append(off)

        if validated and all(off.get("discarded_by_commissioner") is True for off, _, _ in validated):
            rec["outcome"] = "discarded"
            rec["outcome_at"] = max((_parse_dt(off.get("updatedAt")) or updated_at) for off, _, _ in validated)
        elif validated:
            earliest_off, val_at, wait_est = min(validated, key=lambda item: item[1])
            deadline = created_at + timedelta(days=not_ordered_days)
            if is_closed or now >= deadline:
                outcome_at = updated_at if is_closed else deadline
                rec["outcome"] = "lost_waiting_price"
                rec["outcome_at"] = outcome_at
                rec["wait_minutes"] = round(max((outcome_at - val_at).total_seconds() / 60.0, 0.0), 1)
                rec["wait_estimated"] = wait_est
            else:
                rec["outcome"] = "open"
                rec["outcome_at"] = None
                rec["wait_minutes"] = round(max((now - val_at).total_seconds() / 60.0, 0.0), 1)
                rec["wait_estimated"] = wait_est
        elif workshop_pending:
            deadline = created_at + timedelta(days=not_ordered_days)
            if is_closed or now >= deadline:
                rec["outcome"] = "not_validated"
                rec["outcome_at"] = updated_at if is_closed else deadline
            else:
                rec["outcome"] = "open"
                rec["outcome_at"] = None
        else:
            deadline = created_at + timedelta(hours=no_offers_hours)
            if is_closed or now >= deadline:
                rec["outcome"] = "no_offers"
                rec["outcome_at"] = updated_at if is_closed else deadline
            else:
                rec["outcome"] = "open"
                rec["outcome_at"] = None

    rec["search_text"] = normalize_search_text(
        part["name"],
        vehicle["maker"],
        vehicle["model"],
        vehicle["year"],
        taller_name,
        supplier_name,
    )
    return rec


def _callcenter_approval_ts(
    offer_id: str,
    offer_doc: Dict[str, Any],
    notifications: Optional[Iterable[Dict[str, Any]]],
    fallback_dt: datetime,
) -> Tuple[datetime, bool]:
    explicit = _parse_dt(offer_doc.get("approved_at"))
    if explicit is not None:
        return explicit, False
    if offer_id and notifications:
        matches: List[datetime] = []
        for notif in notifications:
            meta = notif.get("metaData") or {}
            if _str_id(meta.get("offerId")) != offer_id:
                continue
            if _status_val(notif.get("type")) != "CALLCENTER_OFFER_APPROVAL_APPROVED":
                continue
            dt = _notif_dt(notif)
            if dt is not None:
                matches.append(dt)
        if matches:
            return min(matches), False
    return _parse_dt(offer_doc.get("updatedAt")) or fallback_dt, True


def classify_callcenter_offer(
    offer: Dict[str, Any],
    request: Optional[Dict[str, Any]],
    sibling_orders: List[Dict[str, Any]],
    notifications: List[Dict[str, Any]],
    settings: Any,
    now: datetime,
    is_archived: bool = False,
    *,
    group_names: Optional[Dict[str, str]] = None,
    actor_names: Optional[Dict[str, str]] = None,
    category_names: Optional[Dict[int, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Classify one call-center posted offer (`cc:{offer_id}`) without storing buyer identity."""
    cc_raw = offer.get("call_center_that_posted_offer")
    cc_group_id = _str_id(cc_raw.get("_id") or cc_raw.get("id")) if isinstance(cc_raw, dict) else _str_id(cc_raw)
    offer_id = _str_id(offer.get("_id") or offer.get("id"))
    if not cc_group_id or not offer_id:
        return None

    offer_status = _status_val(offer.get("status"))
    withdrawal = offer.get("withdrawal") if is_archived else None
    discard = offer.get("discard") if is_archived else None
    if offer_status == "Pending_Changes" and not is_archived:
        return None
    if isinstance(withdrawal, dict) and _status_val(withdrawal.get("previous_status")) == "Pending_Changes":
        return None
    if isinstance(discard, dict) and _status_val(discard.get("previous_status")) == "Pending_Changes":
        return None

    effective_status = offer_status
    if is_archived:
        if isinstance(withdrawal, dict) and withdrawal.get("previous_status"):
            effective_status = _status_val(withdrawal.get("previous_status"))
        elif isinstance(discard, dict) and discard.get("previous_status"):
            effective_status = _status_val(discard.get("previous_status"))

    not_ordered_days = int(_setting(settings, "not_ordered_days", 7))
    req = request or {}
    request_id = _str_id(req.get("_id") or req.get("id") or offer.get("request_id")) or None
    req_created_at = _parse_dt(req.get("createdAt")) or _parse_dt(offer.get("createdAt")) or now
    created_at = _parse_dt(offer.get("createdAt")) or req_created_at
    updated_at = _parse_dt(offer.get("updatedAt")) or created_at
    specific_order_uid = _str_id(req.get("specific_order_uid")) or None
    vehicle_id = _str_id(req.get("vehicleId")) or None
    part = _extract_part(req, category_names)
    qty = part["quantity"]
    vehicle = _extract_vehicle(req.get("vehicleInformation"))

    store_group_id = _str_id(offer.get("group_id")) or None
    store_name = _resolve_group_name(store_group_id, offer.get("group_info"), sibling_orders, group_names)
    actor_uid = _str_id(offer.get("call_center_user_that_posted_offer") or offer.get("user_uid")) or None
    actor_name = _resolve_actor_name(actor_uid, actor_names)

    sent_at, sent_at_estimated = _resolve_offer_sent_at(offer_id, offer, notifications, created_at)
    response_minutes = round(max((sent_at - req_created_at).total_seconds() / 60.0, 0.0), 1)

    unit_price = _valid_price(offer.get("price"))
    has_price = unit_price is not None and unit_price > 0.0

    own_orders = [o for o in (sibling_orders or []) if _str_id((o.get("offer") or {}).get("_id")) == offer_id]
    own_active_order = _latest_order([o for o in own_orders if _status_val(o.get("status")) not in _CANCELED_ORDER_STATUSES])
    own_canceled_order = _latest_order([o for o in own_orders if _status_val(o.get("status")) in _CANCELED_ORDER_STATUSES])
    other_active_order = _latest_order([
        o for o in (sibling_orders or [])
        if _str_id((o.get("offer") or {}).get("_id")) != offer_id
        and _status_val(o.get("status")) not in _CANCELED_ORDER_STATUSES
    ])

    req_status = _status_val(req.get("status"))
    req_closed = bool(req and (req.get("isActive") is False or req.get("removed") or req_status in {"No_Inventory", "Rejected"}))
    deadline = req_created_at + timedelta(days=not_ordered_days)
    expired_7d = now >= deadline

    approved_at, approval_est = _callcenter_approval_ts(offer_id, offer, notifications, updated_at)

    # STRICT PRIVACY: never store buyer identity on callcenter records
    rec = _base_record(
        record_id=f"cc:{offer_id}",
        side="callcenter",
        group_id=cc_group_id,
        counterpart_group_id=None,
        counterpart_name="",
        source="marketplace",
        request_id=request_id,
        specific_order_uid=specific_order_uid,
        folio_id=None,
        folio_code=None,
        piece_id=None,
        offer_id=offer_id,
        order_id=None,
        vehicle_id=vehicle_id,
        part=dict(part),
        vehicle=dict(vehicle),
        created_at=created_at,
        updated_at=updated_at,
        now=now,
    )
    rec["store_group_id"] = store_group_id
    rec["store_name"] = store_name
    rec["actor_uid"] = actor_uid
    rec["actor_name"] = actor_name
    rec["your_unit_price"] = unit_price
    rec["has_price"] = has_price
    rec["sent_at"] = sent_at
    rec["sent_at_estimated"] = sent_at_estimated
    rec["response_minutes"] = response_minutes

    if isinstance(withdrawal, dict):
        rec["outcome"] = "withdrawn"
        rec["outcome_at"] = _parse_dt(withdrawal.get("at")) or updated_at
    elif own_active_order is not None:
        rec["outcome"] = "sold"
        rec["outcome_at"] = _parse_dt(own_active_order.get("created_at")) or updated_at
        rec["order_id"] = _str_id(own_active_order.get("_id")) or None
        chosen = own_active_order.get("offer") or {}
        ord_price = _valid_price(chosen.get("price"))
        if ord_price is not None:
            rec["your_unit_price"] = ord_price
            rec["has_price"] = True
            rec["amount"] = round(ord_price * qty, 2)
        elif has_price:
            rec["amount"] = round(unit_price * qty, 2)
        rec["approval_wait_minutes"] = round(max((approved_at - sent_at).total_seconds() / 60.0, 0.0), 1)
        rec["approval_wait_estimated"] = approval_est
        rec["delivery"] = _extract_delivery(own_active_order)
    elif own_canceled_order is not None:
        rec["outcome"] = "canceled"
        cancellation = own_canceled_order.get("cancellation")
        rec["outcome_at"] = (
            _parse_dt((cancellation or {}).get("at") if isinstance(cancellation, dict) else None)
            or _status_history_at(own_canceled_order, _CANCELED_ORDER_STATUSES)
            or _parse_dt(own_canceled_order.get("updated_at"))
            or updated_at
        )
        rec["order_id"] = _str_id(own_canceled_order.get("_id")) or None
        rec["delivery"] = _extract_delivery(own_canceled_order)
    elif effective_status == "Rejected":
        rec["outcome"] = "discarded_by_store"
        rec["outcome_at"] = updated_at
    elif effective_status == "Pending_Approval":
        if other_active_order is not None or req_closed or expired_7d:
            rec["outcome"] = "expired_waiting_approval"
            if other_active_order is not None:
                outcome_at = _parse_dt(other_active_order.get("created_at")) or updated_at
            elif req_closed:
                outcome_at = _parse_dt(req.get("updatedAt")) or updated_at
            else:
                outcome_at = deadline
            rec["outcome_at"] = outcome_at
            rec["approval_wait_minutes"] = round(max((outcome_at - sent_at).total_seconds() / 60.0, 0.0), 1)
            rec["approval_wait_estimated"] = sent_at_estimated
        else:
            rec["outcome"] = "pending_approval"
            rec["outcome_at"] = None
            rec["approval_wait_minutes"] = round(max((now - sent_at).total_seconds() / 60.0, 0.0), 1)
            rec["approval_wait_estimated"] = sent_at_estimated
    else:
        # Approved (Created / Selected / No_Inventory without live order)
        rec["approval_wait_minutes"] = round(max((approved_at - sent_at).total_seconds() / 60.0, 0.0), 1)
        rec["approval_wait_estimated"] = approval_est
        if other_active_order is not None or req_closed or expired_7d:
            rec["outcome"] = "approved_not_sold"
            if other_active_order is not None:
                rec["outcome_at"] = _parse_dt(other_active_order.get("created_at")) or updated_at
            elif req_closed:
                rec["outcome_at"] = _parse_dt(req.get("updatedAt")) or updated_at
            else:
                rec["outcome_at"] = deadline
        else:
            rec["outcome"] = "open"
            rec["outcome_at"] = None

    # Exclude buyer identity completely from search_text
    rec["search_text"] = normalize_search_text(
        part["name"],
        vehicle["maker"],
        vehicle["model"],
        vehicle["year"],
        store_name,
        actor_name,
        offer_id,
    )
    return rec
