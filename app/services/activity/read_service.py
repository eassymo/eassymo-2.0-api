"""Read service for Actividad endpoints (/actividad/*): Resumen, Historial, Detail, Mercado, Red, Tiendas, Equipo."""

from __future__ import annotations

import base64
import json
import math
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from bson import ObjectId
from fastapi import HTTPException, status

from app.dependencies.activity_scope import ActivityScope
from app.repositories import ActivityRepository as repo
from app.schemas.Activity import ACTIVITY_VIEWS, VIEW_TO_SIDE, ActivitySettings, outcome_label
from app.schemas.DeliveryFailure import open_issue
from app.services import search_terms
from app.services.activity.classifier import _parse_dt, _str_id

MEXICO_TZ = ZoneInfo("America/Mexico_City")

_RECORD_ID_RE = re.compile(r"^(sell|buy|pos|com|cc):[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*$")

_MONTHS_ES = (
    "",
    "ene",
    "feb",
    "mar",
    "abr",
    "may",
    "jun",
    "jul",
    "ago",
    "sep",
    "oct",
    "nov",
    "dic",
)

_LOST_SELL_OUTCOMES = frozenset({"lost_price", "lost_other", "lost_late"})
_CANCELED_OUTCOMES = frozenset({"canceled_by_you", "canceled_by_buyer", "canceled_by_store", "canceled"})

_ORDER_STATUS_LABELS: Dict[str, str] = {
    "WAITING_FOR_CONFIRMATION": "Esperando confirmación",
    "CONFIRMED": "Orden confirmada",
    "READY_TO_BE_DISPATCHED": "Lista para envío",
    "WAITING_FOR_CUSTOMER_PICKUP": "Lista para recoger",
    "WAITING_FOR_COLLECTION": "Esperando recolección",
    "DISPATCHED": "En camino",
    "RECIEVED": "Recibida",
    "CANCELED": "Cancelada",
    "IN_PERSON_PENDING": "Orden en proceso",
    "IN_PERSON_READY_FOR_PICKUP": "Lista para recoger",
    "IN_PERSON_COMPLETED": "Entregada en tienda",
    "IN_PERSON_CANCELED": "Cancelada",
}

_FAILURE_REASON_LABELS: Dict[str, str] = {
    "no_answer": "Sin respuesta al llegar",
    "wrong_address": "Dirección incorrecta",
    "nobody_to_receive": "No había quien recibiera",
    "store_closed": "Tienda cerrada",
    "not_ready": "Pieza no lista",
    "wrong_item": "Pieza equivocada",
    "damaged": "Pieza dañada",
    "other": "Otro motivo",
}


def _utc(dt: Optional[datetime] = None) -> datetime:
    val = dt or datetime.now(timezone.utc)
    if val.tzinfo is None:
        return val.replace(tzinfo=timezone.utc)
    return val.astimezone(timezone.utc)


def _iso_z(value: Any) -> Optional[str]:
    dt = _parse_dt(value)
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _mx_date(dt: datetime) -> date:
    return _utc(dt).astimezone(MEXICO_TZ).date()


def _mx_day_bounds(days: int, now_dt: datetime) -> Tuple[datetime, datetime, datetime, str, str, str, str]:
    today_mx = _mx_date(now_dt)
    start_mx = today_mx - timedelta(days=days - 1)
    prev_start_mx = start_mx - timedelta(days=days)
    prev_end_mx = start_mx - timedelta(days=1)

    start_utc = datetime(start_mx.year, start_mx.month, start_mx.day, 0, 0, 0, tzinfo=MEXICO_TZ).astimezone(timezone.utc)
    end_utc = (
        datetime(today_mx.year, today_mx.month, today_mx.day, 0, 0, 0, tzinfo=MEXICO_TZ) + timedelta(days=1)
    ).astimezone(timezone.utc)
    prev_start_utc = datetime(
        prev_start_mx.year, prev_start_mx.month, prev_start_mx.day, 0, 0, 0, tzinfo=MEXICO_TZ
    ).astimezone(timezone.utc)

    return (
        prev_start_utc,
        start_utc,
        end_utc,
        prev_start_mx.strftime("%Y-%m-%d"),
        prev_end_mx.strftime("%Y-%m-%d"),
        start_mx.strftime("%Y-%m-%d"),
        today_mx.strftime("%Y-%m-%d"),
    )


def _median_or_none(values: Sequence[float], digits: int = 1) -> Optional[float]:
    cleaned = [float(v) for v in values if isinstance(v, (int, float)) and math.isfinite(float(v))]
    if not cleaned:
        return None
    return round(float(statistics.median(cleaned)), digits)


def _id_query_variants(raw_id: str) -> List[Any]:
    out: List[Any] = [raw_id]
    if ObjectId.is_valid(raw_id):
        out.append(ObjectId(raw_id))
    return out


def _serialize_delivery(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "promised_at": None,
            "received_at": None,
            "late_minutes": None,
            "failures": 0,
            "last_failure_reason": None,
        }
    return {
        "promised_at": _iso_z(raw.get("promised_at")),
        "received_at": _iso_z(raw.get("received_at")),
        "late_minutes": raw.get("late_minutes"),
        "failures": int(raw.get("failures") or 0),
        "last_failure_reason": raw.get("last_failure_reason"),
    }


def _serialize_record_summary(
    doc: Dict[str, Any],
    scope: ActivityScope,
    settings: ActivitySettings,
) -> Dict[str, Any]:
    side = str(doc.get("side") or "sell")
    outcome = str(doc.get("outcome") or "open")
    part_raw = doc.get("part") if isinstance(doc.get("part"), dict) else {}
    vehicle_raw = doc.get("vehicle") if isinstance(doc.get("vehicle"), dict) else {}

    part = {
        "tipo_parte_id": part_raw.get("tipo_parte_id"),
        "name": str(part_raw.get("name") or "Pieza"),
        "categoria_id": int(part_raw.get("categoria_id") or 0),
        "categoria_name": str(part_raw.get("categoria_name") or "Otras"),
        "quantity": max(int(part_raw.get("quantity") or 1), 1),
    }
    vehicle = {
        "maker": str(vehicle_raw.get("maker") or ""),
        "model": str(vehicle_raw.get("model") or ""),
        "year": str(vehicle_raw.get("year") or ""),
    }

    is_callcenter = side == "callcenter"
    out: Dict[str, Any] = {
        "_id": str(doc.get("_id") or ""),
        "side": side,
        "group_id": str(doc.get("group_id") or ""),
        "counterpart_group_id": None if is_callcenter else doc.get("counterpart_group_id"),
        "counterpart_name": "" if is_callcenter else str(doc.get("counterpart_name") or ""),
        "store_group_id": doc.get("store_group_id"),
        "store_name": doc.get("store_name"),
        "supplier_group_id": None if is_callcenter else doc.get("supplier_group_id"),
        "supplier_name": None if is_callcenter else doc.get("supplier_name"),
        "source": str(doc.get("source") or "marketplace"),
        "request_id": doc.get("request_id"),
        "specific_order_uid": doc.get("specific_order_uid"),
        "folio_id": doc.get("folio_id"),
        "folio_code": doc.get("folio_code"),
        "piece_id": doc.get("piece_id"),
        "offer_id": doc.get("offer_id"),
        "order_id": doc.get("order_id"),
        "vehicle_id": doc.get("vehicle_id"),
        "outcome": outcome,
        "outcome_label": outcome_label(side, outcome),
        "outcome_at": _iso_z(doc.get("outcome_at")),
        "decided_by": doc.get("decided_by"),
        "has_price": bool(doc.get("has_price")),
        "part": part,
        "vehicle": vehicle,
        "other_offers_count": int(doc.get("other_offers_count") or 0),
        "quotes_count": int(doc.get("quotes_count") or 0),
        "your_rank": doc.get("your_rank"),
        "response_minutes": doc.get("response_minutes"),
        "first_offer_minutes": doc.get("first_offer_minutes"),
        "wait_minutes": doc.get("wait_minutes"),
        "approval_wait_minutes": doc.get("approval_wait_minutes"),
        "sent_at": _iso_z(doc.get("sent_at")),
        "sent_at_estimated": bool(doc.get("sent_at_estimated")),
        "reach_count": int(doc.get("reach_count") or 0),
        "last_widened_at": _iso_z(doc.get("last_widened_at")),
        "actor_uid": doc.get("actor_uid"),
        "actor_name": str(doc.get("actor_name") or "") if scope.all_records or doc.get("actor_uid") == scope.caller_uid else "",
        "delivery": _serialize_delivery(doc.get("delivery")),
        "removed": bool(doc.get("removed")),
        "created_at": _iso_z(doc.get("created_at")),
        "updated_at": _iso_z(doc.get("updated_at")),
    }

    if scope.amounts:
        for amt_key in ("amount", "saved_amount", "taller_paid", "supplier_cost", "commission_amount"):
            if doc.get(amt_key) is not None:
                out[amt_key] = doc.get(amt_key)
    if doc.get("commission_pct") is not None:
        out["commission_pct"] = doc.get("commission_pct")

    if scope.prices:
        your_price = doc.get("your_unit_price")
        other_prices = list(doc.get("other_prices") or [])
        quotes_count = int(doc.get("quotes_count") or 0)
        min_quotes = int(settings.min_quotes_for_winning_price)
        hide_sell_competitors = side == "sell" and quotes_count < min_quotes

        if your_price is not None:
            out["your_unit_price"] = your_price
        if doc.get("price_index") is not None:
            out["price_index"] = doc.get("price_index")

        if not hide_sell_competitors:
            if other_prices:
                out["other_prices"] = other_prices
            elif "other_prices" in doc:
                out["other_prices"] = []

            all_prices = [float(p) for p in other_prices if isinstance(p, (int, float))]
            if isinstance(your_price, (int, float)):
                all_prices.append(float(your_price))
            if all_prices:
                out["min_price"] = min(all_prices)
                out["max_price"] = max(all_prices)

            if not is_callcenter and quotes_count >= min_quotes:
                if doc.get("winning_unit_price") is not None:
                    out["winning_unit_price"] = doc.get("winning_unit_price")
                if doc.get("winning_brand") is not None:
                    out["winning_brand"] = doc.get("winning_brand")
                if doc.get("winning_delivery") is not None:
                    out["winning_delivery"] = doc.get("winning_delivery")

    return out


def _base_scope_filter(scope: ActivityScope, side: str) -> Dict[str, Any]:
    flt: Dict[str, Any] = {"group_id": scope.group_id, "side": side}
    if not scope.all_records:
        flt["actor_uid"] = scope.caller_uid
    return flt


def _count_window_from_records(
    records: Sequence[Dict[str, Any]],
    side: str,
    *,
    min_quotes_for_winning_price: int = 3,
) -> Dict[str, Any]:
    total = 0
    outcomes: Dict[str, int] = defaultdict(int)
    sold = 0.0
    spent = 0.0
    saved = 0.0
    savings_eligible_count = 0
    bought_count = 0
    single_offer_bought = 0
    commission = 0.0
    taller_paid = 0.0
    supplier_cost = 0.0
    cc_sales = 0.0
    lost_price_gap_sum = 0.0
    lost_price_pct_sum = 0.0
    lost_price_count = 0
    resp_samples: List[float] = []
    first_offer_samples: List[float] = []
    wait_closed: List[float] = []
    wait_lost: List[float] = []
    stores_seen: set[str] = set()

    for rec in records:
        if rec.get("removed") is True:
            continue
        total += 1
        out = str(rec.get("outcome") or "open")
        outcomes[out] += 1

        if rec.get("store_group_id"):
            stores_seen.add(str(rec["store_group_id"]))

        amt = rec.get("amount")
        if side == "sell" and out == "won" and isinstance(amt, (int, float)):
            sold += float(amt)
        elif side == "buy" and out == "bought":
            bought_count += 1
            if int(rec.get("quotes_count") or 0) <= 1:
                single_offer_bought += 1
            if isinstance(amt, (int, float)):
                spent += float(amt)
            sv = rec.get("saved_amount")
            if isinstance(sv, (int, float)):
                saved += float(sv)
                savings_eligible_count += 1
        elif side == "commission" and out == "closed":
            if isinstance(rec.get("commission_amount"), (int, float)):
                commission += float(rec["commission_amount"])
            if isinstance(rec.get("taller_paid"), (int, float)):
                taller_paid += float(rec["taller_paid"])
            if isinstance(rec.get("supplier_cost"), (int, float)):
                supplier_cost += float(rec["supplier_cost"])
        elif side == "callcenter" and out == "sold" and isinstance(amt, (int, float)):
            cc_sales += float(amt)

        if side == "sell" and out == "lost_price" and int(rec.get("quotes_count") or 0) >= int(min_quotes_for_winning_price):
            yp = rec.get("your_unit_price")
            wp = rec.get("winning_unit_price")
            if isinstance(yp, (int, float)) and isinstance(wp, (int, float)) and yp > wp > 0:
                lost_price_gap_sum += float(yp) - float(wp)
                lost_price_pct_sum += ((float(yp) - float(wp)) / float(yp)) * 100.0
                lost_price_count += 1

        rm = rec.get("response_minutes")
        if isinstance(rm, (int, float)) and math.isfinite(float(rm)):
            resp_samples.append(float(rm))
        fom = rec.get("first_offer_minutes")
        if isinstance(fom, (int, float)) and math.isfinite(float(fom)):
            first_offer_samples.append(float(fom))
        wm = rec.get("wait_minutes")
        if side == "commission" and isinstance(wm, (int, float)) and math.isfinite(float(wm)):
            if out == "closed":
                wait_closed.append(float(wm))
            elif out == "lost_waiting_price":
                wait_lost.append(float(wm))

    return {
        "total": total,
        "outcomes": dict(outcomes),
        "sold": round(sold, 2),
        "spent": round(spent, 2),
        "saved": round(saved, 2),
        "savings_eligible_count": savings_eligible_count,
        "bought_count": bought_count,
        "single_offer_bought_count": single_offer_bought,
        "commission": round(commission, 2),
        "taller_paid": round(taller_paid, 2),
        "supplier_cost": round(supplier_cost, 2),
        "cc_sales": round(cc_sales, 2),
        "lost_price_gap_sum": round(lost_price_gap_sum, 2),
        "lost_price_pct_sum": round(lost_price_pct_sum, 2),
        "lost_price_count": lost_price_count,
        "resp_samples": resp_samples,
        "first_offer_samples": first_offer_samples,
        "wait_closed": wait_closed,
        "wait_lost": wait_lost,
        "stores_count": len(stores_seen),
    }


def _headline_from_agg(vista: str, agg: Dict[str, Any]) -> Dict[str, int]:
    outcomes = agg["outcomes"]
    total = agg["total"]
    if vista == "venta":
        won = int(outcomes.get("won", 0))
        lost_price = int(outcomes.get("lost_price", 0))
        other = max(0, total - won - lost_price)
        return {"total": total, "won": won, "lost_price": lost_price, "other": other}
    if vista == "compra":
        bought = int(outcomes.get("bought", 0))
        no_offers = int(outcomes.get("no_offers", 0))
        not_ordered = int(outcomes.get("not_ordered", 0))
        canceled = int(outcomes.get("canceled_by_you", 0)) + int(outcomes.get("canceled_by_store", 0))
        return {
            "total": total,
            "bought": bought,
            "no_offers": no_offers,
            "not_ordered": not_ordered,
            "canceled": canceled,
        }
    if vista == "comision":
        closed = int(outcomes.get("closed", 0))
        lost_waiting = int(outcomes.get("lost_waiting_price", 0))
        no_offers = int(outcomes.get("no_offers", 0))
        canceled = int(outcomes.get("canceled", 0))
        return {
            "total": total,
            "closed": closed,
            "lost_waiting_price": lost_waiting,
            "no_offers": no_offers,
            "canceled": canceled,
        }
    # callcenter
    sold = int(outcomes.get("sold", 0))
    approved_not_sold = int(outcomes.get("approved_not_sold", 0))
    expired = int(outcomes.get("expired_waiting_approval", 0))
    discarded = int(outcomes.get("discarded_by_store", 0))
    return {
        "total": total,
        "quoted": total,
        "sold": sold,
        "stores_count": int(agg.get("stores_count", 0)),
        "approved_not_sold": approved_not_sold,
        "expired_waiting_approval": expired,
        "discarded_by_store": discarded,
    }


def _bar_segments_from_agg(vista: str, agg: Dict[str, Any]) -> List[Dict[str, Any]]:
    outcomes = agg["outcomes"]
    total = agg["total"]
    if vista == "venta":
        won = int(outcomes.get("won", 0))
        lost_price = int(outcomes.get("lost_price", 0))
        other = max(0, total - won - lost_price)
        return [
            {"key": "won", "label": f"{won} ganadas", "count": won, "tone": "won"},
            {"key": "lost_price", "label": f"{lost_price} por precio", "count": lost_price, "tone": "hatch"},
            {"key": "other", "label": f"{other} otras", "count": other, "tone": "neutral"},
        ]
    if vista == "compra":
        bought = int(outcomes.get("bought", 0))
        no_offers = int(outcomes.get("no_offers", 0))
        not_ordered = int(outcomes.get("not_ordered", 0))
        canceled = int(outcomes.get("canceled_by_you", 0)) + int(outcomes.get("canceled_by_store", 0))
        return [
            {"key": "bought", "label": f"{bought} pedidas", "count": bought, "tone": "won"},
            {"key": "no_offers", "label": f"{no_offers} sin ofertas", "count": no_offers, "tone": "hatch"},
            {"key": "not_ordered", "label": f"{not_ordered} sin pedir", "count": not_ordered, "tone": "neutral"},
            {"key": "canceled", "label": f"{canceled} canceladas", "count": canceled, "tone": "stripe"},
        ]
    if vista == "comision":
        closed = int(outcomes.get("closed", 0))
        lost_waiting = int(outcomes.get("lost_waiting_price", 0))
        no_offers = int(outcomes.get("no_offers", 0))
        canceled = int(outcomes.get("canceled", 0))
        return [
            {"key": "closed", "label": f"{closed} cerradas", "count": closed, "tone": "won"},
            {"key": "lost_waiting_price", "label": f"{lost_waiting} sin cerrar", "count": lost_waiting, "tone": "hatch"},
            {"key": "no_offers", "label": f"{no_offers} sin ofertas", "count": no_offers, "tone": "neutral"},
            {"key": "canceled", "label": f"{canceled} canceladas", "count": canceled, "tone": "stripe"},
        ]
    sold = int(outcomes.get("sold", 0))
    approved = int(outcomes.get("approved_not_sold", 0))
    expired = int(outcomes.get("expired_waiting_approval", 0))
    discarded = int(outcomes.get("discarded_by_store", 0))
    return [
        {"key": "sold", "label": f"{sold} vendidas", "count": sold, "tone": "won"},
        {"key": "approved_not_sold", "label": f"{approved} aprobadas", "count": approved, "tone": "hatch"},
        {"key": "expired_waiting_approval", "label": f"{expired} sin aprobar", "count": expired, "tone": "neutral"},
        {"key": "discarded_by_store", "label": f"{discarded} descartadas", "count": discarded, "tone": "stripe"},
    ]


def _build_weekly_buckets(
    records: Sequence[Dict[str, Any]],
    vista: str,
    scope: ActivityScope,
    now_dt: datetime,
) -> List[Dict[str, Any]]:
    today_mx = _mx_date(now_dt)
    current_monday = today_mx - timedelta(days=today_mx.weekday())
    week_starts = [current_monday - timedelta(days=7 * (11 - i)) for i in range(12)]
    buckets: Dict[date, Dict[str, Any]] = {
        ws: {"primary": 0, "secondary": 0, "amount": 0.0} for ws in week_starts
    }
    oldest_ws = week_starts[0]

    for rec in records:
        if rec.get("removed") is True:
            continue
        dt = _parse_dt(rec.get("created_at"))
        if dt is None:
            continue
        d_mx = _mx_date(dt)
        ws = d_mx - timedelta(days=d_mx.weekday())
        if ws < oldest_ws or ws not in buckets:
            continue
        b = buckets[ws]
        out = str(rec.get("outcome") or "open")
        amt = rec.get("amount")

        if vista == "venta":
            if out == "won":
                b["primary"] += 1
                if isinstance(amt, (int, float)):
                    b["amount"] += float(amt)
            else:
                b["secondary"] += 1
        elif vista == "compra":
            if out == "bought":
                b["primary"] += 1
                if isinstance(amt, (int, float)):
                    b["amount"] += float(amt)
            else:
                b["secondary"] += 1
        elif vista == "comision":
            if out == "closed":
                b["primary"] += 1
                if isinstance(rec.get("commission_amount"), (int, float)):
                    b["amount"] += float(rec["commission_amount"])
            else:
                b["secondary"] += 1
        else:  # callcenter
            if out == "sold":
                b["primary"] += 1
                if isinstance(amt, (int, float)):
                    b["amount"] += float(amt)
            else:
                b["secondary"] += 1

    out_list: List[Dict[str, Any]] = []
    for ws in week_starts:
        b = buckets[ws]
        out_list.append(
            {
                "week_start": ws.strftime("%Y-%m-%d"),
                "label": f"{ws.day} {_MONTHS_ES[ws.month]}",
                "primary": b["primary"],
                "secondary": b["secondary"],
                "amount": round(b["amount"], 2) if scope.amounts else None,
            }
        )
    return out_list


def _compute_lost_price_strip(
    lost_price_recs: Sequence[Dict[str, Any]],
    settings: ActivitySettings,
    market_doc: Optional[Dict[str, Any]],
    scope: ActivityScope,
) -> Optional[Dict[str, Any]]:
    if not scope.prices or not lost_price_recs:
        return None
    min_quotes = int(settings.min_quotes_for_winning_price)
    eligible = [
        r
        for r in lost_price_recs
        if int(r.get("quotes_count") or 0) >= min_quotes
        and isinstance(r.get("winning_unit_price"), (int, float))
    ]
    your_prices = [
        float(r["your_unit_price"])
        for r in eligible
        if isinstance(r.get("your_unit_price"), (int, float))
    ]
    win_prices = [float(r["winning_unit_price"]) for r in eligible]
    if not your_prices or not win_prices:
        return None
    your_med = round(float(statistics.median(your_prices)), 2)
    win_med = round(float(statistics.median(win_prices)), 2)
    all_vals = your_prices + win_prices
    for r in eligible:
        for p in r.get("other_prices") or []:
            if isinstance(p, (int, float)):
                all_vals.append(float(p))
    min_p = round(min(all_vals), 2)
    max_p = round(max(all_vals), 2)

    strip: Dict[str, Any] = {
        "min_price": min_p,
        "max_price": max_p,
        "winning_price": win_med,
        "your_price": your_med,
    }
    if scope.market and market_doc and market_doc.get("status") == "ok":
        ok_cats = [c for c in (market_doc.get("by_categoria") or []) if c.get("status") == "ok"]
        if ok_cats and isinstance(ok_cats[0].get("zone_p25"), (int, float)) and isinstance(ok_cats[0].get("zone_p75"), (int, float)):
            zmed = float(ok_cats[0].get("zone_median") or 1.0)
            if zmed > 0:
                strip["zone_p25"] = round(win_med * (float(ok_cats[0]["zone_p25"]) / zmed), 2)
                strip["zone_p75"] = round(win_med * (float(ok_cats[0]["zone_p75"]) / zmed), 2)
    return strip


def _rank_insights(
    *,
    vista: str,
    cur_recs: Sequence[Dict[str, Any]],
    prev_recs: Sequence[Dict[str, Any]],
    cur_agg: Dict[str, Any],
    scope: ActivityScope,
    settings: ActivitySettings,
    market_doc: Optional[Dict[str, Any]],
    now_dt: datetime,
) -> List[Dict[str, Any]]:
    weights = settings.insight_weights or {}
    candidates: List[Tuple[float, Dict[str, Any]]] = []
    min_quotes = int(settings.min_quotes_for_winning_price)

    if vista == "venta":
        lost_price_recs = [r for r in cur_recs if r.get("outcome") == "lost_price" and not r.get("removed")]
        if lost_price_recs:
            w = float(weights.get("lost_price", 1.0))
            fam_counts: Dict[str, int] = defaultdict(int)
            gaps: List[float] = []
            pcts: List[float] = []
            for r in lost_price_recs:
                fam = str((r.get("part") or {}).get("categoria_name") or "Otras")
                fam_counts[fam] += 1
                if int(r.get("quotes_count") or 0) >= min_quotes:
                    yp = r.get("your_unit_price")
                    wp = r.get("winning_unit_price")
                    if isinstance(yp, (int, float)) and isinstance(wp, (int, float)) and yp > wp > 0:
                        gaps.append(float(yp) - float(wp))
                        pcts.append(((float(yp) - float(wp)) / float(yp)) * 100.0)
            top_fams = [f for f, _ in sorted(fam_counts.items(), key=lambda x: (-x[1], x[0]))[:2]]
            avg_gap = round(sum(gaps) / len(gaps), 2) if (gaps and scope.prices) else None
            pct_below = round(sum(pcts) / len(pcts), 1) if (pcts and scope.prices) else None
            score = (avg_gap * len(lost_price_recs) * w) if avg_gap else (len(lost_price_recs) * 100.0 * w)
            strip = _compute_lost_price_strip(lost_price_recs, settings, market_doc, scope)
            candidates.append(
                (
                    score,
                    {
                        "type": "lost_price",
                        "filter_outcome": "lost_price",
                        "filter_categoria": None,
                        "params": {
                            "count": len(lost_price_recs),
                            "avg_gap": avg_gap,
                            "pct_below": pct_below,
                            "top_families": top_fams,
                        },
                        "strip": strip,
                    },
                )
            )

        if scope.market and market_doc and isinstance(market_doc.get("speed"), dict):
            spd = market_doc["speed"]
            if spd.get("status") == "ok":
                ym = spd.get("your_median_min")
                zm = spd.get("zone_median_min")
                if isinstance(ym, (int, float)) and isinstance(zm, (int, float)) and zm > 0 and ym >= 1.5 * zm:
                    w = float(weights.get("slow_response", 1.2))
                    score = float(cur_agg["total"]) * w * (float(ym) / float(zm))
                    candidates.append(
                        (
                            score,
                            {
                                "type": "slow_response",
                                "filter_outcome": None,
                                "filter_categoria": None,
                                "params": {
                                    "count": cur_agg["total"],
                                    "your_median_min": round(float(ym), 1),
                                    "zone_median_min": round(float(zm), 1),
                                },
                                "strip": None,
                            },
                        )
                    )

        cannot_recs = [r for r in cur_recs if r.get("outcome") == "cannot_supply" and not r.get("removed")]
        if cannot_recs:
            w = float(weights.get("cannot_supply", 0.9))
            fam_counts = defaultdict(int)
            for r in cannot_recs:
                fam = str((r.get("part") or {}).get("categoria_name") or "Otras")
                fam_counts[fam] += 1
            top_fam, top_cnt = max(fam_counts.items(), key=lambda x: (x[1], x[0]))
            candidates.append(
                (
                    len(cannot_recs) * 50.0 * w,
                    {
                        "type": "cannot_supply",
                        "filter_outcome": "cannot_supply",
                        "filter_categoria": None,
                        "params": {
                            "count": len(cannot_recs),
                            "top_family": top_fam,
                            "top_family_count": top_cnt,
                        },
                        "strip": None,
                    },
                )
            )

        late_recs = [r for r in cur_recs if r.get("outcome") == "lost_late" and not r.get("removed")]
        if late_recs:
            w = float(weights.get("lost_late", 0.8))
            candidates.append(
                (
                    len(late_recs) * 50.0 * w,
                    {
                        "type": "lost_late",
                        "filter_outcome": "lost_late",
                        "filter_categoria": None,
                        "params": {"count": len(late_recs)},
                        "strip": None,
                    },
                )
            )

        canceled_recs = [r for r in cur_recs if r.get("outcome") == "canceled_by_you" and not r.get("removed")]
        if canceled_recs:
            w = float(weights.get("canceled_by_you", 1.1))
            candidates.append(
                (
                    len(canceled_recs) * 60.0 * w,
                    {
                        "type": "canceled_by_you",
                        "filter_outcome": "canceled_by_you",
                        "filter_categoria": None,
                        "params": {"count": len(canceled_recs)},
                        "strip": None,
                    },
                )
            )

    elif vista == "compra":
        no_off_recs = [r for r in cur_recs if r.get("outcome") == "no_offers" and not r.get("removed")]
        if no_off_recs:
            w = float(weights.get("no_offers", 1.1))
            oldest = min(no_off_recs, key=lambda r: _parse_dt(r.get("created_at")) or now_dt)
            oldest_dt = _parse_dt(oldest.get("created_at")) or now_dt
            oldest_days = max(1, int((now_dt - oldest_dt).total_seconds() // 86400))
            oldest_part = str((oldest.get("part") or {}).get("name") or "")
            with_offers_reach = [
                int(r.get("reach_count") or 0)
                for r in cur_recs
                if not r.get("removed") and int(r.get("quotes_count") or 0) > 0
            ]
            avg_reach_with = round(sum(with_offers_reach) / len(with_offers_reach)) if with_offers_reach else 0
            candidates.append(
                (
                    len(no_off_recs) * 70.0 * w,
                    {
                        "type": "no_offers",
                        "filter_outcome": "no_offers",
                        "filter_categoria": None,
                        "params": {
                            "count": len(no_off_recs),
                            "oldest_days": oldest_days,
                            "oldest_part": oldest_part,
                            "low_reach_threshold": 8,
                            "avg_reach_with_offers": avg_reach_with,
                        },
                        "strip": None,
                    },
                )
            )

        canc_store_recs = [r for r in cur_recs if r.get("outcome") == "canceled_by_store" and not r.get("removed")]
        if canc_store_recs:
            w = float(weights.get("canceled_by_store", 1.3))
            store_cnts: Dict[str, int] = defaultdict(int)
            for r in canc_store_recs:
                if r.get("counterpart_name"):
                    store_cnts[str(r["counterpart_name"])] += 1
            top_store = max(store_cnts.items(), key=lambda x: x[1])[0] if store_cnts else ""
            candidates.append(
                (
                    len(canc_store_recs) * 80.0 * w,
                    {
                        "type": "canceled_by_store",
                        "filter_outcome": "canceled_by_store",
                        "filter_categoria": None,
                        "params": {
                            "count": len(canc_store_recs),
                            "top_store": top_store,
                            "reason": "no pudo surtir",
                        },
                        "strip": None,
                    },
                )
            )

        late_deliv = [
            r
            for r in cur_recs
            if not r.get("removed")
            and r.get("outcome") == "bought"
            and isinstance((r.get("delivery") or {}).get("late_minutes"), (int, float))
            and float((r.get("delivery") or {})["late_minutes"]) > 0
        ]
        if late_deliv:
            w = float(weights.get("late_deliveries", 1.0))
            avg_late = round(
                sum(float(r["delivery"]["late_minutes"]) for r in late_deliv) / len(late_deliv), 1
            )
            candidates.append(
                (
                    len(late_deliv) * 60.0 * w,
                    {
                        "type": "late_deliveries",
                        "filter_outcome": "bought",
                        "filter_categoria": None,
                        "params": {"count": len(late_deliv), "avg_late_min": avg_late},
                        "strip": None,
                    },
                )
            )

        if scope.market and market_doc and market_doc.get("status") == "ok":
            above = [
                c
                for c in (market_doc.get("by_categoria") or [])
                if c.get("status") == "ok" and isinstance(c.get("delta_pct"), (int, float)) and float(c["delta_pct"]) >= 10.0
            ]
            if above:
                worst = max(above, key=lambda c: float(c["delta_pct"]))
                w = float(weights.get("paying_above_zone", 1.0))
                score = float(worst.get("sample_count") or 1) * float(worst["delta_pct"]) * w
                candidates.append(
                    (
                        score,
                        {
                            "type": "paying_above_zone",
                            "filter_outcome": "bought",
                            "filter_categoria": int(worst["categoria_id"]),
                            "params": {
                                "count": int(worst.get("sample_count") or 0),
                                "categoria_name": str(worst.get("categoria_name") or ""),
                                "delta_pct": round(float(worst["delta_pct"]), 1),
                            },
                            "strip": None,
                        },
                    )
                )

        first_med = _median_or_none(cur_agg["first_offer_samples"], 1)
        if first_med is not None:
            w = float(weights.get("response_speed", 0.3))
            candidates.append(
                (
                    10.0 * w,
                    {
                        "type": "response_speed",
                        "filter_outcome": None,
                        "filter_categoria": None,
                        "params": {
                            "count": cur_agg["total"],
                            "your_median_min": first_med,
                            "first_offer_median_min": first_med,
                        },
                        "strip": None,
                    },
                )
            )

    elif vista == "comision":
        lost_wait = [r for r in cur_recs if r.get("outcome") == "lost_waiting_price" and not r.get("removed")]
        if lost_wait:
            w = float(weights.get("lost_waiting_price", 1.3))
            waits = [float(r["wait_minutes"]) for r in lost_wait if isinstance(r.get("wait_minutes"), (int, float))]
            avg_wait = round(sum(waits) / len(waits), 1) if waits else None
            closed_wait = _median_or_none(cur_agg["wait_closed"], 1)
            candidates.append(
                (
                    len(lost_wait) * 80.0 * w,
                    {
                        "type": "lost_waiting_price",
                        "filter_outcome": "lost_waiting_price",
                        "filter_categoria": None,
                        "params": {
                            "count": len(lost_wait),
                            "avg_wait_min": avg_wait,
                            "closed_wait_min": closed_wait,
                        },
                        "strip": None,
                    },
                )
            )

        # Margin drop by category vs previous period
        def _cat_margins(recs_list: Sequence[Dict[str, Any]]) -> Dict[int, Tuple[str, float, float, int]]:
            acc: Dict[int, List[Any]] = {}
            for r in recs_list:
                if r.get("outcome") != "closed" or r.get("removed"):
                    continue
                p = r.get("part") or {}
                cid = int(p.get("categoria_id") or 0)
                if cid <= 0:
                    continue
                cname = str(p.get("categoria_name") or f"Categoría {cid}")
                comm = r.get("commission_amount")
                cost = r.get("supplier_cost")
                if isinstance(comm, (int, float)) and isinstance(cost, (int, float)) and cost > 0:
                    if cid not in acc:
                        acc[cid] = [cname, 0.0, 0.0, 0]
                    acc[cid][1] += float(comm)
                    acc[cid][2] += float(cost)
                    acc[cid][3] += 1
            return {cid: (v[0], v[1], v[2], v[3]) for cid, v in acc.items()}

        cur_m = _cat_margins(cur_recs)
        prev_m = _cat_margins(prev_recs)
        best_drop: Optional[Tuple[float, int, str, float, float, int]] = None
        for cid, (cname, c_comm, c_cost, c_cnt) in cur_m.items():
            if cid not in prev_m or c_cost <= 0 or prev_m[cid][2] <= 0:
                continue
            cur_pct = (c_comm / c_cost) * 100.0
            prev_pct = (prev_m[cid][1] / prev_m[cid][2]) * 100.0
            diff = prev_pct - cur_pct
            if diff >= 3.0 and (best_drop is None or diff > best_drop[0]):
                best_drop = (diff, cid, cname, cur_pct, prev_pct, c_cnt)
        if best_drop is not None:
            diff, cid, cname, cur_pct, prev_pct, c_cnt = best_drop
            w = float(weights.get("margin_drop", 1.0))
            candidates.append(
                (
                    diff * c_cnt * 10.0 * w,
                    {
                        "type": "margin_drop",
                        "filter_outcome": "closed",
                        "filter_categoria": cid,
                        "params": {
                            "count": c_cnt,
                            "categoria_name": cname,
                            "current_pct": round(cur_pct, 1),
                            "previous_pct": round(prev_pct, 1),
                        },
                        "strip": None,
                    },
                )
            )

        # Client drop (>=30% fewer requests vs previous period)
        cur_talleres: Dict[str, Tuple[str, int]] = {}
        prev_talleres: Dict[str, int] = defaultdict(int)
        for r in cur_recs:
            if r.get("removed"):
                continue
            tg = _str_id(r.get("counterpart_group_id"))
            if tg:
                prev_name = cur_talleres.get(tg, (str(r.get("counterpart_name") or ""), 0))[0]
                cur_talleres[tg] = (prev_name or str(r.get("counterpart_name") or ""), cur_talleres.get(tg, ("", 0))[1] + 1)
        for r in prev_recs:
            if r.get("removed"):
                continue
            tg = _str_id(r.get("counterpart_group_id"))
            if tg:
                prev_talleres[tg] += 1
        worst_client: Optional[Tuple[float, str, str, int, int]] = None
        for tg, p_cnt in prev_talleres.items():
            if p_cnt < 3:
                continue
            t_name, c_cnt = cur_talleres.get(tg, ("", 0))
            if not t_name:
                t_name = next((str(r.get("counterpart_name") or "") for r in prev_recs if _str_id(r.get("counterpart_group_id")) == tg), "Un taller")
            drop_pct = ((p_cnt - c_cnt) / p_cnt) * 100.0
            if drop_pct >= 30.0 and (worst_client is None or (p_cnt - c_cnt) > worst_client[0]):
                worst_client = (float(p_cnt - c_cnt), tg, t_name, c_cnt, p_cnt)
        if worst_client is not None:
            diff_cnt, tg, t_name, c_cnt, p_cnt = worst_client
            drop_pct = round(((p_cnt - c_cnt) / p_cnt) * 100.0, 1)
            w = float(weights.get("client_drop", 1.1))
            candidates.append(
                (
                    diff_cnt * 20.0 * w,
                    {
                        "type": "client_drop",
                        "filter_outcome": None,
                        "filter_categoria": None,
                        "params": {
                            "count": c_cnt,
                            "counterpart_group_id": tg,
                            "taller_name": t_name,
                            "drop_pct": drop_pct,
                            "current_count": c_cnt,
                            "previous_count": p_cnt,
                        },
                        "strip": None,
                    },
                )
            )

    else:  # callcenter
        exp_recs = [r for r in cur_recs if r.get("outcome") == "expired_waiting_approval" and not r.get("removed")]
        if exp_recs:
            w = float(weights.get("expired_waiting_approval", 1.3))
            by_store: Dict[str, Tuple[str, int]] = {}
            for r in exp_recs:
                sg = _str_id(r.get("store_group_id"))
                sn = str(r.get("store_name") or "")
                if sg:
                    by_store[sg] = (sn or by_store.get(sg, ("", 0))[0], by_store.get(sg, ("", 0))[1] + 1)
            top_sg, (top_sn, _) = max(by_store.items(), key=lambda x: x[1][1]) if by_store else ("", ("", 0))
            top_store_waits = [
                float(r["approval_wait_minutes"])
                for r in cur_recs
                if _str_id(r.get("store_group_id")) == top_sg and isinstance(r.get("approval_wait_minutes"), (int, float))
            ]
            other_waits = [
                float(r["approval_wait_minutes"])
                for r in cur_recs
                if _str_id(r.get("store_group_id")) != top_sg and isinstance(r.get("approval_wait_minutes"), (int, float))
            ]
            exp_waits = [
                float(r["approval_wait_minutes"])
                for r in exp_recs
                if isinstance(r.get("approval_wait_minutes"), (int, float))
            ]
            candidates.append(
                (
                    len(exp_recs) * 80.0 * w,
                    {
                        "type": "expired_waiting_approval",
                        "filter_outcome": "expired_waiting_approval",
                        "filter_categoria": None,
                        "params": {
                            "count": len(exp_recs),
                            "top_store": top_sn,
                            "store_name": top_sn,
                            "store_group_id": top_sg or None,
                            "store_approval_min": _median_or_none(top_store_waits, 1),
                            "other_approval_min": _median_or_none(other_waits, 1),
                            "buyer_ordered_after_min": _median_or_none(exp_waits, 1),
                        },
                        "strip": None,
                    },
                )
            )

        disc_recs = [r for r in cur_recs if r.get("outcome") == "discarded_by_store" and not r.get("removed")]
        if disc_recs:
            w = float(weights.get("discarded_by_store", 1.0))
            fam_cnts: Dict[str, int] = defaultdict(int)
            for r in disc_recs:
                fam_cnts[str((r.get("part") or {}).get("categoria_name") or "Otras")] += 1
            top_fam, top_cnt = max(fam_cnts.items(), key=lambda x: (x[1], x[0]))
            candidates.append(
                (
                    len(disc_recs) * 60.0 * w,
                    {
                        "type": "discarded_by_store",
                        "filter_outcome": "discarded_by_store",
                        "filter_categoria": None,
                        "params": {
                            "count": len(disc_recs),
                            "top_family": top_fam,
                            "top_family_count": top_cnt,
                        },
                        "strip": None,
                    },
                )
            )

        sold_cnt = int(cur_agg["outcomes"].get("sold", 0))
        app_not_sold = int(cur_agg["outcomes"].get("approved_not_sold", 0))
        approved_total = sold_cnt + app_not_sold
        if approved_total > 0:
            w = float(weights.get("approved_conversion", 0.8))
            per_100 = round((sold_cnt / approved_total) * 100.0, 1)
            store_per_100 = 0.0
            store_gids = sorted({_str_id(r.get("store_group_id")) for r in cur_recs if _str_id(r.get("store_group_id"))})
            cc_offer_ids = {_str_id(r.get("offer_id")) for r in cur_recs if _str_id(r.get("offer_id"))}
            created_dts = [_parse_dt(r.get("created_at")) for r in cur_recs if _parse_dt(r.get("created_at")) is not None]
            if store_gids and created_dts:
                sell_flt: Dict[str, Any] = {
                    "group_id": {"$in": store_gids},
                    "side": "sell",
                    "source": "marketplace",
                    "removed": {"$ne": True},
                    "created_at": {"$gte": min(created_dts), "$lte": max(created_dts)},
                }
                sell_recs = repo.find_records(sell_flt, projection={"_id": 1, "offer_id": 1, "outcome": 1, "sent_at": 1})
                own_quoted = [
                    sr for sr in sell_recs
                    if _str_id(sr.get("offer_id")) not in cc_offer_ids
                    and (
                        sr.get("sent_at") is not None
                        or sr.get("outcome") in {"won", "lost_price", "lost_other", "lost_late", "buyer_no_order", "canceled_by_you", "canceled_by_buyer"}
                    )
                ]
                if own_quoted:
                    own_won = sum(1 for sr in own_quoted if sr.get("outcome") == "won")
                    store_per_100 = round((own_won / len(own_quoted)) * 100.0, 1)
            candidates.append(
                (
                    approved_total * 20.0 * w,
                    {
                        "type": "approved_conversion",
                        "filter_outcome": "approved_not_sold",
                        "filter_categoria": None,
                        "params": {
                            "count": approved_total,
                            "your_per_100": per_100,
                            "store_per_100": store_per_100,
                        },
                        "strip": None,
                    },
                )
            )

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in candidates[:3]]


def _compute_needs_decision(group_id: str) -> Tuple[int, Optional[str]]:
    read_db = repo.get_read_db()
    if read_db is None:
        return 0, None
    try:
        orders = list(
            read_db["Orders"].find(
                {
                    "group": group_id,
                    "$or": [
                        {"status": "CANCELED", "cancellation.by": "seller"},
                        {"delivery_failures.0": {"$exists": True}},
                    ],
                },
                {
                    "_id": 1,
                    "status": 1,
                    "cancellation": 1,
                    "delivery_failures": 1,
                    "part_request": 1,
                    "vehicle": 1,
                },
            )
        )
    except Exception:
        return 0, None

    pr_ids = [
        _str_id((o.get("part_request") or {}).get("_id"))
        for o in orders
        if _str_id((o.get("part_request") or {}).get("_id"))
    ]
    live_pr_map: Dict[str, Dict[str, Any]] = {}
    if pr_ids:
        variants: List[Any] = []
        for pid in set(pr_ids):
            variants.extend(_id_query_variants(pid))
        try:
            for pr in read_db["PartRequests"].find(
                {"_id": {"$in": variants}}, {"_id": 1, "isActive": 1, "last_cancellation": 1}
            ):
                live_pr_map[_str_id(pr.get("_id"))] = pr
        except Exception:
            pass

    deciding: List[Dict[str, Any]] = []
    for o in orders:
        oid = _str_id(o.get("_id"))
        st = str(o.get("status") or "")
        canc = o.get("cancellation") or {}
        if st == "CANCELED" and isinstance(canc, dict) and canc.get("by") == "seller":
            pr_snap = o.get("part_request") or {}
            pr_id = _str_id(pr_snap.get("_id"))
            pr_live = live_pr_map.get(pr_id) if pr_id else None
            pr_src = pr_live or pr_snap
            is_active = bool(pr_src.get("isActive"))
            last_canc = pr_src.get("last_cancellation") or {}
            if is_active and _str_id(last_canc.get("order_id")) == oid:
                deciding.append(o)
                continue
        if st not in {"CANCELED", "IN_PERSON_CANCELED", "RECIEVED", "IN_PERSON_COMPLETED"}:
            if open_issue(o.get("delivery_failures")) is not None:
                deciding.append(o)

    if not deciding:
        return 0, None

    first = deciding[0]
    pr_snap = first.get("part_request") or {}
    part_info = pr_snap.get("part") or {}
    part_name = str(part_info.get("tipoParteDescripcion") or part_info.get("name") or "la pieza").strip()
    veh = pr_snap.get("vehicleInformation") or first.get("vehicle") or {}
    model = str((veh or {}).get("model") or (veh or {}).get("maker") or "").strip()
    if str(first.get("status") or "") == "CANCELED":
        summary = (
            f"La tienda no pudo surtir {part_name} del {model}."
            if model
            else f"La tienda no pudo surtir {part_name}."
        )
    else:
        summary = (
            f"Un envío de {part_name} necesita tu decisión."
            if part_name
            else "Una entrega necesita tu decisión."
        )
    return len(deciding), summary


def _compute_waiting_price_count(group_id: str) -> int:
    read_db = repo.get_read_db()
    if read_db is None:
        return 0
    try:
        pr_docs = list(
            read_db["PartRequests"].find(
                {"commissioner_group": group_id, "isActive": True, "removed": {"$ne": True}},
                {"_id": 1},
            )
        )
        if pr_docs:
            req_variants: List[Any] = []
            for p in pr_docs:
                req_variants.extend(_id_query_variants(_str_id(p.get("_id"))))
            waiting_reqs = {
                _str_id(o.get("request_id"))
                for o in read_db["Offers"].find(
                    {"request_id": {"$in": req_variants}, "status": "Pending_Approval"},
                    {"request_id": 1},
                )
            }
            waiting_reqs.discard("")
            if waiting_reqs:
                return len(waiting_reqs)
    except Exception:
        pass
    return repo.count_records(
        {"group_id": group_id, "side": "commission", "outcome": "open", "wait_minutes": {"$ne": None}}
    )


def _has_network_counterparts(group_id: str) -> bool:
    if repo.has_any_records(group_id, "commission"):
        return True
    read_db = repo.get_read_db()
    if read_db is None:
        return False
    try:
        if read_db["CommissionerInvites"].find_one(
            {"commissioner_group_id": group_id, "status": "ACCEPTED"}, {"_id": 1}
        ):
            return True
        list_doc = read_db["Lists"].find_one(
            {"group_id": group_id, "groups.0": {"$exists": True}}, {"_id": 1}
        )
        return list_doc is not None
    except Exception:
        return False


def _has_linked_stores(group_id: str) -> bool:
    if repo.has_any_records(group_id, "callcenter"):
        return True
    read_db = repo.get_read_db()
    if read_db is None:
        return False
    try:
        doc = read_db["callcenterConnection"].find_one(
            {"$or": [{"callcenter_group": group_id}, {"group_id": group_id}]}, {"_id": 1}
        )
        return doc is not None
    except Exception:
        return False


def _last_activity_at(scope: ActivityScope, side: str) -> Optional[str]:
    flt = _base_scope_filter(scope, side)
    flt["removed"] = {"$ne": True}
    docs = repo.find_records(flt, sort=[("created_at", -1)], limit=1)
    if not docs:
        return None
    return _iso_z(docs[0].get("created_at"))


def _wider_days_available(scope: ActivityScope, side: str, current_days: int, now_dt: datetime) -> Optional[int]:
    for candidate in (7, 30, 90):
        if candidate <= current_days:
            continue
        _, start_utc, end_utc, _, _, _, _ = _mx_day_bounds(candidate, now_dt)
        flt = _base_scope_filter(scope, side)
        flt["removed"] = {"$ne": True}
        flt["created_at"] = {"$gte": start_utc, "$lt": end_utc}
        if repo.count_records(flt) > 0:
            return candidate
    return None


class ActivityReadService:
    @staticmethod
    def get_status(scope: ActivityScope) -> Dict[str, Any]:
        last_projected_at = repo.get_last_projected_at(scope.group_id)
        ready = (last_projected_at is not None) or repo.has_any_records(scope.group_id)
        now_dt = _utc()
        _, start_30, end_30, _, _, _, _ = _mx_day_bounds(30, now_dt)

        views_out: List[Dict[str, Any]] = []
        for view in scope.offered_views:
            side = VIEW_TO_SIDE[view["key"]]
            flt = _base_scope_filter(scope, side)
            flt["removed"] = {"$ne": True}
            flt["created_at"] = {"$gte": start_30, "$lt": end_30}
            cnt = repo.count_records(flt)
            summary_line = f"{cnt} en los últimos 30 días" if cnt > 0 else "Sin actividad en 30 días"
            views_out.append({**view, "summary_line": summary_line})

        return {
            "enabled": True,
            "market_enabled": bool(scope.effective_settings.market_enabled),
            "views": views_out,
            "default_view": scope.default_view,
            "last_projected_at": _iso_z(last_projected_at),
            "ready": ready,
            "scope": {
                "all_records": scope.all_records,
                "amounts": scope.amounts,
                "market": scope.market,
                "prices": scope.prices,
            },
            "store_name": scope.store_name,
            "owner_name": scope.owner_name,
            "is_owner": scope.is_owner,
        }

    @staticmethod
    def get_resumen(
        scope: ActivityScope,
        vista: str,
        days: int,
        *,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if days not in (7, 30, 90):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="days debe ser 7, 30 o 90.")

        now_dt = _utc(now)
        side = VIEW_TO_SIDE[vista]
        settings = scope.effective_settings
        last_projected_at = repo.get_last_projected_at(scope.group_id)
        ready = (last_projected_at is not None) or repo.has_any_records(scope.group_id)

        prev_start_utc, start_utc, end_utc, _, _, _, _ = _mx_day_bounds(days, now_dt)

        # Load current period, previous period, and 12-week window records (filtered by actor if needed)
        today_mx = _mx_date(now_dt)
        week_12_start_mx = (today_mx - timedelta(days=today_mx.weekday())) - timedelta(days=7 * 11)
        week_12_start_utc = datetime(
            week_12_start_mx.year, week_12_start_mx.month, week_12_start_mx.day, 0, 0, 0, tzinfo=MEXICO_TZ
        ).astimezone(timezone.utc)
        earliest_utc = min(prev_start_utc, week_12_start_utc)

        flt = _base_scope_filter(scope, side)
        flt["removed"] = {"$ne": True}
        flt["created_at"] = {"$gte": earliest_utc, "$lt": end_utc}
        all_window_recs = repo.find_records(flt, sort=[("created_at", -1), ("_id", -1)])

        cur_recs: List[Dict[str, Any]] = []
        prev_recs: List[Dict[str, Any]] = []
        for rec in all_window_recs:
            dt = _parse_dt(rec.get("created_at"))
            if dt is None:
                continue
            if start_utc <= dt < end_utc:
                cur_recs.append(rec)
            elif prev_start_utc <= dt < start_utc:
                prev_recs.append(rec)

        min_quotes = int(settings.min_quotes_for_winning_price)
        cur_agg = _count_window_from_records(cur_recs, side, min_quotes_for_winning_price=min_quotes)
        prev_agg = _count_window_from_records(prev_recs, side, min_quotes_for_winning_price=min_quotes)
        total_count = cur_agg["total"]
        low_sample = 0 < total_count < int(settings.low_sample_records)

        low_sample_records = (
            [_serialize_record_summary(r, scope, settings) for r in cur_recs[:10]]
            if low_sample
            else []
        )

        headline_counts = _headline_from_agg(vista, cur_agg)
        previous_counts = _headline_from_agg(vista, prev_agg)

        bought_cnt = cur_agg["bought_count"]
        savings_measurable = bought_cnt > 0 and cur_agg["savings_eligible_count"] >= (bought_cnt / 2.0)

        amounts_out: Optional[Dict[str, Any]] = None
        if scope.amounts:
            if vista == "venta":
                avg_gap = (
                    round(cur_agg["lost_price_gap_sum"] / cur_agg["lost_price_count"], 2)
                    if (scope.prices and cur_agg["lost_price_count"] > 0)
                    else None
                )
                amounts_out = {
                    "sold": cur_agg["sold"],
                    "previous_sold": prev_agg["sold"],
                    "lost_price_avg_gap": avg_gap,
                }
            elif vista == "compra":
                amounts_out = {
                    "spent": cur_agg["spent"],
                    "saved": cur_agg["saved"] if savings_measurable else None,
                    "previous_spent": prev_agg["spent"],
                    "previous_saved": prev_agg["saved"] if savings_measurable else None,
                }
            elif vista == "comision":
                comm_pct = (
                    round((cur_agg["commission"] / cur_agg["supplier_cost"]) * 100.0, 1)
                    if cur_agg["supplier_cost"] > 0
                    else 0.0
                )
                amounts_out = {
                    "commission": cur_agg["commission"],
                    "taller_paid": cur_agg["taller_paid"],
                    "supplier_cost": cur_agg["supplier_cost"],
                    "commission_pct": comm_pct,
                    "previous_commission": prev_agg["commission"],
                }
            else:
                amounts_out = {
                    "cc_sales": cur_agg["cc_sales"],
                    "previous_cc_sales": prev_agg["cc_sales"],
                }

        market_doc: Optional[Dict[str, Any]] = None
        if vista in ("compra", "venta") and scope.market and settings.market_enabled:
            market_doc = repo.get_market_doc(scope.group_id, side, days)

        market_preview: Optional[List[Dict[str, Any]]] = None
        if vista in ("compra", "venta") and scope.market and settings.market_enabled and market_doc:
            ok_cats = [
                c
                for c in (market_doc.get("by_categoria") or [])
                if isinstance(c, dict) and c.get("status") == "ok"
            ]
            ok_cats.sort(key=lambda c: abs(float(c.get("delta_pct") or 0.0)), reverse=True)
            market_preview = ok_cats[:2]

        insights = (
            []
            if (low_sample or total_count == 0)
            else _rank_insights(
                vista=vista,
                cur_recs=cur_recs,
                prev_recs=prev_recs,
                cur_agg=cur_agg,
                scope=scope,
                settings=settings,
                market_doc=market_doc,
                now_dt=now_dt,
            )
        )

        counterparts_preview: Optional[List[Dict[str, Any]]] = None
        if vista == "compra":
            by_cp: Dict[str, Dict[str, Any]] = {}
            for r in cur_recs:
                if r.get("outcome") != "bought":
                    continue
                cgid = _str_id(r.get("counterpart_group_id"))
                if not cgid:
                    continue
                entry = by_cp.get(cgid)
                if entry is None:
                    entry = {
                        "group_id": cgid,
                        "name": str(r.get("counterpart_name") or ""),
                        "orders_count": 0,
                        "on_time_count": 0,
                        "_amount": 0.0,
                    }
                    by_cp[cgid] = entry
                entry["orders_count"] += 1
                deliv = r.get("delivery") or {}
                if deliv.get("received_at") is not None and float(deliv.get("late_minutes") or 0.0) <= 0.0:
                    entry["on_time_count"] += 1
                if isinstance(r.get("amount"), (int, float)):
                    entry["_amount"] += float(r["amount"])
            cp_rows = sorted(
                by_cp.values(),
                key=lambda x: (-x["_amount"], -x["orders_count"], x["name"]),
            )[:3]
            counterparts_preview = []
            for row in cp_rows:
                item: Dict[str, Any] = {
                    "group_id": row["group_id"],
                    "name": row["name"],
                    "orders_count": row["orders_count"],
                    "on_time_count": row["on_time_count"],
                    "on_time_pct": round((row["on_time_count"] / row["orders_count"]) * 100.0, 1)
                    if row["orders_count"] > 0
                    else None,
                }
                if scope.amounts:
                    item["amount"] = round(row["_amount"], 2)
                counterparts_preview.append(item)

        stores_preview: Optional[List[Dict[str, Any]]] = None
        if vista == "callcenter":
            stores_preview = ActivityReadService._aggregate_callcenter_stores(cur_recs, scope)[:3]

        needs_decision_count: Optional[int] = None
        needs_decision_summary: Optional[str] = None
        if vista == "compra":
            needs_decision_count, needs_decision_summary = _compute_needs_decision(scope.group_id)

        waiting_price_count: Optional[int] = None
        if vista == "comision":
            waiting_price_count = _compute_waiting_price_count(scope.group_id)

        has_network = _has_network_counterparts(scope.group_id) if vista == "comision" else False
        has_linked = _has_linked_stores(scope.group_id) if vista == "callcenter" else False

        last_act = _last_activity_at(scope, side)
        wider_days = _wider_days_available(scope, side, days, now_dt) if (total_count == 0 and last_act) else None

        return {
            "vista": vista,
            "days": days,
            "ready": ready,
            "is_owner": scope.is_owner,
            "total_count": total_count,
            "low_sample": low_sample,
            "low_sample_records": low_sample_records,
            "headline_counts": headline_counts,
            "previous_counts": previous_counts,
            "amounts": amounts_out,
            "savings_measurable": savings_measurable,
            "single_offer_bought_count": cur_agg["single_offer_bought_count"],
            "bar_segments": _bar_segments_from_agg(vista, cur_agg),
            "weekly_buckets": _build_weekly_buckets(all_window_recs, vista, scope, now_dt),
            "insights": insights,
            "market_preview": market_preview,
            "counterparts_preview": counterparts_preview,
            "stores_preview": stores_preview,
            "needs_decision_count": needs_decision_count,
            "needs_decision_summary": needs_decision_summary,
            "waiting_price_count": waiting_price_count,
            "has_network_counterparts": has_network,
            "has_linked_stores": has_linked,
            "last_activity_at": last_act,
            "wider_days_available": wider_days,
            "last_projected_at": _iso_z(last_projected_at),
        }

    @staticmethod
    def get_historial(
        scope: ActivityScope,
        vista: str,
        *,
        outcome: Optional[str] = None,
        days: Optional[int] = None,
        q: Optional[str] = None,
        counterpart: Optional[str] = None,
        store: Optional[str] = None,
        supplier: Optional[str] = None,
        week: Optional[str] = None,
        categoria: Optional[int] = None,
        cursor: Optional[str] = None,
        limit: int = 20,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if days is not None and days not in (7, 30, 90):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="days debe ser 7, 30 o 90.")

        now_dt = _utc(now)
        side = VIEW_TO_SIDE[vista]
        settings = scope.effective_settings

        base_flt = _base_scope_filter(scope, side)
        clauses: List[Dict[str, Any]] = [base_flt]

        if days is not None:
            _, start_utc, end_utc, _, _, _, _ = _mx_day_bounds(days, now_dt)
            clauses.append({"created_at": {"$gte": start_utc, "$lt": end_utc}})

        if week:
            try:
                w_date = date.fromisoformat(week.strip())
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="week inválido.") from exc
            w_start = datetime(w_date.year, w_date.month, w_date.day, 0, 0, 0, tzinfo=MEXICO_TZ).astimezone(timezone.utc)
            w_end = w_start + timedelta(days=7)
            clauses.append({"created_at": {"$gte": w_start, "$lt": w_end}})

        # Callcenter records have no buyer identity; ignore/never match counterpart filter
        if counterpart and vista != "callcenter":
            clauses.append({"counterpart_group_id": str(counterpart).strip()})
        if store:
            clauses.append({"store_group_id": str(store).strip()})
        if supplier and vista != "callcenter":
            clauses.append({"supplier_group_id": str(supplier).strip()})
        if categoria is not None and categoria > 0:
            clauses.append({"part.categoria_id": int(categoria)})

        if q and q.strip():
            q_words = search_terms.words(q)
            if q_words:
                for w in q_words:
                    clauses.append({"search_text": {"$regex": re.escape(w), "$options": "i"}})

        base_query: Dict[str, Any] = clauses[0] if len(clauses) == 1 else {"$and": clauses}

        # Compute outcome_counts across the non-outcome-filtered slice
        slice_docs = repo.find_records(
            base_query,
            projection={"_id": 1, "outcome": 1, "source": 1, "removed": 1},
        )
        outcome_counts: Dict[str, int] = defaultdict(int)
        all_count = 0
        for d in slice_docs:
            out_val = str(d.get("outcome") or "open")
            outcome_counts[out_val] += 1
            if not d.get("removed"):
                all_count += 1
            if d.get("source") == "mostrador":
                outcome_counts["mostrador"] += 1
            if out_val in _LOST_SELL_OUTCOMES:
                outcome_counts["lost"] += 1
            if out_val in _CANCELED_OUTCOMES:
                outcome_counts["canceled"] += 1
        outcome_counts["all"] = all_count

        # Apply outcome filter
        full_clauses = list(clauses)
        if outcome and outcome != "all":
            if outcome == "lost":
                full_clauses.append({"outcome": {"$in": list(_LOST_SELL_OUTCOMES)}})
            elif outcome == "canceled":
                full_clauses.append({"outcome": {"$in": list(_CANCELED_OUTCOMES)}})
            elif outcome == "mostrador":
                full_clauses.append({"source": "mostrador"})
            else:
                full_clauses.append({"outcome": outcome})

        # Apply cursor pagination
        page_clauses = list(full_clauses)
        if cursor:
            try:
                raw_json = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
                payload = json.loads(raw_json)
                c_dt = _parse_dt(payload["c"])
                c_id = str(payload["i"])
                if c_dt is None or not c_id:
                    raise ValueError("missing cursor fields")
            except Exception as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cursor inválido.") from exc
            page_clauses.append(
                {
                    "$or": [
                        {"created_at": {"$lt": c_dt}},
                        {"created_at": c_dt, "_id": {"$lt": c_id}},
                    ]
                }
            )

        match_query: Dict[str, Any] = full_clauses[0] if len(full_clauses) == 1 else {"$and": full_clauses}
        page_query: Dict[str, Any] = page_clauses[0] if len(page_clauses) == 1 else {"$and": page_clauses}

        total_matching = repo.count_records(match_query)
        safe_limit = max(1, min(int(limit), 100))
        fetched = repo.find_records(
            page_query,
            sort=[("created_at", -1), ("_id", -1)],
            limit=safe_limit + 1,
        )

        has_more = len(fetched) > safe_limit
        page_docs = fetched[:safe_limit]
        items = [_serialize_record_summary(doc, scope, settings) for doc in page_docs]

        next_cursor: Optional[str] = None
        if has_more and page_docs:
            last_doc = page_docs[-1]
            token = json.dumps({"c": _iso_z(last_doc.get("created_at")), "i": str(last_doc.get("_id"))})
            next_cursor = base64.urlsafe_b64encode(token.encode("utf-8")).decode("ascii")

        focus_insight: Optional[Dict[str, Any]] = None
        if not cursor and total_matching > 0 and outcome in {
            "lost_price",
            "no_offers",
            "lost_waiting_price",
            "expired_waiting_approval",
        }:
            unfiltered_recs = repo.find_records(base_query, sort=[("created_at", -1)])
            market_doc = (
                repo.get_market_doc(scope.group_id, side, days or 30)
                if (vista in ("compra", "venta") and scope.market and settings.market_enabled)
                else None
            )
            agg = _count_window_from_records(
                unfiltered_recs,
                side,
                min_quotes_for_winning_price=int(settings.min_quotes_for_winning_price),
            )
            ranked = _rank_insights(
                vista=vista,
                cur_recs=unfiltered_recs,
                prev_recs=[],
                cur_agg=agg,
                scope=scope,
                settings=settings,
                market_doc=market_doc,
                now_dt=now_dt,
            )
            focus_insight = next((ins for ins in ranked if ins["type"] == outcome), None)

        return {
            "items": items,
            "next_cursor": next_cursor,
            "total_matching": total_matching,
            "outcome_counts": dict(outcome_counts),
            "focus_insight": focus_insight,
        }

    @staticmethod
    def get_record_detail(
        scope: ActivityScope,
        vista: str,
        record_id: str,
    ) -> Dict[str, Any]:
        rid = str(record_id or "").strip()
        if not _RECORD_ID_RE.match(rid):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="record_id inválido.")

        rec = repo.find_record_by_id(rid)
        expected_side = VIEW_TO_SIDE[vista]
        if not rec or rec.get("group_id") != scope.group_id or rec.get("side") != expected_side:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Registro no encontrado.")
        if not scope.all_records and rec.get("actor_uid") != scope.caller_uid:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Registro no encontrado.")

        settings = scope.effective_settings
        summary = _serialize_record_summary(rec, scope, settings)

        comparison: Optional[Dict[str, Any]] = None
        if vista != "callcenter" and scope.prices:
            quotes_count = int(rec.get("quotes_count") or 0)
            min_quotes = int(settings.min_quotes_for_winning_price)
            other_prices = list(rec.get("other_prices") or [])
            your_price = rec.get("your_unit_price")
            hide_sell_competitors = vista == "venta" and quotes_count < min_quotes

            comparison = {
                "quotes_count": quotes_count,
                "other_offers_count": int(rec.get("other_offers_count") or len(other_prices)),
                "your_rank": rec.get("your_rank"),
                "your_unit_price": your_price,
            }
            if not hide_sell_competitors:
                all_prices = [float(p) for p in other_prices if isinstance(p, (int, float))]
                if isinstance(your_price, (int, float)):
                    all_prices.append(float(your_price))
                comparison["min_price"] = min(all_prices) if all_prices else None
                comparison["max_price"] = max(all_prices) if all_prices else None
                comparison["other_prices"] = other_prices

            if vista == "venta":
                if quotes_count >= min_quotes and rec.get("winning_unit_price") is not None:
                    comparison["winning_unit_price"] = rec.get("winning_unit_price")
                    comparison["winning_brand"] = rec.get("winning_brand")
                    comparison["winning_delivery"] = rec.get("winning_delivery")
                elif rec.get("outcome") == "lost_price":
                    comparison["winning_price_hidden"] = True
            elif vista == "compra" and other_prices:
                comparison["cheapest_unit_price"] = min(other_prices)
                comparison["cheapest_delivery"] = None

        commission_breakdown: Optional[Dict[str, Any]] = None
        if vista == "comision" and scope.amounts and rec.get("taller_paid") is not None:
            commission_breakdown = {
                "taller_paid": rec.get("taller_paid"),
                "supplier_cost": rec.get("supplier_cost"),
                "supplier_name": rec.get("supplier_name"),
                "commission_amount": rec.get("commission_amount"),
                "commission_pct": rec.get("commission_pct"),
                "your_rank": rec.get("your_rank"),
                "quotes_count": rec.get("quotes_count"),
            }

        timeline = ActivityReadService._build_live_timeline(rec, scope)
        primary_action = ActivityReadService._build_primary_action(rec, vista)

        return {
            "record": summary,
            "comparison": comparison,
            "commission_breakdown": commission_breakdown,
            "timeline": timeline,
            "primary_action": primary_action,
        }

    @staticmethod
    def _build_primary_action(rec: Dict[str, Any], vista: str) -> Optional[Dict[str, Any]]:
        if vista == "callcenter":
            return None
        if vista == "comision":
            if rec.get("order_id"):
                return {
                    "kind": "view_order",
                    "label": "Ver orden",
                    "href": f"/commissioner/orders?orderId={rec['order_id']}",
                }
            return None
        if vista == "compra":
            if rec.get("outcome") == "bought":
                part = rec.get("part") or {}
                params = [
                    "new=1",
                    "tabId=1",
                ]
                if rec.get("vehicle_id"):
                    params.append(f"vehicleId={rec['vehicle_id']}")
                else:
                    params = ["new=1"]
                if part.get("tipo_parte_id"):
                    params.append(f"parte={part['tipo_parte_id']}")
                if part.get("name"):
                    from urllib.parse import quote

                    params.append(f"parteNombre={quote(str(part['name']))}")
                if part.get("categoria_id"):
                    params.append(f"categoriaId={int(part['categoria_id'])}")
                return {
                    "kind": "repeat_part",
                    "label": "Pedir otra vez",
                    "href": "/configure-request-v2?" + "&".join(params),
                }
            if rec.get("outcome") in {"no_offers", "removed"} and rec.get("vehicle_id"):
                return {
                    "kind": "view_monitor",
                    "label": "Ver solicitud",
                    "href": f"/request-monitor/{rec['vehicle_id']}",
                }
            if rec.get("request_id"):
                return {
                    "kind": "view_offers",
                    "label": "Ver solicitud",
                    "href": f"/multiple-offer-viewer/{rec['request_id']}",
                }
            return None

        # venta
        if rec.get("source") == "mostrador":
            if rec.get("order_id"):
                return {
                    "kind": "view_order",
                    "label": "Ver orden",
                    "href": f"/order-management-v3/{rec['order_id']}?role=sell&open=1",
                }
            if rec.get("folio_id"):
                return {
                    "kind": "view_folio",
                    "label": "Ver solicitud",
                    "href": f"/pos-v2?folioId={rec['folio_id']}",
                }
            return None
        if rec.get("request_id"):
            return {
                "kind": "view_request",
                "label": "Ver solicitud",
                "href": f"/offer-creator-v4/{rec['request_id']}",
            }
        return None

    @staticmethod
    def _build_live_timeline(rec: Dict[str, Any], scope: ActivityScope) -> List[Dict[str, Any]]:
        read_db = repo.get_read_db()
        side = str(rec.get("side") or "sell")
        source = str(rec.get("source") or "marketplace")
        outcome = str(rec.get("outcome") or "open")
        actor_name = str(rec.get("actor_name") or "") if (scope.all_records or rec.get("actor_uid") == scope.caller_uid) else ""

        request_doc: Optional[Dict[str, Any]] = None
        offer_doc: Optional[Dict[str, Any]] = None
        order_doc: Optional[Dict[str, Any]] = None
        folio_doc: Optional[Dict[str, Any]] = None

        if read_db is not None:
            rid = _str_id(rec.get("request_id"))
            oid = _str_id(rec.get("offer_id"))
            ord_id = _str_id(rec.get("order_id"))
            fid = _str_id(rec.get("folio_id"))
            try:
                if rid:
                    request_doc = read_db["PartRequests"].find_one({"_id": {"$in": _id_query_variants(rid)}})
                if oid:
                    offer_doc = read_db["Offers"].find_one({"_id": {"$in": _id_query_variants(oid)}}) or read_db[
                        "OffersArchive"
                    ].find_one({"_id": {"$in": _id_query_variants(oid)}})
                if ord_id:
                    order_doc = read_db["Orders"].find_one({"_id": {"$in": _id_query_variants(ord_id)}})
                if fid:
                    folio_doc = read_db["MostradorFolios"].find_one({"_id": {"$in": _id_query_variants(fid)}})
            except Exception:
                pass

        events: List[Dict[str, Any]] = []
        created_at_iso = _iso_z((request_doc or {}).get("createdAt") or (folio_doc or {}).get("created_at") or rec.get("created_at"))
        outcome_at_iso = _iso_z(rec.get("outcome_at"))

        if side == "sell" and source == "mostrador":
            events.append(
                {
                    "kind": "folio_created",
                    "title": "Folio de mostrador creado",
                    "subtitle": f"Folio {rec['folio_code']}" if rec.get("folio_code") else "",
                    "at": created_at_iso,
                    "tone": "neutral",
                }
            )
            if folio_doc:
                rec_piece_id = _str_id(rec.get("piece_id"))
                for entry in folio_doc.get("activity_log") or []:
                    if not isinstance(entry, dict):
                        continue
                    entry_piece_id = _str_id(entry.get("piece_id"))
                    if entry_piece_id and rec_piece_id and entry_piece_id != rec_piece_id:
                        continue
                    title = str(
                        entry.get("message")
                        or entry.get("label")
                        or entry.get("action")
                        or entry.get("type")
                        or ""
                    ).strip()
                    if not title:
                        continue
                    subtitle = str(entry.get("shop_name") or entry.get("actor_name") or "").strip()
                    events.append(
                        {
                            "kind": "folio_log",
                            "title": title,
                            "subtitle": subtitle,
                            "at": _iso_z(entry.get("created_at") or entry.get("at")),
                            "tone": "neutral",
                        }
                    )
            if rec.get("has_price") and scope.prices and rec.get("your_unit_price") is not None:
                events.append(
                    {
                        "kind": "quoted",
                        "title": f"Cotizaste ${round(float(rec['your_unit_price'])):,}",
                        "subtitle": actor_name,
                        "at": _iso_z(rec.get("sent_at") or rec.get("created_at")),
                        "tone": "brand",
                    }
                )
            if order_doc:
                events.append(
                    {
                        "kind": "ordered",
                        "title": "Orden confirmada en mostrador",
                        "subtitle": "",
                        "at": _iso_z(order_doc.get("created_at")),
                        "tone": "positive" if outcome == "won" else "neutral",
                    }
                )
                ActivityReadService._append_order_delivery_events(events, order_doc)
            elif outcome == "fulfilled_by_other":
                events.append(
                    {
                        "kind": "fulfilled_by_other",
                        "title": "Surtida por otra tienda participante",
                        "subtitle": "",
                        "at": outcome_at_iso,
                        "tone": "neutral",
                    }
                )
            elif outcome == "cannot_supply":
                events.append(
                    {
                        "kind": "cannot_supply",
                        "title": "Marcada sin existencias",
                        "subtitle": "",
                        "at": outcome_at_iso,
                        "tone": "neutral",
                    }
                )
            elif outcome == "buyer_no_order":
                events.append(
                    {
                        "kind": "buyer_no_order",
                        "title": "El cliente no confirmó orden",
                        "subtitle": "",
                        "at": outcome_at_iso,
                        "tone": "neutral",
                    }
                )
            return events

        if side == "sell":
            reach = int(rec.get("reach_count") or 0)
            events.append(
                {
                    "kind": "request_arrived",
                    "title": "Llegó la solicitud",
                    "subtitle": f"a {reach} tiendas" if reach > 0 else "",
                    "at": created_at_iso,
                    "tone": "neutral",
                }
            )
            if rec.get("sent_at") is not None:
                brand = str((offer_doc or {}).get("brand") or "").strip()
                price_txt = (
                    f"${round(float(rec['your_unit_price'])):,}"
                    if (scope.prices and rec.get("your_unit_price") is not None)
                    else "cotización"
                )
                title = f"Cotizaste {price_txt}{f' · {brand}' if brand else ''}"
                sub_parts: List[str] = []
                if rec.get("response_minutes") is not None:
                    sub_parts.append(f"{round(float(rec['response_minutes']))} min después")
                if rec.get("sent_at_estimated"):
                    sub_parts.append("hora estimada")
                if actor_name:
                    sub_parts.append(actor_name)
                events.append(
                    {
                        "kind": "quoted",
                        "title": title,
                        "subtitle": " · ".join(sub_parts),
                        "at": _iso_z(rec.get("sent_at")),
                        "tone": "brand",
                    }
                )

            if outcome == "won":
                events.append(
                    {
                        "kind": "won",
                        "title": "El taller eligió tu oferta"
                        if rec.get("decided_by") != "commissioner"
                        else "El comisionista eligió tu oferta",
                        "subtitle": "",
                        "at": _iso_z((order_doc or {}).get("created_at") or outcome_at_iso),
                        "tone": "positive",
                    }
                )
                if order_doc:
                    ActivityReadService._append_order_delivery_events(events, order_doc)
            elif outcome in {"lost_price", "lost_other", "lost_late"}:
                # Never expose winning store identity on selling lost records
                events.append(
                    {
                        "kind": "lost",
                        "title": (
                            "El comisionista eligió otra oferta"
                            if rec.get("decided_by") == "commissioner"
                            else "El taller pidió a otra tienda"
                        ),
                        "subtitle": "",
                        "at": outcome_at_iso,
                        "tone": "neutral",
                    }
                )
            elif outcome in {"canceled_by_you", "canceled_by_buyer"}:
                events.append(
                    {
                        "kind": "canceled",
                        "title": outcome_label(side, outcome),
                        "subtitle": "",
                        "at": outcome_at_iso,
                        "tone": "negative",
                    }
                )
            elif outcome != "open":
                events.append(
                    {
                        "kind": outcome,
                        "title": outcome_label(side, outcome),
                        "subtitle": "",
                        "at": outcome_at_iso,
                        "tone": "neutral",
                    }
                )
            return events

        if side == "buy":
            reach = int(rec.get("reach_count") or 0)
            events.append(
                {
                    "kind": "requested",
                    "title": f"Pediste cotización a {reach} tiendas" if reach > 0 else "Creaste la solicitud",
                    "subtitle": actor_name,
                    "at": created_at_iso,
                    "tone": "neutral",
                }
            )
            if rec.get("first_offer_minutes") is not None:
                fom_dt = None
                base_dt = _parse_dt(created_at_iso)
                if base_dt is not None:
                    fom_dt = _iso_z(base_dt + timedelta(minutes=float(rec["first_offer_minutes"])))
                events.append(
                    {
                        "kind": "first_offer",
                        "title": "Llegó la primera oferta",
                        "subtitle": f"{round(float(rec['first_offer_minutes']))} min después",
                        "at": fom_dt,
                        "tone": "brand",
                    }
                )
            if outcome == "bought":
                cp_name = str(rec.get("counterpart_name") or "la tienda")
                events.append(
                    {
                        "kind": "ordered",
                        "title": f"Pediste a {cp_name}",
                        "subtitle": actor_name,
                        "at": _iso_z((order_doc or {}).get("created_at") or outcome_at_iso),
                        "tone": "positive",
                    }
                )
                if order_doc:
                    ActivityReadService._append_order_delivery_events(events, order_doc)
                else:
                    deliv = rec.get("delivery") or {}
                    if deliv.get("received_at"):
                        late_m = float(deliv.get("late_minutes") or 0.0)
                        events.append(
                            {
                                "kind": "received",
                                "title": "Recibida tarde" if late_m > 0 else "Recibida a tiempo",
                                "subtitle": "",
                                "at": _iso_z(deliv.get("received_at")),
                                "tone": "warning" if late_m > 0 else "positive",
                            }
                        )
            elif outcome in {"canceled_by_you", "canceled_by_store"}:
                events.append(
                    {
                        "kind": outcome,
                        "title": outcome_label(side, outcome),
                        "subtitle": str(rec.get("counterpart_name") or ""),
                        "at": outcome_at_iso,
                        "tone": "negative",
                    }
                )
            elif outcome != "open":
                events.append(
                    {
                        "kind": outcome,
                        "title": outcome_label(side, outcome),
                        "subtitle": "",
                        "at": outcome_at_iso,
                        "tone": "warning" if outcome == "no_offers" else "neutral",
                    }
                )
            return events

        if side == "commission":
            events.append(
                {
                    "kind": "taller_requested",
                    "title": f"{rec.get('counterpart_name') or 'El taller'} solicitó cotizaciones",
                    "subtitle": "",
                    "at": created_at_iso,
                    "tone": "neutral",
                }
            )
            if rec.get("wait_minutes") is not None or outcome in {"closed", "canceled", "lost_waiting_price", "discarded"}:
                events.append(
                    {
                        "kind": "taller_validated",
                        "title": "El taller validó opciones",
                        "subtitle": "",
                        "at": None,
                        "tone": "brand",
                    }
                )
            if outcome == "closed":
                events.append(
                    {
                        "kind": "closed",
                        "title": "Fijaste precio y cerraste la orden",
                        "subtitle": (
                            f"+{round(float(rec['commission_pct']))}% · {actor_name}".strip(" ·")
                            if rec.get("commission_pct") is not None
                            else actor_name
                        ),
                        "at": outcome_at_iso,
                        "tone": "positive",
                    }
                )
                if order_doc:
                    ActivityReadService._append_order_delivery_events(events, order_doc)
            elif outcome == "lost_waiting_price":
                events.append(
                    {
                        "kind": "lost_waiting_price",
                        "title": "Se perdió esperando tu precio",
                        "subtitle": f"Esperó {round(float(rec['wait_minutes']))} min" if rec.get("wait_minutes") is not None else "",
                        "at": outcome_at_iso,
                        "tone": "warning",
                    }
                )
            elif outcome != "open":
                events.append(
                    {
                        "kind": outcome,
                        "title": outcome_label(side, outcome),
                        "subtitle": "",
                        "at": outcome_at_iso,
                        "tone": "negative" if outcome == "canceled" else "neutral",
                    }
                )
            return events

        # callcenter (STRICT: zero buyer identity!)
        events.append(
            {
                "kind": "request_arrived",
                "title": "Llegó la solicitud a la tienda",
                "subtitle": str(rec.get("store_name") or ""),
                "at": created_at_iso,
                "tone": "neutral",
            }
        )
        if rec.get("sent_at") is not None:
            sub = " · ".join(
                p
                for p in (
                    actor_name,
                    f"{round(float(rec['response_minutes']))} min después"
                    if rec.get("response_minutes") is not None
                    else "",
                )
                if p
            )
            events.append(
                {
                    "kind": "agent_quoted",
                    "title": "Cotización enviada por call center",
                    "subtitle": sub,
                    "at": _iso_z(rec.get("sent_at")),
                    "tone": "brand",
                }
            )
        if outcome in {"pending_approval", "expired_waiting_approval"}:
            events.append(
                {
                    "kind": "approval_wait",
                    "title": "Esperando aprobación de la tienda",
                    "subtitle": (
                        f"{round(float(rec['approval_wait_minutes']))} min"
                        if rec.get("approval_wait_minutes") is not None
                        else ""
                    ),
                    "at": outcome_at_iso,
                    "tone": "warning",
                }
            )
        elif outcome in {"sold", "approved_not_sold", "open"}:
            events.append(
                {
                    "kind": "store_approved",
                    "title": "La tienda aprobó la cotización",
                    "subtitle": (
                        f"en {round(float(rec['approval_wait_minutes']))} min"
                        if rec.get("approval_wait_minutes") is not None
                        else ""
                    ),
                    "at": None,
                    "tone": "brand",
                }
            )
        if outcome == "sold":
            events.append(
                {
                    "kind": "sold",
                    "title": "Orden vendida",
                    "subtitle": "",
                    "at": outcome_at_iso,
                    "tone": "positive",
                }
            )
        elif outcome == "discarded_by_store":
            events.append(
                {
                    "kind": "discarded_by_store",
                    "title": "Descartada por la tienda",
                    "subtitle": "",
                    "at": outcome_at_iso,
                    "tone": "negative",
                }
            )
        elif outcome == "canceled":
            events.append(
                {
                    "kind": "canceled",
                    "title": "Orden cancelada",
                    "subtitle": "",
                    "at": outcome_at_iso,
                    "tone": "negative",
                }
            )
        return events

    @staticmethod
    def _append_order_delivery_events(events: List[Dict[str, Any]], order_doc: Dict[str, Any]) -> None:
        for failure in order_doc.get("delivery_failures") or []:
            if not isinstance(failure, dict):
                continue
            reason_raw = str(failure.get("reason") or "other")
            reason_label = _FAILURE_REASON_LABELS.get(reason_raw, reason_raw)
            events.append(
                {
                    "kind": "delivery_failure",
                    "title": "Intento de entrega fallido",
                    "subtitle": reason_label,
                    "at": _iso_z(failure.get("at")),
                    "tone": "warning",
                }
            )

        ready_at = order_doc.get("ready_at")
        if ready_at:
            events.append(
                {
                    "kind": "ready_for_pickup",
                    "title": "Lista para recoger",
                    "subtitle": "",
                    "at": _iso_z(ready_at),
                    "tone": "brand",
                }
            )

        picked_up_at = order_doc.get("picked_up_at")
        if picked_up_at:
            events.append(
                {
                    "kind": "picked_up",
                    "title": "Recogida en tienda",
                    "subtitle": "",
                    "at": _iso_z(picked_up_at),
                    "tone": "positive",
                }
            )

        for entry in order_doc.get("status_history") or []:
            if not isinstance(entry, dict):
                continue
            st = str(entry.get("status") or "")
            if st in {"RECIEVED", "IN_PERSON_COMPLETED", "CANCELED", "IN_PERSON_CANCELED"}:
                events.append(
                    {
                        "kind": f"order_{st.lower()}",
                        "title": _ORDER_STATUS_LABELS.get(st, st),
                        "subtitle": "",
                        "at": _iso_z(entry.get("timestamp")),
                        "tone": "negative" if "CANCELED" in st else "positive",
                    }
                )

    @staticmethod
    def get_mercado(scope: ActivityScope, vista: str, days: int) -> Dict[str, Any]:
        if not scope.market:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes permiso para ver la comparación con el mercado.",
            )
        if vista not in ("compra", "venta"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Mercado solo está disponible para Comprando y Vendiendo.",
            )
        if days not in (7, 30, 90):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="days debe ser 7, 30 o 90.")

        side = VIEW_TO_SIDE[vista]
        settings = scope.effective_settings
        doc = repo.get_market_doc(scope.group_id, side, days)
        if doc is None or not settings.market_enabled:
            read_db = repo.get_read_db()
            has_loc = False
            if read_db is not None:
                try:
                    gdoc = read_db["groups"].find_one(
                        {"_id": {"$in": _id_query_variants(scope.group_id)}}, {"location": 1}
                    )
                    loc = (gdoc or {}).get("location")
                    has_loc = isinstance(loc, dict) and loc.get("type") == "Point" and bool(loc.get("coordinates"))
                except Exception:
                    has_loc = False
            return {
                "group_id": scope.group_id,
                "side": side,
                "days": days,
                "status": "insufficient" if has_loc else "no_location",
                "zone_stores_count": 0,
                "min_stores": int(settings.min_stores),
                "radius_km": int(settings.radius_km),
                "by_categoria": [],
                "speed": None,
                "win_rate": None,
                "offers_per_part": None,
                "first_offer_min": None,
                "computed_at": None,
            }

        # Defense-in-depth: strip any competitor-identifying fields if ever present
        out = {
            "group_id": scope.group_id,
            "side": str(doc.get("side") or side),
            "days": int(doc.get("days") or days),
            "status": str(doc.get("status") or "insufficient"),
            "zone_stores_count": int(doc.get("zone_stores_count") or 0),
            "min_stores": int(settings.min_stores),
            "radius_km": int(doc.get("radius_km") or settings.radius_km),
            "by_categoria": [],
            "speed": doc.get("speed"),
            "win_rate": doc.get("win_rate"),
            "offers_per_part": doc.get("offers_per_part"),
            "first_offer_min": doc.get("first_offer_min"),
            "computed_at": _iso_z(doc.get("computed_at")),
        }
        for row in doc.get("by_categoria") or []:
            if not isinstance(row, dict):
                continue
            is_ok = row.get("status") == "ok" and int(row.get("peer_stores_count") or 0) >= int(settings.min_stores)
            out["by_categoria"].append(
                {
                    "categoria_id": int(row.get("categoria_id") or 0),
                    "categoria_name": str(row.get("categoria_name") or ""),
                    "sample_count": int(row.get("sample_count") or 0),
                    "status": "ok" if is_ok else "insufficient",
                    "peer_stores_count": int(row.get("peer_stores_count") or 0),
                    "your_median_index": row.get("your_median_index"),
                    "zone_p25": row.get("zone_p25") if is_ok else None,
                    "zone_median": row.get("zone_median") if is_ok else None,
                    "zone_p75": row.get("zone_p75") if is_ok else None,
                    "delta_pct": row.get("delta_pct") if is_ok else None,
                }
            )
        return out

    @staticmethod
    def get_red(
        scope: ActivityScope,
        kind: str,
        days: int,
        *,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if kind not in ("talleres", "proveedores"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="kind debe ser talleres o proveedores.",
            )
        if days not in (7, 30, 90):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="days debe ser 7, 30 o 90.")

        now_dt = _utc(now)
        prev_start_utc, start_utc, end_utc, _, _, _, _ = _mx_day_bounds(days, now_dt)

        all_recs = repo.find_records(_base_scope_filter(scope, "commission"), sort=[("created_at", -1)])
        cur_recs = [
            r
            for r in all_recs
            if not r.get("removed")
            and _parse_dt(r.get("created_at")) is not None
            and start_utc <= _parse_dt(r.get("created_at")) < end_utc
        ]
        prev_recs = [
            r
            for r in all_recs
            if not r.get("removed")
            and _parse_dt(r.get("created_at")) is not None
            and prev_start_utc <= _parse_dt(r.get("created_at")) < start_utc
        ]

        items: List[Dict[str, Any]] = []
        if kind == "talleres":
            all_talleres: Dict[str, Dict[str, Any]] = {}
            for r in all_recs:
                gid = _str_id(r.get("counterpart_group_id"))
                if not gid:
                    continue
                entry = all_talleres.setdefault(
                    gid,
                    {
                        "group_id": gid,
                        "name": str(r.get("counterpart_name") or ""),
                        "last_order_at": None,
                        "orders_count": 0,
                        "total_count": 0,
                        "prev_orders": 0,
                        "_comm": 0.0,
                        "_taller_paid": 0.0,
                        "_cost": 0.0,
                    },
                )
                if not entry["name"] and r.get("counterpart_name"):
                    entry["name"] = str(r["counterpart_name"])
                if r.get("outcome") == "closed":
                    dt = _parse_dt(r.get("outcome_at") or r.get("created_at"))
                    if dt and (entry["last_order_at"] is None or dt > entry["last_order_at"]):
                        entry["last_order_at"] = dt

            for r in cur_recs:
                gid = _str_id(r.get("counterpart_group_id"))
                if gid not in all_talleres:
                    continue
                entry = all_talleres[gid]
                entry["total_count"] += 1
                if r.get("outcome") == "closed":
                    entry["orders_count"] += 1
                    if isinstance(r.get("commission_amount"), (int, float)):
                        entry["_comm"] += float(r["commission_amount"])
                    if isinstance(r.get("taller_paid"), (int, float)):
                        entry["_taller_paid"] += float(r["taller_paid"])
                    if isinstance(r.get("supplier_cost"), (int, float)):
                        entry["_cost"] += float(r["supplier_cost"])

            for r in prev_recs:
                gid = _str_id(r.get("counterpart_group_id"))
                if gid in all_talleres and r.get("outcome") == "closed":
                    all_talleres[gid]["prev_orders"] += 1

            for entry in all_talleres.values():
                if entry["total_count"] == 0 and entry["last_order_at"] is None:
                    continue
                close_rate = (
                    round((entry["orders_count"] / entry["total_count"]) * 100.0, 1)
                    if entry["total_count"] > 0
                    else None
                )
                change_pct = None
                if entry["prev_orders"] > 0:
                    change_pct = round(((entry["orders_count"] - entry["prev_orders"]) / entry["prev_orders"]) * 100.0, 1)
                row: Dict[str, Any] = {
                    "group_id": entry["group_id"],
                    "name": entry["name"],
                    "orders_count": entry["orders_count"],
                    "total_count": entry["total_count"],
                    "close_rate_pct": close_rate,
                    "change_pct": change_pct,
                    "last_order_at": _iso_z(entry["last_order_at"]),
                }
                if scope.amounts:
                    row["commission_amount"] = round(entry["_comm"], 2)
                    row["taller_paid"] = round(entry["_taller_paid"], 2)
                    row["supplier_cost"] = round(entry["_cost"], 2)
                items.append(row)

            items.sort(
                key=lambda r: (
                    -(r.get("commission_amount") or 0.0),
                    -r["orders_count"],
                    -r["total_count"],
                    r["name"],
                )
            )
        else:  # proveedores
            by_sup: Dict[str, Dict[str, Any]] = {}
            for r in cur_recs:
                gid = _str_id(r.get("supplier_group_id"))
                if not gid:
                    continue
                entry = by_sup.setdefault(
                    gid,
                    {
                        "group_id": gid,
                        "name": str(r.get("supplier_name") or ""),
                        "orders_count": 0,
                        "total_count": 0,
                        "on_time": 0,
                        "deliv_total": 0,
                        "price_indices": [],
                        "last_order_at": None,
                        "_cost": 0.0,
                        "_comm": 0.0,
                        "_taller_paid": 0.0,
                    },
                )
                entry["total_count"] += 1
                if r.get("outcome") == "closed":
                    entry["orders_count"] += 1
                    dt = _parse_dt(r.get("outcome_at") or r.get("created_at"))
                    if dt and (entry["last_order_at"] is None or dt > entry["last_order_at"]):
                        entry["last_order_at"] = dt
                    deliv = r.get("delivery") or {}
                    if deliv.get("received_at") is not None:
                        entry["deliv_total"] += 1
                        if float(deliv.get("late_minutes") or 0.0) <= 0.0:
                            entry["on_time"] += 1
                    if isinstance(r.get("price_index"), (int, float)):
                        entry["price_indices"].append(float(r["price_index"]))
                    if isinstance(r.get("supplier_cost"), (int, float)):
                        entry["_cost"] += float(r["supplier_cost"])
                    if isinstance(r.get("commission_amount"), (int, float)):
                        entry["_comm"] += float(r["commission_amount"])
                    if isinstance(r.get("taller_paid"), (int, float)):
                        entry["_taller_paid"] += float(r["taller_paid"])

            for entry in by_sup.values():
                on_time_pct = (
                    round((entry["on_time"] / entry["deliv_total"]) * 100.0, 1)
                    if entry["deliv_total"] > 0
                    else None
                )
                price_vs = None
                if scope.prices and entry["price_indices"]:
                    med_idx = float(statistics.median(entry["price_indices"]))
                    price_vs = round((med_idx - 1.0) * 100.0, 1)
                row = {
                    "group_id": entry["group_id"],
                    "name": entry["name"],
                    "orders_count": entry["orders_count"],
                    "total_count": entry["total_count"],
                    "close_rate_pct": None,
                    "on_time_pct": on_time_pct,
                    "price_vs_quotes_pct": price_vs,
                    "last_order_at": _iso_z(entry["last_order_at"]),
                }
                if scope.amounts:
                    row["commission_amount"] = round(entry["_comm"], 2)
                    row["supplier_cost"] = round(entry["_cost"], 2)
                    row["taller_paid"] = round(entry["_taller_paid"], 2)
                items.append(row)

            items.sort(key=lambda r: (-r["orders_count"], -(r.get("supplier_cost") or 0.0), r["name"]))

        return {"kind": kind, "days": days, "items": items}

    @staticmethod
    def _aggregate_callcenter_stores(
        recs: Sequence[Dict[str, Any]],
        scope: ActivityScope,
    ) -> List[Dict[str, Any]]:
        by_store: Dict[str, Dict[str, Any]] = {}
        all_approval_mins: List[float] = []

        for r in recs:
            if r.get("removed"):
                continue
            sg = _str_id(r.get("store_group_id"))
            if not sg:
                continue
            entry = by_store.setdefault(
                sg,
                {
                    "group_id": sg,
                    "name": str(r.get("store_name") or ""),
                    "quotes_count": 0,
                    "sold_count": 0,
                    "expired_count": 0,
                    "discarded_count": 0,
                    "approved_count": 0,
                    "approval_mins": [],
                    "expired_waits": [],
                    "outcomes": defaultdict(int),
                    "agents": {},
                    "_sales": 0.0,
                },
            )
            entry["quotes_count"] += 1
            out = str(r.get("outcome") or "open")
            entry["outcomes"][out] += 1
            if out == "sold":
                entry["sold_count"] += 1
                if isinstance(r.get("amount"), (int, float)):
                    entry["_sales"] += float(r["amount"])
            elif out == "expired_waiting_approval":
                entry["expired_count"] += 1
                if isinstance(r.get("approval_wait_minutes"), (int, float)):
                    entry["expired_waits"].append(float(r["approval_wait_minutes"]))
            elif out == "discarded_by_store":
                entry["discarded_count"] += 1

            if out in {"sold", "approved_not_sold", "open"}:
                entry["approved_count"] += 1
                if isinstance(r.get("approval_wait_minutes"), (int, float)):
                    val = float(r["approval_wait_minutes"])
                    entry["approval_mins"].append(val)
                    all_approval_mins.append(val)

            auid = _str_id(r.get("actor_uid"))
            if scope.all_records and auid:
                ag = entry["agents"].setdefault(
                    auid,
                    {
                        "actor_uid": auid,
                        "actor_name": str(r.get("actor_name") or auid),
                        "quotes_count": 0,
                        "sold_count": 0,
                    },
                )
                ag["quotes_count"] += 1
                if out == "sold":
                    ag["sold_count"] += 1

        items: List[Dict[str, Any]] = []
        for entry in by_store.values():
            other_mins = [
                m
                for sg, e2 in by_store.items()
                if sg != entry["group_id"]
                for m in e2["approval_mins"]
            ]
            row: Dict[str, Any] = {
                "group_id": entry["group_id"],
                "name": entry["name"],
                "quotes_count": entry["quotes_count"],
                "median_approval_minutes": _median_or_none(entry["approval_mins"], 1),
                "approved_share_pct": (
                    round((entry["approved_count"] / entry["quotes_count"]) * 100.0, 1)
                    if entry["quotes_count"] > 0
                    else 0.0
                ),
                "sold_count": entry["sold_count"],
                "expired_count": entry["expired_count"],
                "discarded_count": entry["discarded_count"],
                "other_stores_median_approval_minutes": _median_or_none(other_mins, 1),
                "buyer_ordered_elsewhere_after_minutes": _median_or_none(entry["expired_waits"], 1),
                "outcomes": dict(entry["outcomes"]),
                "top_agents": (
                    sorted(entry["agents"].values(), key=lambda a: (-a["quotes_count"], a["actor_name"]))[:5]
                    if scope.all_records
                    else []
                ),
            }
            if scope.amounts:
                row["sales_amount"] = round(entry["_sales"], 2)
            items.append(row)

        items.sort(key=lambda r: (-r["quotes_count"], -r["sold_count"], r["name"]))
        return items

    @staticmethod
    def get_tiendas(
        scope: ActivityScope,
        days: int,
        *,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if days not in (7, 30, 90):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="days debe ser 7, 30 o 90.")
        now_dt = _utc(now)
        _, start_utc, end_utc, _, _, _, _ = _mx_day_bounds(days, now_dt)
        flt = _base_scope_filter(scope, "callcenter")
        flt["removed"] = {"$ne": True}
        flt["created_at"] = {"$gte": start_utc, "$lt": end_utc}
        recs = repo.find_records(flt)
        return {"days": days, "items": ActivityReadService._aggregate_callcenter_stores(recs, scope)}

    @staticmethod
    def get_equipo(
        scope: ActivityScope,
        days: int,
        *,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if not scope.all_records:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Necesitas permiso para ver la actividad de todo el equipo.",
            )
        if days not in (7, 30, 90):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="days debe ser 7, 30 o 90.")

        now_dt = _utc(now)
        _, start_utc, end_utc, _, _, _, _ = _mx_day_bounds(days, now_dt)
        flt = {"group_id": scope.group_id, "side": "callcenter", "removed": {"$ne": True}}
        all_recs = repo.find_records(flt)

        earliest_by_actor: Dict[str, datetime] = {}
        for r in all_recs:
            auid = _str_id(r.get("actor_uid"))
            dt = _parse_dt(r.get("created_at"))
            if auid and dt and (auid not in earliest_by_actor or dt < earliest_by_actor[auid]):
                earliest_by_actor[auid] = dt

        by_actor: Dict[str, Dict[str, Any]] = {}
        for r in all_recs:
            dt = _parse_dt(r.get("created_at"))
            if dt is None or not (start_utc <= dt < end_utc):
                continue
            auid = _str_id(r.get("actor_uid"))
            if not auid:
                continue
            entry = by_actor.setdefault(
                auid,
                {
                    "actor_uid": auid,
                    "actor_name": str(r.get("actor_name") or auid),
                    "quotes_count": 0,
                    "sold_count": 0,
                    "approved_count": 0,
                    "resp_mins": [],
                },
            )
            entry["quotes_count"] += 1
            out = str(r.get("outcome") or "open")
            if out == "sold":
                entry["sold_count"] += 1
            if out in {"sold", "approved_not_sold", "open"}:
                entry["approved_count"] += 1
            if isinstance(r.get("response_minutes"), (int, float)):
                entry["resp_mins"].append(float(r["response_minutes"]))

        recent_cutoff = now_dt - timedelta(days=14)
        items: List[Dict[str, Any]] = []
        for auid, entry in by_actor.items():
            q_cnt = entry["quotes_count"]
            first_seen = earliest_by_actor.get(auid)
            items.append(
                {
                    "actor_uid": auid,
                    "actor_name": entry["actor_name"],
                    "quotes_count": q_cnt,
                    "median_response_minutes": _median_or_none(entry["resp_mins"], 1),
                    "approved_per_100": round((entry["approved_count"] / q_cnt) * 100.0, 1) if q_cnt > 0 else None,
                    "sold_count": entry["sold_count"],
                    "recently_joined": bool(first_seen and first_seen >= recent_cutoff and q_cnt < 10),
                }
            )

        items.sort(key=lambda r: (-r["quotes_count"], -r["sold_count"], r["actor_name"]))
        return {"days": days, "items": items}
