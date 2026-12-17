"""Background projector for Actividad: incremental, full, single-group, daily rollups, and market stats."""

from __future__ import annotations

import math
import statistics
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import ObjectId

from app.repositories import ActivityRepository as repo
from app.schemas.Activity import (
    CLASSIFIER_VERSION,
    ActivitySettings,
)
from app.services.activity.classifier import (
    _parse_dt,
    _str_id,
    classify_buying,
    classify_callcenter_offer,
    classify_commission,
    classify_folio_piece,
    classify_selling,
)

MEXICO_TZ = ZoneInfo("America/Mexico_City")
MAX_DAILY_SAMPLES = 512
EARTH_RADIUS_KM = 6378.137

_RELEVANT_NOTIFICATION_TYPES = (
    "OFFER_CREATED",
    "WORKSHOP_PENDING_APPROVAL",
    "OFFER_APPROVAL_REQUEST",
    "CALLCENTER_OFFER_APPROVAL_APPROVED",
)

_WIN_RATE_OUTCOMES = frozenset({
    "won",
    "lost_price",
    "lost_other",
    "lost_late",
    "buyer_no_order",
    "canceled_by_you",
    "canceled_by_buyer",
})

_WON_CAT_OUTCOMES = frozenset({"won", "bought", "closed", "sold"})
_DISCARDED_CAT_OUTCOMES = frozenset({"discarded", "discarded_by_store"})


def _utc(dt: Optional[datetime] = None) -> datetime:
    val = dt or datetime.now(timezone.utc)
    if val.tzinfo is None:
        return val.replace(tzinfo=timezone.utc)
    return val.astimezone(timezone.utc)


def _mexico_day(dt: datetime) -> str:
    return _utc(dt).astimezone(MEXICO_TZ).strftime("%Y-%m-%d")


def _day_utc_bounds(days: Sequence[str]) -> Tuple[datetime, datetime]:
    dates = sorted(days)
    y1, m1, d1 = (int(x) for x in dates[0].split("-"))
    y2, m2, d2 = (int(x) for x in dates[-1].split("-"))
    start_local = datetime(y1, m1, d1, 0, 0, 0, tzinfo=MEXICO_TZ)
    end_local = datetime(y2, m2, d2, 0, 0, 0, tzinfo=MEXICO_TZ) + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _id_variants(ids: Iterable[str]) -> List[Any]:
    out: List[Any] = []
    seen: Set[str] = set()
    for raw in ids:
        sid = _str_id(raw)
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append(sid)
        if ObjectId.is_valid(sid):
            out.append(ObjectId(sid))
    return out


def _nested_get(doc: Dict[str, Any], dotted_field: str) -> Any:
    cur: Any = doc
    for part in dotted_field.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _mixed_date_or(fields: Sequence[str], wm: datetime, include_id: bool = True) -> Dict[str, Any]:
    """Indexed $or matching BSON datetime, ISO T...Z, space UTC string, and ObjectId time."""
    wm_utc = _utc(wm)
    iso_wm = wm_utc.strftime("%Y-%m-%dT%H:%M:%S")
    space_wm = wm_utc.strftime("%Y-%m-%d %H:%M:%S")
    clauses: List[Dict[str, Any]] = []
    for field in fields:
        clauses.append({field: {"$gte": wm_utc}})
        clauses.append({field: {"$gte": iso_wm}})
        clauses.append({field: {"$gte": space_wm}})
    if include_id:
        floor_dt = wm_utc if wm_utc.year >= 1970 else datetime(1970, 1, 1, tzinfo=timezone.utc)
        clauses.append({"_id": {"$gte": ObjectId.from_datetime(floor_dt)}})
    return {"$or": clauses}


def _doc_matches_wm(doc: Dict[str, Any], fields: Sequence[str], wm: datetime) -> bool:
    wm_utc = _utc(wm)
    for field in fields:
        dt = _parse_dt(_nested_get(doc, field))
        if dt is not None and dt >= wm_utc:
            return True
    oid = doc.get("_id")
    if isinstance(oid, ObjectId):
        gen = _utc(oid.generation_time)
        if gen >= wm_utc:
            return True
    return False


def downsample_sorted(values: Sequence[float], max_len: int = MAX_DAILY_SAMPLES) -> List[float]:
    """Sort values ascending and deterministically stride-downsample to at most `max_len`."""
    if not values:
        return []
    cleaned = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    n = len(cleaned)
    if n <= max_len:
        return cleaned
    if max_len <= 1:
        return [cleaned[0]]
    step = (n - 1) / (max_len - 1)
    return [cleaned[round(i * step)] for i in range(max_len)]


def _percentile(sorted_vals: Sequence[float], p: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    idx = (n - 1) * p
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = idx - lo
    return float(sorted_vals[lo]) + frac * (float(sorted_vals[hi]) - float(sorted_vals[lo]))


def is_valid_geojson_point(location: Any) -> bool:
    if not isinstance(location, dict):
        return False
    if location.get("type") != "Point":
        return False
    coords = location.get("coordinates")
    if not isinstance(coords, (list, tuple)) or len(coords) != 2:
        return False
    lon, lat = coords[0], coords[1]
    if isinstance(lon, bool) or isinstance(lat, bool):
        return False
    if not isinstance(lon, (int, float)) or not isinstance(lat, (int, float)):
        return False
    lon_f, lat_f = float(lon), float(lat)
    if not (math.isfinite(lon_f) and math.isfinite(lat_f)):
        return False
    return -180.0 <= lon_f <= 180.0 and -90.0 <= lat_f <= 90.0


def _haversine_km(coords_a: Sequence[float], coords_b: Sequence[float]) -> float:
    lon1, lat1 = math.radians(float(coords_a[0])), math.radians(float(coords_a[1]))
    lon2, lat2 = math.radians(float(coords_b[0])), math.radians(float(coords_b[1]))
    dlon = lon2 - lon1
    dlat = lat2 - lat1
    a = math.sin(dlat / 2.0) ** 2 + math.cos(lat1) * math.cos(lat2) * (math.sin(dlon / 2.0) ** 2)
    c = 2.0 * math.asin(min(1.0, math.sqrt(a)))
    return EARTH_RADIUS_KM * c


# ---------------------------------------------------------------------------
# Reference data batch loaders (group names, actor names)
# ---------------------------------------------------------------------------


def _load_group_names(db, group_ids: Iterable[str]) -> Dict[str, str]:
    variants = _id_variants(group_ids)
    if not variants:
        return {}
    names: Dict[str, str] = {}
    for doc in db["groups"].find({"_id": {"$in": variants}}, {"_id": 1, "name": 1}):
        gid = _str_id(doc.get("_id"))
        if gid and doc.get("name"):
            names[gid] = str(doc["name"]).strip()
    return names


def _load_actor_names(db, actor_uids: Iterable[str]) -> Dict[str, str]:
    uids = sorted({_str_id(u) for u in actor_uids if _str_id(u)})
    if not uids:
        return {}
    names: Dict[str, str] = {}
    for doc in db["Users"].find({"uid": {"$in": uids}}, {"uid": 1, "name": 1, "lastName": 1}):
        uid = _str_id(doc.get("uid"))
        if not uid:
            continue
        first = str(doc.get("name") or "").strip()
        last = str(doc.get("lastName") or "").strip()
        full = f"{first} {last}".strip() if last and last not in first else first
        if full:
            names[uid] = full
    return names


def _extract_group_ids_from_sources(
    requests: Sequence[Dict[str, Any]],
    offers: Sequence[Dict[str, Any]],
    archived_offers: Sequence[Dict[str, Any]],
    orders: Sequence[Dict[str, Any]],
    folios: Sequence[Dict[str, Any]],
) -> Set[str]:
    gids: Set[str] = set()
    for req in requests:
        for key in ("creatorGroup", "commissioner_group"):
            val = _str_id(req.get(key))
            if val:
                gids.add(val)
        for key in ("subscribedSellers", "subscribedFollowers"):
            for g in req.get(key) or []:
                val = _str_id(g)
                if val:
                    gids.add(val)
    for off in (*offers, *archived_offers):
        val = _str_id(off.get("group_id"))
        if val:
            gids.add(val)
        cc = off.get("call_center_that_posted_offer")
        cc_id = _str_id(cc.get("_id") or cc.get("id")) if isinstance(cc, dict) else _str_id(cc)
        if cc_id:
            gids.add(cc_id)
    for ord_doc in orders:
        for val in (
            ord_doc.get("group"),
            (ord_doc.get("offer") or {}).get("group_id"),
            (ord_doc.get("part_request") or {}).get("creatorGroup"),
        ):
            sid = _str_id(val)
            if sid:
                gids.add(sid)
    for folio in folios:
        val = _str_id(folio.get("origin_group_id"))
        if val:
            gids.add(val)
        cust_gid = _str_id((folio.get("customer") or {}).get("group_id"))
        if cust_gid:
            gids.add(cust_gid)
    return gids


def _extract_actor_uids_from_sources(
    requests: Sequence[Dict[str, Any]],
    offers: Sequence[Dict[str, Any]],
    archived_offers: Sequence[Dict[str, Any]],
    folios: Sequence[Dict[str, Any]],
) -> Set[str]:
    uids: Set[str] = set()
    for req in requests:
        val = _str_id(req.get("creatorUser"))
        if val:
            uids.add(val)
    for off in (*offers, *archived_offers):
        for key in ("user_uid", "call_center_user_that_posted_offer"):
            val = _str_id(off.get(key))
            if val:
                uids.add(val)
    for folio in folios:
        val = _str_id(folio.get("creator_user"))
        if val:
            uids.add(val)
    return uids


# ---------------------------------------------------------------------------
# Batch projection helpers
# ---------------------------------------------------------------------------


def _stamp_record(rec: Dict[str, Any], run_id: str, now: datetime) -> Dict[str, Any]:
    rec["run_id"] = run_id
    rec["projected_at"] = now
    rec["classifier_version"] = CLASSIFIER_VERSION
    return rec


def _project_request_docs(
    db,
    requests: Sequence[Dict[str, Any]],
    settings: ActivitySettings,
    now: datetime,
    run_id: str,
    *,
    only_group_id: Optional[str] = None,
    seen_offer_ids: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    if not requests:
        return []

    req_ids = [_str_id(r.get("_id") or r.get("id")) for r in requests]
    req_ids = [rid for rid in req_ids if rid]
    if not req_ids:
        return []

    req_variants = _id_variants(req_ids)
    spec_uids = sorted({_str_id(r.get("specific_order_uid")) for r in requests if _str_id(r.get("specific_order_uid"))})

    offers = list(db["Offers"].find({"request_id": {"$in": req_variants}}))
    archived = list(db["OffersArchive"].find({"request_id": {"$in": req_variants}}))
    statuses = list(db["RequestStatusByGroup"].find({"request_id": {"$in": req_variants}}))

    orders_or: List[Dict[str, Any]] = [
        {"part_request._id": {"$in": req_variants}},
        {"offer.request_id": {"$in": req_variants}},
    ]
    orders = list(db["Orders"].find({"$or": orders_or}))

    invite_or: List[Dict[str, Any]] = [{"request_id": {"$in": req_variants}}]
    if spec_uids:
        invite_or.append({"parent_request_id": {"$in": spec_uids}})
    invites = list(db["PartRequestInvites"].find({"$or": invite_or}))

    offer_ids: List[str] = []
    for off in (*offers, *archived):
        oid = _str_id(off.get("_id") or off.get("id"))
        if oid:
            offer_ids.append(oid)
            if seen_offer_ids is not None:
                seen_offer_ids.add(oid)

    notifs: List[Dict[str, Any]] = []
    if offer_ids:
        notifs = list(
            db["notifications"].find(
                {
                    "metaData.offerId": {"$in": list(set(offer_ids))},
                    "type": {"$in": list(_RELEVANT_NOTIFICATION_TYPES)},
                }
            )
        )

    group_names = _load_group_names(
        db, _extract_group_ids_from_sources(requests, offers, archived, orders, ())
    )
    actor_names = _load_actor_names(
        db, _extract_actor_uids_from_sources(requests, offers, archived, ())
    )

    offers_by_req: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for o in offers:
        rid = _str_id(o.get("request_id"))
        if rid:
            offers_by_req[rid].append(o)

    arch_by_req: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for a in archived:
        rid = _str_id(a.get("request_id"))
        if rid:
            arch_by_req[rid].append(a)

    statuses_by_req: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for s in statuses:
        rid = _str_id(s.get("request_id"))
        if rid:
            statuses_by_req[rid].append(s)

    orders_by_req: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for ord_doc in orders:
        rid = _str_id((ord_doc.get("part_request") or {}).get("_id") or (ord_doc.get("offer") or {}).get("request_id"))
        if rid:
            orders_by_req[rid].append(ord_doc)

    notifs_by_offer: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for n in notifs:
        oid = _str_id((n.get("metaData") or {}).get("offerId"))
        if oid:
            notifs_by_offer[oid].append(n)

    out: List[Dict[str, Any]] = []
    for req in requests:
        rid = _str_id(req.get("_id") or req.get("id"))
        if not rid:
            continue
        r_offers = offers_by_req.get(rid, [])
        r_arch = arch_by_req.get(rid, [])
        r_statuses = statuses_by_req.get(rid, [])
        r_orders = orders_by_req.get(rid, [])
        r_spec_uid = _str_id(req.get("specific_order_uid"))
        r_invites = [
            inv
            for inv in invites
            if _str_id(inv.get("request_id")) == rid
            or (r_spec_uid and _str_id(inv.get("parent_request_id")) == r_spec_uid)
        ]
        r_offer_ids = {_str_id(o.get("_id") or o.get("id")) for o in (*r_offers, *r_arch)}
        r_notifs: List[Dict[str, Any]] = []
        for oid in r_offer_ids:
            r_notifs.extend(notifs_by_offer.get(oid, []))

        sell_recs = classify_selling(
            req,
            r_offers,
            r_arch,
            r_statuses,
            r_orders,
            r_notifs,
            r_invites,
            settings,
            now,
            group_names=group_names,
            actor_names=actor_names,
        )
        buy_recs = classify_buying(
            req,
            r_offers,
            r_arch,
            r_orders,
            r_notifs,
            settings,
            now,
            group_names=group_names,
            actor_names=actor_names,
        )
        out.extend(sell_recs)
        out.extend(buy_recs)

        if _str_id(req.get("commissioner_group")):
            com_rec = classify_commission(
                req,
                r_offers,
                r_arch,
                r_orders,
                r_notifs,
                settings,
                now,
                group_names=group_names,
                actor_names=actor_names,
            )
            if com_rec is not None:
                out.append(com_rec)

        for off in r_offers:
            if off.get("call_center_that_posted_offer"):
                cc_rec = classify_callcenter_offer(
                    off,
                    req,
                    r_orders,
                    r_notifs,
                    settings,
                    now,
                    is_archived=False,
                    group_names=group_names,
                    actor_names=actor_names,
                )
                if cc_rec is not None:
                    out.append(cc_rec)

        for arch in r_arch:
            if arch.get("call_center_that_posted_offer"):
                cc_rec = classify_callcenter_offer(
                    arch,
                    req,
                    r_orders,
                    r_notifs,
                    settings,
                    now,
                    is_archived=True,
                    group_names=group_names,
                    actor_names=actor_names,
                )
                if cc_rec is not None:
                    out.append(cc_rec)

    if only_group_id:
        out = [r for r in out if r.get("group_id") == only_group_id]

    for rec in out:
        _stamp_record(rec, run_id, now)
    return out


def _project_standalone_callcenter_offers(
    db,
    offers: Sequence[Tuple[Dict[str, Any], bool]],
    settings: ActivitySettings,
    now: datetime,
    run_id: str,
    *,
    only_group_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    if not offers:
        return []
    offer_ids = [_str_id(o.get("_id") or o.get("id")) for o, _ in offers]
    offer_ids = [oid for oid in offer_ids if oid]
    if not offer_ids:
        return []

    offer_variants = _id_variants(offer_ids)
    orders = list(db["Orders"].find({"offer._id": {"$in": offer_variants}}))
    notifs = list(
        db["notifications"].find(
            {
                "metaData.offerId": {"$in": list(set(offer_ids))},
                "type": {"$in": list(_RELEVANT_NOTIFICATION_TYPES)},
            }
        )
    )

    just_offers = [o for o, _ in offers]
    group_names = _load_group_names(
        db, _extract_group_ids_from_sources((), just_offers, (), orders, ())
    )
    actor_names = _load_actor_names(
        db, _extract_actor_uids_from_sources((), just_offers, (), ())
    )

    orders_by_offer: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for ord_doc in orders:
        oid = _str_id((ord_doc.get("offer") or {}).get("_id"))
        if oid:
            orders_by_offer[oid].append(ord_doc)

    notifs_by_offer: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for n in notifs:
        oid = _str_id((n.get("metaData") or {}).get("offerId"))
        if oid:
            notifs_by_offer[oid].append(n)

    out: List[Dict[str, Any]] = []
    for off, is_arch in offers:
        oid = _str_id(off.get("_id") or off.get("id"))
        cc_rec = classify_callcenter_offer(
            off,
            None,
            orders_by_offer.get(oid, []),
            notifs_by_offer.get(oid, []),
            settings,
            now,
            is_archived=is_arch,
            group_names=group_names,
            actor_names=actor_names,
        )
        if cc_rec is not None:
            if only_group_id and cc_rec.get("group_id") != only_group_id:
                continue
            out.append(_stamp_record(cc_rec, run_id, now))
    return out


def _project_folio_docs(
    db,
    folios: Sequence[Dict[str, Any]],
    settings: ActivitySettings,
    now: datetime,
    run_id: str,
    *,
    only_group_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    if not folios:
        return []
    folio_ids = [_str_id(f.get("_id") or f.get("id")) for f in folios]
    folio_ids = [fid for fid in folio_ids if fid]
    if not folio_ids:
        return []

    folio_variants = _id_variants(folio_ids)
    order_ids: List[str] = []
    for f in folios:
        for oid in f.get("order_ids") or []:
            sid = _str_id(oid)
            if sid:
                order_ids.append(sid)
        for piece in f.get("pieces") or []:
            if isinstance(piece, dict):
                sid = _str_id((piece.get("order") or {}).get("order_doc_id"))
                if sid:
                    order_ids.append(sid)

    order_or: List[Dict[str, Any]] = [
        {"mostrador_folio_id": {"$in": folio_variants}},
        {"offer.mostrador_folio_id": {"$in": folio_variants}},
        {"part_request.mostrador_folio_id": {"$in": folio_variants}},
    ]
    if order_ids:
        order_or.append({"_id": {"$in": _id_variants(order_ids)}})

    linked_orders = list(db["Orders"].find({"$or": order_or}))
    group_names = _load_group_names(
        db, _extract_group_ids_from_sources((), (), (), linked_orders, folios)
    )
    actor_names = _load_actor_names(
        db, _extract_actor_uids_from_sources((), (), (), folios)
    )

    orders_by_folio: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    orders_by_id: Dict[str, Dict[str, Any]] = {}
    for ord_doc in linked_orders:
        oid = _str_id(ord_doc.get("_id"))
        if oid:
            orders_by_id[oid] = ord_doc
        fid = _str_id(
            ord_doc.get("mostrador_folio_id")
            or (ord_doc.get("offer") or {}).get("mostrador_folio_id")
            or (ord_doc.get("part_request") or {}).get("mostrador_folio_id")
        )
        if fid:
            orders_by_folio[fid].append(ord_doc)

    out: List[Dict[str, Any]] = []
    for folio in folios:
        fid = _str_id(folio.get("_id") or folio.get("id"))
        if not fid:
            continue
        f_orders_map: Dict[str, Dict[str, Any]] = {}
        for o in orders_by_folio.get(fid, []):
            f_orders_map[_str_id(o.get("_id"))] = o
        for oid in folio.get("order_ids") or []:
            sid = _str_id(oid)
            if sid and sid in orders_by_id:
                f_orders_map[sid] = orders_by_id[sid]
        for piece in folio.get("pieces") or []:
            if isinstance(piece, dict):
                sid = _str_id((piece.get("order") or {}).get("order_doc_id"))
                if sid and sid in orders_by_id:
                    f_orders_map[sid] = orders_by_id[sid]
        f_orders = list(f_orders_map.values())

        for piece in folio.get("pieces") or []:
            if not isinstance(piece, dict):
                continue
            recs = classify_folio_piece(
                folio,
                piece,
                f_orders,
                settings,
                now,
                group_names=group_names,
                actor_names=actor_names,
            )
            for rec in recs:
                if only_group_id and rec.get("group_id") != only_group_id:
                    continue
                out.append(_stamp_record(rec, run_id, now))
    return out


# ---------------------------------------------------------------------------
# ActivityDaily rollup builder
# ---------------------------------------------------------------------------


def build_daily_docs(records: Iterable[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    """Aggregate ActivityRecords into ActivityDaily documents, skipping removed=True records."""
    now_utc = _utc(now)
    buckets: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)

    for rec in records:
        if rec.get("removed") is True:
            continue
        gid = _str_id(rec.get("group_id"))
        side = rec.get("side")
        created_at = _parse_dt(rec.get("created_at"))
        if not gid or not side or created_at is None:
            continue
        day = _mexico_day(created_at)
        buckets[(gid, side, day)].append(rec)

    daily_docs: List[Dict[str, Any]] = []
    for (gid, side, day), recs in sorted(buckets.items()):
        outcomes: Dict[str, int] = defaultdict(int)
        mostrador_count = 0
        sold = 0.0
        spent = 0.0
        saved = 0.0
        savings_eligible_count = 0
        bought_count = 0
        commission = 0.0
        taller_paid = 0.0
        supplier_cost = 0.0
        cc_sales = 0.0
        lost_price_gap_sum = 0.0
        lost_price_count = 0

        resp_samples: List[float] = []
        first_offer_samples: List[float] = []
        approval_wait_samples: List[float] = []
        wait_closed_samples: List[float] = []
        wait_lost_samples: List[float] = []

        cat_acc: Dict[str, Dict[str, Any]] = {}

        for rec in recs:
            outcome = rec.get("outcome") or "open"
            outcomes[outcome] += 1
            if rec.get("source") == "mostrador":
                mostrador_count += 1

            amount = rec.get("amount")
            if side == "sell" and outcome == "won" and isinstance(amount, (int, float)):
                sold += float(amount)
            elif side == "buy" and outcome == "bought":
                bought_count += 1
                if isinstance(amount, (int, float)):
                    spent += float(amount)
                sv = rec.get("saved_amount")
                if isinstance(sv, (int, float)):
                    saved += float(sv)
                    savings_eligible_count += 1
            elif side == "commission" and outcome == "closed":
                if isinstance(rec.get("commission_amount"), (int, float)):
                    commission += float(rec["commission_amount"])
                if isinstance(rec.get("taller_paid"), (int, float)):
                    taller_paid += float(rec["taller_paid"])
                if isinstance(rec.get("supplier_cost"), (int, float)):
                    supplier_cost += float(rec["supplier_cost"])
            elif side == "callcenter" and outcome == "sold" and isinstance(amount, (int, float)):
                cc_sales += float(amount)

            if side == "sell" and outcome == "lost_price":
                yp = rec.get("your_unit_price")
                wp = rec.get("winning_unit_price")
                if isinstance(yp, (int, float)) and isinstance(wp, (int, float)) and yp > wp:
                    lost_price_gap_sum += float(yp) - float(wp)
                    lost_price_count += 1

            rm = rec.get("response_minutes")
            if isinstance(rm, (int, float)) and math.isfinite(float(rm)):
                resp_samples.append(float(rm))
            fom = rec.get("first_offer_minutes")
            if isinstance(fom, (int, float)) and math.isfinite(float(fom)):
                first_offer_samples.append(float(fom))
            awm = rec.get("approval_wait_minutes")
            if isinstance(awm, (int, float)) and math.isfinite(float(awm)):
                approval_wait_samples.append(float(awm))
            wm = rec.get("wait_minutes")
            if side == "commission" and isinstance(wm, (int, float)) and math.isfinite(float(wm)):
                if outcome == "closed":
                    wait_closed_samples.append(float(wm))
                elif outcome == "lost_waiting_price":
                    wait_lost_samples.append(float(wm))

            part = rec.get("part") or {}
            cat_id = int(part.get("categoria_id") or 0)
            cat_key = str(cat_id)
            cat_name = str(part.get("categoria_name") or ("Otras" if cat_id == 0 else f"Categoría {cat_id}"))
            entry = cat_acc.get(cat_key)
            if entry is None:
                entry = {
                    "name": cat_name,
                    "count": 0,
                    "won": 0,
                    "lost_price": 0,
                    "cannot_supply": 0,
                    "discarded": 0,
                    "price_index_samples": [],
                    "spend": 0.0,
                    "commission": 0.0,
                    "supplier_cost": 0.0,
                }
                cat_acc[cat_key] = entry

            entry["count"] += 1
            if outcome in _WON_CAT_OUTCOMES:
                entry["won"] += 1
            if outcome == "lost_price":
                entry["lost_price"] += 1
            if outcome == "cannot_supply":
                entry["cannot_supply"] += 1
            if outcome in _DISCARDED_CAT_OUTCOMES:
                entry["discarded"] += 1

            pi = rec.get("price_index")
            if isinstance(pi, (int, float)) and math.isfinite(float(pi)):
                entry["price_index_samples"].append(float(pi))

            if side == "buy" and outcome == "bought" and isinstance(amount, (int, float)):
                entry["spend"] = round(entry["spend"] + float(amount), 2)
            elif side == "commission" and outcome == "closed":
                if isinstance(rec.get("commission_amount"), (int, float)):
                    entry["commission"] = round(entry["commission"] + float(rec["commission_amount"]), 2)
                if isinstance(rec.get("supplier_cost"), (int, float)):
                    entry["supplier_cost"] = round(entry["supplier_cost"] + float(rec["supplier_cost"]), 2)

        for entry in cat_acc.values():
            entry["price_index_samples"] = downsample_sorted(entry["price_index_samples"])

        daily_docs.append(
            {
                "_id": f"{gid}:{side}:{day}",
                "group_id": gid,
                "side": side,
                "day": day,
                "outcomes": dict(outcomes),
                "total_count": len(recs),
                "mostrador_count": mostrador_count,
                "amounts": {
                    "sold": round(sold, 2),
                    "spent": round(spent, 2),
                    "saved": round(saved, 2),
                    "savings_eligible_count": savings_eligible_count,
                    "bought_count": bought_count,
                    "commission": round(commission, 2),
                    "taller_paid": round(taller_paid, 2),
                    "supplier_cost": round(supplier_cost, 2),
                    "cc_sales": round(cc_sales, 2),
                },
                "lost_price_gap_sum": round(lost_price_gap_sum, 2),
                "lost_price_count": lost_price_count,
                "response_minutes_samples": downsample_sorted(resp_samples),
                "first_offer_minutes_samples": downsample_sorted(first_offer_samples),
                "approval_wait_minutes_samples": downsample_sorted(approval_wait_samples),
                "wait_closed_samples": downsample_sorted(wait_closed_samples),
                "wait_lost_samples": downsample_sorted(wait_lost_samples),
                "by_categoria": cat_acc,
                "updated_at": now_utc,
            }
        )

    return daily_docs


def rebuild_daily_for_buckets(
    buckets: Set[Tuple[str, str, str]],
    now: datetime,
) -> Tuple[int, int]:
    """Recompute ActivityDaily documents for touched (group_id, side, day) tuples."""
    if not buckets:
        return 0, 0

    # Read from primary so newly written/deleted ActivityRecords are immediately visible
    # regardless of replica-set replication lag.
    primary_db = repo.get_db()
    by_group_side: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    for gid, side, day in buckets:
        if gid and side and day:
            by_group_side[(gid, side)].add(day)

    all_daily_docs: List[Dict[str, Any]] = []
    expected_ids = {f"{gid}:{side}:{day}" for gid, side, day in buckets if gid and side and day}
    built_ids: Set[str] = set()

    for (gid, side), days in by_group_side.items():
        start_utc, end_utc = _day_utc_bounds(list(days))
        recs = list(
            primary_db[repo.RECORDS].find(
                {
                    "group_id": gid,
                    "side": side,
                    "created_at": {"$gte": start_utc, "$lt": end_utc},
                }
            )
        )
        # Filter to exact touched Mexico City days in case a boundary record is slightly outside
        filtered = [
            r
            for r in recs
            if _parse_dt(r.get("created_at")) is not None
            and _mexico_day(_parse_dt(r.get("created_at"))) in days
        ]
        docs = build_daily_docs(filtered, now)
        for doc in docs:
            built_ids.add(doc["_id"])
        all_daily_docs.extend(docs)

    upserted = repo.upsert_daily_docs(all_daily_docs, chunk_size=200)
    empty_ids = sorted(expected_ids - built_ids)
    deleted = repo.delete_daily_ids(empty_ids) if empty_ids else 0
    return upserted, deleted


# ---------------------------------------------------------------------------
# Incremental projection
# ---------------------------------------------------------------------------


def _collect_buckets(records: Iterable[Dict[str, Any]]) -> Set[Tuple[str, str, str]]:
    out: Set[Tuple[str, str, str]] = set()
    for rec in records:
        gid = _str_id(rec.get("group_id"))
        side = rec.get("side")
        dt = _parse_dt(rec.get("created_at"))
        if gid and side and dt is not None:
            out.add((gid, side, _mexico_day(dt)))
    return out


def _discover_changes(
    read_db,
    wm: datetime,
    settings: ActivitySettings,
    now: datetime,
) -> Tuple[Set[str], Set[str], Set[str], Dict[str, Any]]:
    request_ids: Set[str] = set()
    folio_ids: Set[str] = set()
    offer_ids: Set[str] = set()
    stats: Dict[str, Any] = {"watermark": wm.isoformat()}

    # 1. PartRequests
    pr_docs = [
        d
        for d in read_db["PartRequests"].find(
            _mixed_date_or(["updatedAt"], wm),
            {"_id": 1, "updatedAt": 1, "mostrador_folio_id": 1},
        )
        if _doc_matches_wm(d, ["updatedAt"], wm)
    ]
    for d in pr_docs:
        rid = _str_id(d.get("_id"))
        if rid:
            request_ids.add(rid)
        fid = _str_id(d.get("mostrador_folio_id"))
        if fid:
            folio_ids.add(fid)
    stats["PartRequests"] = {"read": len(pr_docs)}

    # 2. Offers
    off_docs = [
        d
        for d in read_db["Offers"].find(
            _mixed_date_or(["updatedAt"], wm),
            {"_id": 1, "request_id": 1, "updatedAt": 1, "mostrador_folio_id": 1},
        )
        if _doc_matches_wm(d, ["updatedAt"], wm)
    ]
    for d in off_docs:
        rid = _str_id(d.get("request_id"))
        if rid:
            request_ids.add(rid)
        oid = _str_id(d.get("_id"))
        if oid:
            offer_ids.add(oid)
        fid = _str_id(d.get("mostrador_folio_id"))
        if fid:
            folio_ids.add(fid)
    stats["Offers"] = {"read": len(off_docs)}

    # 3. OffersArchive (withdrawal.at AND discard.at AND updatedAt)
    arch_fields = ["withdrawal.at", "discard.at", "updatedAt"]
    arch_docs = [
        d
        for d in read_db["OffersArchive"].find(
            _mixed_date_or(arch_fields, wm),
            {"_id": 1, "request_id": 1, "withdrawal.at": 1, "discard.at": 1, "updatedAt": 1},
        )
        if _doc_matches_wm(d, arch_fields, wm)
    ]
    for d in arch_docs:
        rid = _str_id(d.get("request_id"))
        if rid:
            request_ids.add(rid)
        oid = _str_id(d.get("_id"))
        if oid:
            offer_ids.add(oid)
    stats["OffersArchive"] = {"read": len(arch_docs)}

    # 4. Orders
    ord_docs = [
        d
        for d in read_db["Orders"].find(
            _mixed_date_or(["updated_at"], wm),
            {
                "_id": 1,
                "updated_at": 1,
                "mostrador_folio_id": 1,
                "part_request._id": 1,
                "part_request.mostrador_folio_id": 1,
                "offer.request_id": 1,
                "offer.mostrador_folio_id": 1,
            },
        )
        if _doc_matches_wm(d, ["updated_at"], wm)
    ]
    for d in ord_docs:
        rid = _str_id((d.get("part_request") or {}).get("_id") or (d.get("offer") or {}).get("request_id"))
        if rid:
            request_ids.add(rid)
        fid = _str_id(
            d.get("mostrador_folio_id")
            or (d.get("offer") or {}).get("mostrador_folio_id")
            or (d.get("part_request") or {}).get("mostrador_folio_id")
        )
        if fid:
            folio_ids.add(fid)
    stats["Orders"] = {"read": len(ord_docs)}

    # 5. RequestStatusByGroup
    rs_docs = [
        d
        for d in read_db["RequestStatusByGroup"].find(
            _mixed_date_or(["updatedAt"], wm),
            {"_id": 1, "request_id": 1, "updatedAt": 1},
        )
        if _doc_matches_wm(d, ["updatedAt"], wm)
    ]
    for d in rs_docs:
        rid = _str_id(d.get("request_id"))
        if rid:
            request_ids.add(rid)
    stats["RequestStatusByGroup"] = {"read": len(rs_docs)}

    # 6. MostradorFolios
    folio_docs = [
        d
        for d in read_db["MostradorFolios"].find(
            _mixed_date_or(["updated_at"], wm),
            {"_id": 1, "updated_at": 1},
        )
        if _doc_matches_wm(d, ["updated_at"], wm)
    ]
    for d in folio_docs:
        fid = _str_id(d.get("_id"))
        if fid:
            folio_ids.add(fid)
    stats["MostradorFolios"] = {"read": len(folio_docs)}

    # 7. notifications (offer-sent & callcenter approval notifications)
    notif_query = {
        "metaData.offerId": {"$exists": True, "$ne": None},
        "type": {"$in": list(_RELEVANT_NOTIFICATION_TYPES)},
        **_mixed_date_or(["createdAt"], wm),
    }
    notif_docs = [
        d
        for d in read_db["notifications"].find(notif_query, {"_id": 1, "metaData.offerId": 1, "createdAt": 1})
        if _doc_matches_wm(d, ["createdAt"], wm)
    ]
    notif_offer_ids = {_str_id((d.get("metaData") or {}).get("offerId")) for d in notif_docs}
    notif_offer_ids.discard("")
    if notif_offer_ids:
        variants = _id_variants(notif_offer_ids)
        for col_name in ("Offers", "OffersArchive"):
            for off in read_db[col_name].find({"_id": {"$in": variants}}, {"_id": 1, "request_id": 1}):
                rid = _str_id(off.get("request_id"))
                if rid:
                    request_ids.add(rid)
                oid = _str_id(off.get("_id"))
                if oid:
                    offer_ids.add(oid)
    stats["notifications"] = {"read": len(notif_docs)}

    # 8. Time-crossing scan for open/pending_approval ActivityRecords
    cutoff_48h = now - timedelta(hours=int(settings.no_offers_hours))
    cutoff_7d = now - timedelta(days=int(settings.not_ordered_days))
    crossing_query = {
        "$or": [
            {"outcome": "open", "side": {"$in": ["buy", "commission"]}, "created_at": {"$lte": cutoff_48h}},
            {"outcome": "open", "side": {"$in": ["sell", "callcenter"]}, "created_at": {"$lte": cutoff_7d}},
            {"outcome": "pending_approval", "side": "callcenter", "created_at": {"$lte": cutoff_7d}},
        ]
    }
    primary_db = repo.get_db()
    crossing_docs = list(
        primary_db[repo.RECORDS].find(crossing_query, {"_id": 1, "request_id": 1, "folio_id": 1, "offer_id": 1})
    )
    for d in crossing_docs:
        rid = _str_id(d.get("request_id"))
        fid = _str_id(d.get("folio_id"))
        oid = _str_id(d.get("offer_id"))
        if rid:
            request_ids.add(rid)
        if fid:
            folio_ids.add(fid)
        if oid and not rid and not fid:
            offer_ids.add(oid)
    stats["time_crossings"] = {"read": len(crossing_docs)}

    return request_ids, folio_ids, offer_ids, stats


def run_incremental(
    now: Optional[datetime] = None,
    *,
    batch_size: int = 100,
    pause_ms: int = 25,
    holder: Optional[str] = None,
) -> Dict[str, Any]:
    """Run incremental projection from last watermark - 2m plus open time crossings."""
    now_dt = _utc(now)
    run_id = str(uuid4())
    lease_holder = holder or f"incremental:{run_id}"

    if not repo.claim_lease(lease_holder, "incremental", ttl_seconds=1200, now=now_dt):
        skipped_doc = repo.create_job_run("incremental", run_id=run_id, now=now_dt)
        repo.finish_job_run(
            skipped_doc["_id"],
            status="skipped",
            sources={"reason": "lease_held"},
            finished_at=now_dt,
        )
        return {"run_id": run_id, "status": "skipped", "reason": "lease_held"}

    repo.create_job_run("incremental", run_id=run_id, now=now_dt)
    errors: List[str] = []
    upserted_total = 0
    deleted_total = 0
    sources_stats: Dict[str, Any] = {}

    try:
        settings = repo.get_settings()
        read_db = repo.get_read_db()
        primary_db = repo.get_db()
        last_ok = repo.get_last_successful_run(["incremental", "full"])
        if last_ok and last_ok.get("started_at"):
            wm = _utc(last_ok["started_at"]) - timedelta(minutes=2)
        else:
            wm = datetime(1970, 1, 1, tzinfo=timezone.utc)

        req_ids, folio_ids, changed_offer_ids, sources_stats = _discover_changes(
            read_db, wm, settings, now_dt
        )
        touched_buckets: Set[Tuple[str, str, str]] = set()
        seen_offer_ids: Set[str] = set()

        # Re-project affected PartRequests in batches
        sorted_rids = sorted(req_ids)
        found_rids: Set[str] = set()
        step = max(int(batch_size), 1)
        for idx in range(0, len(sorted_rids), step):
            batch_rids = sorted_rids[idx : idx + step]
            old_recs = list(
                primary_db[repo.RECORDS].find(
                    {"request_id": {"$in": batch_rids}},
                    {"group_id": 1, "side": 1, "created_at": 1},
                )
            )
            touched_buckets.update(_collect_buckets(old_recs))

            pr_docs = list(read_db["PartRequests"].find({"_id": {"$in": _id_variants(batch_rids)}}))
            for pr in pr_docs:
                found_rids.add(_str_id(pr.get("_id")))
            new_recs = _project_request_docs(
                read_db, pr_docs, settings, now_dt, run_id, seen_offer_ids=seen_offer_ids
            )
            touched_buckets.update(_collect_buckets(new_recs))
            upserted_total += repo.bulk_upsert_records(new_recs, chunk_size=200)
            deleted_total += repo.delete_stale_request_records(batch_rids, run_id)

            if pause_ms > 0 and (idx + step) < len(sorted_rids):
                time.sleep(pause_ms / 1000.0)

        # Handle standalone callcenter offers whose request wasn't found in PartRequests
        standalone_candidates = sorted(changed_offer_ids - seen_offer_ids)
        if standalone_candidates:
            cand_variants = _id_variants(standalone_candidates)
            standalone_pairs: List[Tuple[Dict[str, Any], bool]] = []
            for off in read_db["Offers"].find({"_id": {"$in": cand_variants}, "call_center_that_posted_offer": {"$ne": None}}):
                if _str_id(off.get("request_id")) not in found_rids:
                    standalone_pairs.append((off, False))
            for arch in read_db["OffersArchive"].find({"_id": {"$in": cand_variants}, "call_center_that_posted_offer": {"$ne": None}}):
                if _str_id(arch.get("request_id")) not in found_rids:
                    standalone_pairs.append((arch, True))
            if standalone_pairs:
                s_recs = _project_standalone_callcenter_offers(
                    read_db, standalone_pairs, settings, now_dt, run_id
                )
                touched_buckets.update(_collect_buckets(s_recs))
                upserted_total += repo.bulk_upsert_records(s_recs, chunk_size=200)

        # Re-project affected MostradorFolios in batches
        sorted_fids = sorted(folio_ids)
        for idx in range(0, len(sorted_fids), step):
            batch_fids = sorted_fids[idx : idx + step]
            old_recs = list(
                primary_db[repo.RECORDS].find(
                    {"folio_id": {"$in": batch_fids}, "side": "sell", "source": "mostrador"},
                    {"group_id": 1, "side": 1, "created_at": 1},
                )
            )
            touched_buckets.update(_collect_buckets(old_recs))

            folios = list(read_db["MostradorFolios"].find({"_id": {"$in": _id_variants(batch_fids)}}))
            new_recs = _project_folio_docs(read_db, folios, settings, now_dt, run_id)
            touched_buckets.update(_collect_buckets(new_recs))
            upserted_total += repo.bulk_upsert_records(new_recs, chunk_size=200)
            deleted_total += repo.delete_stale_folio_records(batch_fids, run_id)

            if pause_ms > 0 and (idx + step) < len(sorted_fids):
                time.sleep(pause_ms / 1000.0)

        daily_upserted, daily_deleted = rebuild_daily_for_buckets(touched_buckets, now_dt)
        sources_stats["daily"] = {"upserted": daily_upserted, "deleted": daily_deleted}

        repo.finish_job_run(
            run_id,
            status="ok",
            sources=sources_stats,
            records_upserted=upserted_total,
            records_deleted=deleted_total,
            errors=errors,
            finished_at=_utc(),
        )
        return {
            "run_id": run_id,
            "status": "ok",
            "records_upserted": upserted_total,
            "records_deleted": deleted_total,
            "sources": sources_stats,
        }
    except Exception as exc:
        errors.append(str(exc))
        repo.finish_job_run(
            run_id,
            status="error",
            sources=sources_stats,
            records_upserted=upserted_total,
            records_deleted=deleted_total,
            errors=errors,
            finished_at=_utc(),
        )
        raise
    finally:
        repo.release_lease(lease_holder)


# ---------------------------------------------------------------------------
# Full projection + orphan cleanup + market stats
# ---------------------------------------------------------------------------


def run_full(
    now: Optional[datetime] = None,
    *,
    batch_size: int = 200,
    pause_ms: int = 50,
    holder: Optional[str] = None,
    run_id: Optional[str] = None,
    include_market: bool = True,
) -> Dict[str, Any]:
    """Re-project all PartRequests, MostradorFolios, standalone callcenter offers, rebuild Daily & Market."""
    now_dt = _utc(now)
    rid = run_id or str(uuid4())
    lease_holder = holder or f"full:{rid}"

    if not repo.claim_lease(lease_holder, "full", ttl_seconds=1200, now=now_dt):
        repo.create_job_run("full", run_id=rid, now=now_dt)
        repo.finish_job_run(
            rid,
            status="skipped",
            sources={"reason": "lease_held"},
            finished_at=now_dt,
        )
        return {"run_id": rid, "status": "skipped", "reason": "lease_held"}

    repo.create_job_run("full", run_id=rid, now=now_dt)
    errors: List[str] = []
    upserted_total = 0
    deleted_total = 0
    sources_stats: Dict[str, Any] = {}

    try:
        settings = repo.get_settings()
        read_db = repo.get_read_db()
        step = max(int(batch_size), 1)

        seen_offer_ids: Set[str] = set()
        pr_count = 0
        pr_cursor = read_db["PartRequests"].find({})
        batch: List[Dict[str, Any]] = []
        for pr_doc in pr_cursor:
            batch.append(pr_doc)
            if len(batch) >= step:
                pr_count += len(batch)
                recs = _project_request_docs(
                    read_db, batch, settings, now_dt, rid, seen_offer_ids=seen_offer_ids
                )
                upserted_total += repo.bulk_upsert_records(recs, chunk_size=200)
                batch = []
                if pause_ms > 0:
                    time.sleep(pause_ms / 1000.0)
        if batch:
            pr_count += len(batch)
            recs = _project_request_docs(
                read_db, batch, settings, now_dt, rid, seen_offer_ids=seen_offer_ids
            )
            upserted_total += repo.bulk_upsert_records(recs, chunk_size=200)
        sources_stats["PartRequests"] = {"read": pr_count}

        # Standalone callcenter offers (no matching PartRequest)
        standalone_pairs: List[Tuple[Dict[str, Any], bool]] = []
        for off in read_db["Offers"].find({"call_center_that_posted_offer": {"$ne": None}}):
            if _str_id(off.get("_id")) not in seen_offer_ids:
                standalone_pairs.append((off, False))
        for arch in read_db["OffersArchive"].find({"call_center_that_posted_offer": {"$ne": None}}):
            if _str_id(arch.get("_id")) not in seen_offer_ids:
                standalone_pairs.append((arch, True))
        for idx in range(0, len(standalone_pairs), step):
            chunk_pairs = standalone_pairs[idx : idx + step]
            recs = _project_standalone_callcenter_offers(read_db, chunk_pairs, settings, now_dt, rid)
            upserted_total += repo.bulk_upsert_records(recs, chunk_size=200)
            if pause_ms > 0 and (idx + step) < len(standalone_pairs):
                time.sleep(pause_ms / 1000.0)
        sources_stats["StandaloneCallcenterOffers"] = {"read": len(standalone_pairs)}

        # MostradorFolios
        folio_count = 0
        folio_batch: List[Dict[str, Any]] = []
        for folio_doc in read_db["MostradorFolios"].find({}):
            folio_batch.append(folio_doc)
            if len(folio_batch) >= step:
                folio_count += len(folio_batch)
                recs = _project_folio_docs(read_db, folio_batch, settings, now_dt, rid)
                upserted_total += repo.bulk_upsert_records(recs, chunk_size=200)
                folio_batch = []
                if pause_ms > 0:
                    time.sleep(pause_ms / 1000.0)
        if folio_batch:
            folio_count += len(folio_batch)
            recs = _project_folio_docs(read_db, folio_batch, settings, now_dt, rid)
            upserted_total += repo.bulk_upsert_records(recs, chunk_size=200)
        sources_stats["MostradorFolios"] = {"read": folio_count}

        # Delete orphaned ActivityRecords not touched in this run
        deleted_total = repo.delete_orphaned_records(rid)

        # Rebuild ActivityDaily completely from surviving ActivityRecords on primary
        primary_db = repo.get_db()
        all_records = list(primary_db[repo.RECORDS].find({}))
        daily_docs = build_daily_docs(all_records, now_dt)
        daily_upserted = repo.upsert_daily_docs(daily_docs, chunk_size=200)
        daily_deleted = repo.delete_orphaned_daily(valid_ids={d["_id"] for d in daily_docs})
        sources_stats["daily"] = {"upserted": daily_upserted, "deleted": daily_deleted}

        if include_market:
            market_res = compute_market_stats(now=now_dt, settings=settings)
            sources_stats["market"] = market_res

        repo.finish_job_run(
            rid,
            status="ok",
            sources=sources_stats,
            records_upserted=upserted_total,
            records_deleted=deleted_total,
            errors=errors,
            finished_at=_utc(),
        )
        return {
            "run_id": rid,
            "status": "ok",
            "records_upserted": upserted_total,
            "records_deleted": deleted_total,
            "sources": sources_stats,
        }
    except Exception as exc:
        errors.append(str(exc))
        repo.finish_job_run(
            rid,
            status="error",
            sources=sources_stats,
            records_upserted=upserted_total,
            records_deleted=deleted_total,
            errors=errors,
            finished_at=_utc(),
        )
        raise
    finally:
        repo.release_lease(lease_holder)


# ---------------------------------------------------------------------------
# Single-group recalculation
# ---------------------------------------------------------------------------


def recalculate_group(
    group_id: str,
    now: Optional[datetime] = None,
    *,
    batch_size: int = 100,
    pause_ms: int = 25,
    holder: Optional[str] = None,
) -> Dict[str, Any]:
    """Re-project all records for one store, rebuild its ActivityDaily, and refresh its ActivityMarket."""
    gid = _str_id(group_id)
    now_dt = _utc(now)
    rid = str(uuid4())
    lease_holder = holder or f"group:{gid}:{rid}"

    if not repo.claim_lease(lease_holder, "group", ttl_seconds=1200, now=now_dt):
        repo.create_job_run("group", target_group_id=gid, run_id=rid, now=now_dt)
        repo.finish_job_run(
            rid,
            status="skipped",
            sources={"reason": "lease_held"},
            finished_at=now_dt,
        )
        return {"run_id": rid, "status": "skipped", "reason": "lease_held"}

    repo.create_job_run("group", target_group_id=gid, run_id=rid, now=now_dt)
    errors: List[str] = []
    upserted_total = 0
    deleted_total = 0
    sources_stats: Dict[str, Any] = {}

    try:
        settings = repo.get_settings()
        read_db = repo.get_read_db()
        primary_db = repo.get_db()

        req_ids: Set[str] = set()
        folio_ids: Set[str] = set()
        cc_offer_ids: Set[str] = set()

        for pr in read_db["PartRequests"].find(
            {"$or": [{"creatorGroup": gid}, {"subscribedSellers": gid}, {"commissioner_group": gid}]},
            {"_id": 1},
        ):
            val = _str_id(pr.get("_id"))
            if val:
                req_ids.add(val)

        for col_name in ("Offers", "OffersArchive"):
            for off in read_db[col_name].find(
                {
                    "$or": [
                        {"group_id": gid},
                        {"call_center_that_posted_offer._id": gid},
                        {"call_center_that_posted_offer": gid},
                    ]
                },
                {"_id": 1, "request_id": 1, "call_center_that_posted_offer": 1},
            ):
                rval = _str_id(off.get("request_id"))
                if rval:
                    req_ids.add(rval)
                if off.get("call_center_that_posted_offer"):
                    oval = _str_id(off.get("_id"))
                    if oval:
                        cc_offer_ids.add(oval)

        for rs in read_db["RequestStatusByGroup"].find({"group_id": gid}, {"request_id": 1}):
            rval = _str_id(rs.get("request_id"))
            if rval:
                req_ids.add(rval)

        for ord_doc in read_db["Orders"].find(
            {
                "$or": [
                    {"group": gid},
                    {"offer.group_id": gid},
                    {"part_request.creatorGroup": gid},
                    {"part_request.commissioner_group": gid},
                ]
            },
            {
                "mostrador_folio_id": 1,
                "offer.mostrador_folio_id": 1,
                "part_request._id": 1,
                "offer.request_id": 1,
            },
        ):
            rval = _str_id((ord_doc.get("part_request") or {}).get("_id") or (ord_doc.get("offer") or {}).get("request_id"))
            if rval:
                req_ids.add(rval)
            fval = _str_id(
                ord_doc.get("mostrador_folio_id")
                or (ord_doc.get("offer") or {}).get("mostrador_folio_id")
            )
            if fval:
                folio_ids.add(fval)

        for f in read_db["MostradorFolios"].find(
            {"$or": [{"origin_group_id": gid}, {"customer.group_id": gid}]},
            {"_id": 1},
        ):
            fval = _str_id(f.get("_id"))
            if fval:
                folio_ids.add(fval)

        for old_rec in primary_db[repo.RECORDS].find({"group_id": gid}, {"request_id": 1, "folio_id": 1}):
            if old_rec.get("request_id"):
                req_ids.add(_str_id(old_rec["request_id"]))
            if old_rec.get("folio_id"):
                folio_ids.add(_str_id(old_rec["folio_id"]))

        step = max(int(batch_size), 1)
        seen_offer_ids: Set[str] = set()
        found_rids: Set[str] = set()
        sorted_rids = sorted(req_ids)
        for idx in range(0, len(sorted_rids), step):
            batch_rids = sorted_rids[idx : idx + step]
            pr_docs = list(read_db["PartRequests"].find({"_id": {"$in": _id_variants(batch_rids)}}))
            for pr in pr_docs:
                found_rids.add(_str_id(pr.get("_id")))
            recs = _project_request_docs(
                read_db,
                pr_docs,
                settings,
                now_dt,
                rid,
                only_group_id=gid,
                seen_offer_ids=seen_offer_ids,
            )
            upserted_total += repo.bulk_upsert_records(recs, chunk_size=200)
            if pause_ms > 0 and (idx + step) < len(sorted_rids):
                time.sleep(pause_ms / 1000.0)

        standalone_cc = sorted(cc_offer_ids - seen_offer_ids)
        if standalone_cc:
            cand_variants = _id_variants(standalone_cc)
            pairs: List[Tuple[Dict[str, Any], bool]] = []
            for off in read_db["Offers"].find({"_id": {"$in": cand_variants}}):
                if _str_id(off.get("request_id")) not in found_rids:
                    pairs.append((off, False))
            for arch in read_db["OffersArchive"].find({"_id": {"$in": cand_variants}}):
                if _str_id(arch.get("request_id")) not in found_rids:
                    pairs.append((arch, True))
            if pairs:
                recs = _project_standalone_callcenter_offers(
                    read_db, pairs, settings, now_dt, rid, only_group_id=gid
                )
                upserted_total += repo.bulk_upsert_records(recs, chunk_size=200)

        sorted_fids = sorted(folio_ids)
        for idx in range(0, len(sorted_fids), step):
            batch_fids = sorted_fids[idx : idx + step]
            folios = list(read_db["MostradorFolios"].find({"_id": {"$in": _id_variants(batch_fids)}}))
            recs = _project_folio_docs(
                read_db, folios, settings, now_dt, rid, only_group_id=gid
            )
            upserted_total += repo.bulk_upsert_records(recs, chunk_size=200)
            if pause_ms > 0 and (idx + step) < len(sorted_fids):
                time.sleep(pause_ms / 1000.0)

        deleted_total = repo.delete_stale_group_records(gid, rid)

        group_records = list(primary_db[repo.RECORDS].find({"group_id": gid}))
        daily_docs = build_daily_docs(group_records, now_dt)
        daily_upserted = repo.upsert_daily_docs(daily_docs, chunk_size=200)
        daily_deleted = repo.delete_orphaned_daily(
            group_id=gid, valid_ids={d["_id"] for d in daily_docs}
        )
        sources_stats["daily"] = {"upserted": daily_upserted, "deleted": daily_deleted}
        sources_stats["market"] = compute_market_stats(
            now=now_dt, target_group_id=gid, settings=settings
        )

        repo.finish_job_run(
            rid,
            status="ok",
            sources=sources_stats,
            records_upserted=upserted_total,
            records_deleted=deleted_total,
            errors=errors,
            finished_at=_utc(),
        )
        return {
            "run_id": rid,
            "status": "ok",
            "group_id": gid,
            "records_upserted": upserted_total,
            "records_deleted": deleted_total,
            "sources": sources_stats,
        }
    except Exception as exc:
        errors.append(str(exc))
        repo.finish_job_run(
            rid,
            status="error",
            sources=sources_stats,
            records_upserted=upserted_total,
            records_deleted=deleted_total,
            errors=errors,
            finished_at=_utc(),
        )
        raise
    finally:
        repo.release_lease(lease_holder)


# ---------------------------------------------------------------------------
# Nightly Market Computation (anonymized IQR zone benchmarks)
# ---------------------------------------------------------------------------


def _nearby_group_ids(
    read_db,
    store_gid: str,
    store_location: Dict[str, Any],
    radius_km: int,
    valid_group_locs: Dict[str, List[float]],
) -> List[str]:
    """Return distinct OTHER group_ids within `radius_km`, using $geoNear or spherical Haversine fallback."""
    max_meters = float(radius_km) * 1000.0
    exclude_id: Any = ObjectId(store_gid) if ObjectId.is_valid(store_gid) else store_gid
    try:
        rows = list(
            read_db["groups"].aggregate(
                [
                    {
                        "$geoNear": {
                            "near": store_location,
                            "distanceField": "distance_meters",
                            "maxDistance": max_meters,
                            "spherical": True,
                            "key": "location",
                            "query": {"_id": {"$ne": exclude_id}},
                        }
                    },
                    {"$project": {"_id": 1}},
                ]
            )
        )
        return [
            _str_id(r.get("_id"))
            for r in rows
            if _str_id(r.get("_id")) and _str_id(r.get("_id")) != store_gid
        ]
    except Exception:
        store_coords = store_location["coordinates"]
        nearby: List[str] = []
        for other_gid, coords in valid_group_locs.items():
            if other_gid == store_gid:
                continue
            if _haversine_km(store_coords, coords) <= float(radius_km):
                nearby.append(other_gid)
        return nearby


def _compute_side_window_market(
    *,
    gid: str,
    side: str,
    days: int,
    has_location: bool,
    nearby_ids: List[str],
    records_by_group_side: Dict[Tuple[str, str], List[Dict[str, Any]]],
    cutoff: datetime,
    min_stores: int,
    radius_km: int,
    now_dt: datetime,
) -> Dict[str, Any]:
    base_doc: Dict[str, Any] = {
        "_id": f"{gid}:{side}:{days}",
        "group_id": gid,
        "side": side,
        "days": days,
        "status": "insufficient",
        "zone_stores_count": 0,
        "radius_km": radius_km,
        "by_categoria": [],
        "speed": None,
        "win_rate": None,
        "offers_per_part": None,
        "first_offer_min": None,
        "computed_at": now_dt,
    }
    if not has_location:
        base_doc["status"] = "no_location"
        return base_doc

    def _window_recs(group_id: str) -> List[Dict[str, Any]]:
        return [
            r
            for r in records_by_group_side.get((group_id, side), [])
            if _parse_dt(r.get("created_at")) is not None and _parse_dt(r.get("created_at")) >= cutoff
        ]

    your_recs = _window_recs(gid)
    active_peers: Dict[str, List[Dict[str, Any]]] = {}
    for pgid in nearby_ids:
        if pgid == gid:
            continue
        precs = _window_recs(pgid)
        if precs:
            active_peers[pgid] = precs

    base_doc["zone_stores_count"] = len(active_peers)

    # 1. Per-categoria price index (strictly excluding categoria_id == 0 "Otras")
    your_cat_samples: Dict[int, List[float]] = defaultdict(list)
    cat_names: Dict[int, str] = {}
    for r in your_recs:
        part = r.get("part") or {}
        cat_id = int(part.get("categoria_id") or 0)
        if cat_id <= 0:
            continue
        cat_names.setdefault(cat_id, str(part.get("categoria_name") or f"Categoría {cat_id}"))
        pi = r.get("price_index")
        if r.get("has_price") and isinstance(pi, (int, float)) and math.isfinite(float(pi)):
            your_cat_samples[cat_id].append(float(pi))

    peer_cat_medians: Dict[int, List[float]] = defaultdict(list)
    for pgid, precs in active_peers.items():
        p_samples: Dict[int, List[float]] = defaultdict(list)
        for r in precs:
            part = r.get("part") or {}
            cat_id = int(part.get("categoria_id") or 0)
            if cat_id <= 0:
                continue
            pi = r.get("price_index")
            if r.get("has_price") and isinstance(pi, (int, float)) and math.isfinite(float(pi)):
                p_samples[cat_id].append(float(pi))
        for cat_id, vals in p_samples.items():
            if vals:
                peer_cat_medians[cat_id].append(float(statistics.median(vals)))

    by_categoria: List[Dict[str, Any]] = []
    any_ok = False
    for cat_id in sorted(your_cat_samples.keys()):
        yours = your_cat_samples[cat_id]
        if not yours:
            continue
        your_med = round(float(statistics.median(yours)), 4)
        peers = sorted(peer_cat_medians.get(cat_id, []))
        peer_count = len(peers)
        if peer_count >= min_stores:
            any_ok = True
            p25 = round(_percentile(peers, 0.25), 4)
            zmed = round(_percentile(peers, 0.50), 4)
            p75 = round(_percentile(peers, 0.75), 4)
            delta_pct = round(((your_med - zmed) / zmed) * 100.0, 1) if zmed > 0 else 0.0
            by_categoria.append(
                {
                    "categoria_id": cat_id,
                    "categoria_name": cat_names.get(cat_id, f"Categoría {cat_id}"),
                    "sample_count": len(yours),
                    "status": "ok",
                    "peer_stores_count": peer_count,
                    "your_median_index": your_med,
                    "zone_p25": p25,
                    "zone_median": zmed,
                    "zone_p75": p75,
                    "delta_pct": delta_pct,
                }
            )
        else:
            by_categoria.append(
                {
                    "categoria_id": cat_id,
                    "categoria_name": cat_names.get(cat_id, f"Categoría {cat_id}"),
                    "sample_count": len(yours),
                    "status": "insufficient",
                    "peer_stores_count": peer_count,
                    "your_median_index": your_med,
                    "zone_p25": None,
                    "zone_median": None,
                    "zone_p75": None,
                    "delta_pct": None,
                }
            )
    base_doc["by_categoria"] = by_categoria

    if side == "sell":
        # Speed (response_minutes)
        your_resp = [
            float(r["response_minutes"])
            for r in your_recs
            if isinstance(r.get("response_minutes"), (int, float))
            and math.isfinite(float(r["response_minutes"]))
        ]
        your_resp_med = round(float(statistics.median(your_resp)), 1) if your_resp else None
        peer_resp_meds: List[float] = []
        for precs in active_peers.values():
            pvals = [
                float(r["response_minutes"])
                for r in precs
                if isinstance(r.get("response_minutes"), (int, float))
                and math.isfinite(float(r["response_minutes"]))
            ]
            if pvals:
                peer_resp_meds.append(float(statistics.median(pvals)))
        peer_resp_meds.sort()
        if len(peer_resp_meds) >= min_stores:
            any_ok = True
            base_doc["speed"] = {
                "your_median_min": your_resp_med,
                "zone_p25_min": round(_percentile(peer_resp_meds, 0.25), 1),
                "zone_median_min": round(_percentile(peer_resp_meds, 0.50), 1),
                "zone_p75_min": round(_percentile(peer_resp_meds, 0.75), 1),
                "status": "ok",
            }
        else:
            base_doc["speed"] = {
                "your_median_min": your_resp_med,
                "zone_p25_min": None,
                "zone_median_min": None,
                "zone_p75_min": None,
                "status": "insufficient",
            }

        # Win rate (decided quoted selling records)
        def _win_rate(recs: Sequence[Dict[str, Any]]) -> Optional[float]:
            decided = [r for r in recs if r.get("outcome") in _WIN_RATE_OUTCOMES]
            if not decided:
                return None
            won = sum(1 for r in decided if r.get("outcome") == "won")
            return round((won / len(decided)) * 100.0, 1)

        your_wr = _win_rate(your_recs)
        peer_wrs = sorted(
            wr for wr in (_win_rate(precs) for precs in active_peers.values()) if wr is not None
        )
        if len(peer_wrs) >= min_stores:
            any_ok = True
            base_doc["win_rate"] = {
                "your_rate_pct": your_wr,
                "zone_p25_pct": round(_percentile(peer_wrs, 0.25), 1),
                "zone_median_pct": round(_percentile(peer_wrs, 0.50), 1),
                "zone_p75_pct": round(_percentile(peer_wrs, 0.75), 1),
                "status": "ok",
            }
        else:
            base_doc["win_rate"] = {
                "your_rate_pct": your_wr,
                "zone_p25_pct": None,
                "zone_median_pct": None,
                "zone_p75_pct": None,
                "status": "insufficient",
            }

    else:
        # Buying: offers_per_part
        your_avg_offers = (
            round(sum(int(r.get("quotes_count") or 0) for r in your_recs) / len(your_recs), 2)
            if your_recs
            else None
        )
        peer_avgs = [
            sum(int(r.get("quotes_count") or 0) for r in precs) / len(precs)
            for precs in active_peers.values()
            if precs
        ]
        if len(peer_avgs) >= min_stores:
            any_ok = True
            base_doc["offers_per_part"] = {
                "your_avg": your_avg_offers,
                "zone_avg": round(float(statistics.mean(peer_avgs)), 2),
                "status": "ok",
            }
        else:
            base_doc["offers_per_part"] = {
                "your_avg": your_avg_offers,
                "zone_avg": None,
                "status": "insufficient",
            }

        # Buying: first_offer_min
        your_fom = [
            float(r["first_offer_minutes"])
            for r in your_recs
            if isinstance(r.get("first_offer_minutes"), (int, float))
            and math.isfinite(float(r["first_offer_minutes"]))
        ]
        your_fom_med = round(float(statistics.median(your_fom)), 1) if your_fom else None
        peer_fom_meds: List[float] = []
        for precs in active_peers.values():
            pvals = [
                float(r["first_offer_minutes"])
                for r in precs
                if isinstance(r.get("first_offer_minutes"), (int, float))
                and math.isfinite(float(r["first_offer_minutes"]))
            ]
            if pvals:
                peer_fom_meds.append(float(statistics.median(pvals)))
        peer_fom_meds.sort()
        if len(peer_fom_meds) >= min_stores:
            any_ok = True
            base_doc["first_offer_min"] = {
                "your_median_min": your_fom_med,
                "zone_median_min": round(_percentile(peer_fom_meds, 0.50), 1),
                "status": "ok",
            }
        else:
            base_doc["first_offer_min"] = {
                "your_median_min": your_fom_med,
                "zone_median_min": None,
                "status": "insufficient",
            }

    base_doc["status"] = "ok" if any_ok else "insufficient"
    return base_doc


def compute_market_stats(
    now: Optional[datetime] = None,
    *,
    target_group_id: Optional[str] = None,
    settings: Optional[ActivitySettings] = None,
) -> Dict[str, Any]:
    """Compute anonymized ActivityMarket benchmarks for 7/30/90 days across sell & buy."""
    now_dt = _utc(now)
    cfg = settings or repo.get_settings()
    min_stores = int(cfg.min_stores)
    radius_km = int(cfg.radius_km)
    read_db = repo.get_read_db()
    primary_db = repo.get_db()

    all_groups = list(
        read_db["groups"].find(
            {},
            {"_id": 1, "location": 1, "isActive": 1},
        )
    )
    group_locs: Dict[str, Dict[str, Any]] = {}
    valid_coords: Dict[str, List[float]] = {}
    known_group_ids: Set[str] = set()
    for g in all_groups:
        gid = _str_id(g.get("_id"))
        if not gid:
            continue
        known_group_ids.add(gid)
        loc = g.get("location")
        if is_valid_geojson_point(loc):
            group_locs[gid] = loc
            valid_coords[gid] = [float(loc["coordinates"][0]), float(loc["coordinates"][1])]

    cutoff_90 = now_dt - timedelta(days=90)
    recs_cursor = primary_db[repo.RECORDS].find(
        {
            "side": {"$in": ["sell", "buy"]},
            "removed": {"$ne": True},
            "created_at": {"$gte": cutoff_90},
        },
        {
            "group_id": 1,
            "side": 1,
            "outcome": 1,
            "created_at": 1,
            "part.categoria_id": 1,
            "part.categoria_name": 1,
            "price_index": 1,
            "has_price": 1,
            "response_minutes": 1,
            "first_offer_minutes": 1,
            "quotes_count": 1,
        },
    )
    records_by_group_side: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    active_group_ids: Set[str] = set()
    for rec in recs_cursor:
        gid = _str_id(rec.get("group_id"))
        side = rec.get("side")
        if gid and side in {"sell", "buy"}:
            records_by_group_side[(gid, side)].append(rec)
            active_group_ids.add(gid)

    if target_group_id:
        target_gids = [_str_id(target_group_id)]
    else:
        target_gids = sorted(known_group_ids | active_group_ids)

    market_docs: List[Dict[str, Any]] = []
    for gid in target_gids:
        if not gid:
            continue
        loc = group_locs.get(gid)
        has_loc = loc is not None
        nearby_ids = (
            _nearby_group_ids(read_db, gid, loc, radius_km, valid_coords)
            if has_loc
            else []
        )
        for side in ("sell", "buy"):
            for days in (7, 30, 90):
                cutoff = now_dt - timedelta(days=days)
                market_docs.append(
                    _compute_side_window_market(
                        gid=gid,
                        side=side,
                        days=days,
                        has_location=has_loc,
                        nearby_ids=nearby_ids,
                        records_by_group_side=records_by_group_side,
                        cutoff=cutoff,
                        min_stores=min_stores,
                        radius_km=radius_km,
                        now_dt=now_dt,
                    )
                )

    upserted = repo.upsert_market_docs(market_docs, chunk_size=200)
    return {"stores": len(target_gids), "docs_upserted": upserted}


def run_market(
    now: Optional[datetime] = None,
    *,
    holder: Optional[str] = None,
) -> Dict[str, Any]:
    """Recompute ActivityMarket benchmarks under ActivityJobLease and log to ActivityJobRuns."""
    now_dt = _utc(now)
    rid = str(uuid4())
    lease_holder = holder or f"market:{rid}"

    if not repo.claim_lease(lease_holder, "market", ttl_seconds=1200, now=now_dt):
        repo.create_job_run("market", run_id=rid, now=now_dt)
        repo.finish_job_run(
            rid,
            status="skipped",
            sources={"reason": "lease_held"},
            finished_at=now_dt,
        )
        return {"run_id": rid, "status": "skipped", "reason": "lease_held"}

    repo.create_job_run("market", run_id=rid, now=now_dt)
    try:
        settings = repo.get_settings()
        res = compute_market_stats(now=now_dt, settings=settings)
        repo.finish_job_run(
            rid,
            status="ok",
            sources={"market": res},
            records_upserted=int(res.get("docs_upserted", 0)),
            records_deleted=0,
            errors=[],
            finished_at=_utc(),
        )
        return {"run_id": rid, "status": "ok", **res}
    except Exception as exc:
        repo.finish_job_run(
            rid,
            status="error",
            sources={},
            records_upserted=0,
            records_deleted=0,
            errors=[str(exc)],
            finished_at=_utc(),
        )
        raise
    finally:
        repo.release_lease(lease_holder)
