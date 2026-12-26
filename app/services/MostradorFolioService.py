import copy
import logging
from app.repositories import MostradorFolioRepository as folioRepository
from app.services import search_terms
from app.services.CatalogLabelService import record_option_labels
from app.schemas.MostradorFolio import MostradorFolio, FolioStatus, FolioSource
from fastapi import HTTPException, Request
from app.dependencies.group_auth import (
    assert_any_group_membership,
    assert_read_any_group_access,
    is_super_admin_request,
    require_authenticated_uid,
    validate_oid,
)
from bson import ObjectId
from bson.errors import InvalidId
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo
from uuid import uuid4
from app.services.mostrador_customer_ready import (
    customer_can_view,
    customer_view,
    customer_view_only,
    edition_update,
    seller_offer_count,
)


logger = logging.getLogger(__name__)


def _now():
    return datetime.now(ZoneInfo('UTC'))


def _dispatch_notifications(result: dict) -> dict:
    from app.services import notification_fanout

    notification_fanout.persist_notification_dict(result.get("notification"))
    notification_fanout.persist_notification_dicts(result.get("notifications"))
    return result


def _generate_folio_code() -> str:
    """Short human code used by 'Capturar Folio'."""
    return uuid4().hex[-6:].upper()


def _hydrate(doc: dict) -> dict:
    enriched = dict(doc)
    enriched["origin_group"] = _group_public_info(doc.get("origin_group_id"))
    data = MostradorFolio(**enriched).toJson()
    data["customer_view_only"] = customer_view_only(doc)
    data["preparing"] = not customer_can_view(doc)
    data["offer_count"] = seller_offer_count(doc)
    return data


def create(payload: dict, creator_uid: Optional[str], group_id: Optional[str]) -> dict:
    """Seller opens a new folio (Solicitud + -> Nueva)."""
    try:
        folio = MostradorFolio(**payload)
        folio.creator_user = creator_uid
        folio.origin_group_id = folio.origin_group_id or group_id
        folio.folio_code = _generate_folio_code()
        folio.share_token = uuid4().hex
        folio.status = folio.status or FolioStatus.DRAFT
        folio.source = folio.source or FolioSource.COUNTER
        folio.created_at = _now()
        folio.updated_at = _now()

        data = folio.toJson()
        data.pop("_id", None)

        result = folioRepository.insert(data)
        created = folioRepository.find_by_id(str(result.inserted_id))
        return _hydrate(created)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error while creating folio {e}")


_FOLIO_SEARCH_FIELDS = (
    "folio_code",
    "customer.name",
    "customer.phone",
    "vehicle.maker",
    "vehicle.model",
    "pieces.name",
    "pieces.tipoParteDescripcion",
)
# The year can be stored as a number, which a plain $regex never matches.
_FOLIO_YEAR_TEXT = {"$convert": {"input": "$vehicle.year", "to": "string", "onError": "", "onNull": ""}}


def _folio_search_filter(search: Optional[str]) -> Optional[dict]:
    """Same rules as Inicio's search: every word must appear in some field, in any order, ignoring case and
    accents; words are escaped, cut at 40 characters, at most 5."""
    words = search_terms.words(search)
    if not words:
        return None
    clauses = []
    for word in words:
        pattern = search_terms.word_pattern(word)
        options: List[dict] = [{field: {"$regex": pattern, "$options": "i"}} for field in _FOLIO_SEARCH_FIELDS]
        options.append({"$expr": {"$regexMatch": {"input": _FOLIO_YEAR_TEXT, "regex": pattern, "options": "i"}}})
        clauses.append({"$or": options})
    return {"$and": clauses}


def list_for_group(
    group_id: Optional[str],
    page: Optional[int] = None,
    limit: Optional[int] = None,
    search: Optional[str] = None,
    hide_assigned: bool = False,
) -> List[dict]:
    """The group's folios. `hide_assigned` leaves out the ones it created and assigned to a buyer store: those
    became part requests the seller quotes from Remotas, and the folio is read-only for the seller from then on."""
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")
    try:
        own: Dict[str, Any] = {"origin_group_id": group_id}
        if hide_assigned:
            own["customer.group_id"] = {"$in": [None, ""]}
        filters: Dict[str, Any] = {
            "$or": [
                own,
                {"participant_shops.group_id": group_id},
            ]
        }
        search_filter = _folio_search_filter(search)
        if search_filter:
            filters = {"$and": [filters, search_filter]}
        skip = ((page or 1) - 1) * limit if limit else 0
        return [_hydrate(d) for d in folioRepository.find(filters, skip=skip, limit=limit or 0)]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error while listing folios {e}")


def list_orphans(group_id: Optional[str], limit: int = 20) -> List[dict]:
    """POS folios created at this seller's counter with no linked Eassymo customer."""
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")
    try:
        docs = folioRepository.find_orphans(group_id, limit=limit)
        return [_hydrate(d) for d in docs]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error while listing orphan folios {e}")


def _normalize_phone_e164(phone: str) -> str:
    """Normalize a phone string to E.164 (+52 for 10-digit MX numbers)."""
    raw = (phone or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    if raw.startswith("+") and digits:
        return f"+{digits}"
    if len(digits) == 10:
        return f"+52{digits}"
    if digits:
        return f"+{digits}"
    return raw


def _phone_lookup_variants(phone: str) -> List[str]:
    """Build phone variants stored on folio.customer.phone for lookup."""
    e164 = _normalize_phone_e164(phone)
    digits = "".join(ch for ch in e164 if ch.isdigit())
    variants = []
    for candidate in (e164, phone.strip(), f"+{digits}" if digits else None):
        if candidate and candidate not in variants:
            variants.append(candidate)
    if len(digits) >= 10:
        last10 = digits[-10:]
        for candidate in (last10, f"+52{last10}"):
            if candidate not in variants:
                variants.append(candidate)
    return variants


_DISCARDED_PIECE_STATUSES = {"agotada", "no_manejo"}


def _folio_piece_preview(doc: dict, max_names: int = 2) -> str:
    discarded = {"agotada", "no_manejo"}
    pieces = doc.get("pieces") or []
    active = [p for p in pieces if p.get("status") not in discarded]
    pool = active if active else pieces
    names = [
        (p.get("name") or p.get("tipoParteDescripcion") or "").strip()
        for p in pool[:max_names]
    ]
    names = [n for n in names if n]
    if not names:
        return ""
    if len(pool) > max_names:
        return f"{', '.join(names)}…"
    return ", ".join(names)


def _folio_guest_summary(doc: dict) -> dict:
    """Lightweight folio card for guest list screens (no full piece payloads)."""
    vehicle = doc.get("vehicle") or {}
    vehicle_label = " ".join(
        str(part).strip()
        for part in (vehicle.get("year"), vehicle.get("maker"), vehicle.get("model"))
        if part
    ) or "Sin vehículo"
    customer = doc.get("customer") or {}
    updated_at = doc.get("updated_at")
    return {
        "share_token": doc.get("share_token"),
        "folio_code": doc.get("folio_code"),
        "status": doc.get("status"),
        "vehicle_label": vehicle_label,
        "piece_preview": _folio_piece_preview(doc),
        "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
        "customer_name": customer.get("name"),
    }


def list_by_verified_phone(phone: str, limit: int = 25) -> List[dict]:
    """Return guest folio summaries for a Firebase-verified phone number."""
    if not phone or not str(phone).strip():
        return []
    seen_tokens = set()
    summaries: List[dict] = []
    for variant in _phone_lookup_variants(phone):
        docs = folioRepository.find_by_customer_phone(variant, limit=limit)
        for doc in docs:
            token = doc.get("share_token")
            if not token or token in seen_tokens:
                continue
            seen_tokens.add(token)
            summaries.append(_folio_guest_summary(doc))
        if len(summaries) >= limit:
            break
    summaries.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
    return summaries[:limit]


def _propagate_customer_to_orders(order_ids: List[str], customer: dict) -> None:
    """Reassign existing Order docs to the linked buyer group after customer link."""
    from app.repositories import OrderRepository as orderRepository
    from app.schemas.Order import Order

    customer_group_id = customer.get("group_id")
    if not customer_group_id:
        return

    customer_uid = customer.get("user_uid")
    for order_id in order_ids or []:
        try:
            order_doc = orderRepository.find_one({"_id": ObjectId(order_id)})
            if not order_doc:
                continue
            order_doc = dict(order_doc)
            order_doc["group"] = str(customer_group_id)
            if customer_uid:
                order_doc["creator_user"] = customer_uid
            part_request = order_doc.get("part_request")
            if isinstance(part_request, dict):
                part_request = {**part_request, "creatorGroup": str(customer_group_id)}
                if customer_uid:
                    part_request["creatorUser"] = customer_uid
                order_doc["part_request"] = part_request
            order = Order(**order_doc)
            order_data = order.toJson()
            order_data.pop("_id", None)
            orderRepository.edit(ObjectId(order_id), order_data)
        except Exception:
            continue


def get(folio_id: str) -> dict:
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _ensure_mostrador_orders_materialized(folio_id, swallow_errors=True)
    doc = folioRepository.find_by_id(folio_id) or doc
    return _hydrate(doc)


def get_by_share_token(
    share_token: str,
    *,
    require_ready: bool = False,
    for_customer: bool = False,
) -> dict:
    doc = folioRepository.find_by_share_token(share_token)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    folio_id = str(doc["_id"])
    _ensure_mostrador_orders_materialized(folio_id, swallow_errors=True)
    doc = folioRepository.find_by_id(folio_id) or doc
    if require_ready and not _folio_share_ready(doc):
        raise HTTPException(status_code=404, detail="Folio not found")
    hydrated = _hydrate(doc)
    summaries = sibling_draft_summaries(
        hydrated.get("sibling_uid"),
        include_blocked=not require_ready,
    )
    if summaries:
        hydrated["sibling_drafts"] = summaries
    if for_customer and hydrated.get("preparing"):
        # Names and quantities only, like the sibling summaries: the WhatsApp draft card needs them.
        hydrated["piece_rows"] = _piece_rows(hydrated.get("pieces") or [])
        hydrated["pieces"] = []
        hydrated["customer_editions"] = []
    if for_customer:
        hydrated = customer_view(hydrated)
    return hydrated


def get_for_origin_seller(share_token: str, caller_uid: str) -> dict:
    """Return a draft to the selling shop even when it is not ready to share."""
    from app.dependencies.group_auth import assert_group_membership

    doc = folioRepository.find_by_share_token(share_token)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    origin_group_id = str(doc.get("origin_group_id") or "")
    assert_group_membership(caller_uid, origin_group_id)
    return get_by_share_token(share_token, require_ready=False)


def _folio_share_ready(doc: dict) -> bool:
    from app.services.WhatsappClarificationService import folio_share_ready

    # A list the customer can already open keeps its link, even without a year.
    return customer_can_view(doc) or folio_share_ready(doc)


def _public_vehicle_label(vehicle: Optional[dict]) -> str:
    vehicle = vehicle or {}
    head = " ".join(
        str(vehicle.get(key)).strip()
        for key in ("maker", "model", "year")
        if vehicle.get(key)
    )
    engine = str(vehicle.get("engine") or "").strip()
    if engine and engine.replace(".", "", 1).isdigit():
        engine = f"{engine}L"
    if engine:
        return f"{head} · {engine}".strip(" ·")
    return head


def _piece_rows(pieces: List[dict]) -> List[dict]:
    rows = []
    for piece in pieces or []:
        label = (piece.get("name") or piece.get("tipoParteDescripcion") or "Pieza").strip()
        qty = piece.get("qty") or 1
        unit = piece.get("unitOfMeasure") or "pieza"
        rows.append({"label": label, "qty_label": f"{qty} {unit}".strip()})
    return rows


def _open_question_prompts(doc: dict) -> List[str]:
    from app.services.WhatsappClarificationService import question_copy_text

    prompts = []
    for question in doc.get("whatsapp_pending_questions") or []:
        if question.get("status") != "open":
            continue
        prompt = question_copy_text(question)
        if prompt:
            prompts.append(prompt)
    return prompts


def _alert_payloads(doc: dict) -> List[dict]:
    from app.services.WhatsappClarificationService import (
        open_questions,
        question_acknowledged,
        question_copy_text,
        question_severity,
    )

    payloads = []
    for question in open_questions(doc):
        text = question_copy_text(question)
        if not text:
            continue
        payloads.append(
            {
                "id": question.get("id"),
                "severity": question_severity(question),
                "copy_text": text,
                "acknowledged": question_acknowledged(question),
            }
        )
    return payloads


def sibling_draft_summaries(
    sibling_uid: Optional[str], *, include_blocked: bool = True
) -> List[dict]:
    """Compact public cards for drafts that share one continued WhatsApp request."""
    uid = (sibling_uid or "").strip()
    if not uid:
        return []
    docs = folioRepository.find_by_sibling_uid(uid)
    if len(docs) < 2:
        return []
    summaries = []
    for doc in docs:
        customer = doc.get("customer") or {}
        if not include_blocked and not _folio_share_ready(doc):
            continue
        summaries.append({
            "folio_id": str(doc.get("_id")),
            "folio_code": doc.get("folio_code"),
            "share_token": doc.get("share_token"),
            "vehicle_label": _public_vehicle_label(doc.get("vehicle") or {}),
            "piece_rows": _piece_rows(doc.get("pieces") or []),
            "pending_clarifications": _open_question_prompts(doc),
            "alerts": _alert_payloads(doc),
            "customer_name": (customer.get("name") or "").strip() or None,
            "assigned": _is_assigned_to_buyer(doc),
            "customer_ready": customer_can_view(doc),
            "offer_count": seller_offer_count(doc),
        })
    return summaries


def _customer_with_display_name(existing: Optional[dict], name: str) -> dict:
    current = dict(existing or {})
    customer_type = current.get("type") or "guest"
    if hasattr(customer_type, "value"):
        customer_type = customer_type.value
    current["type"] = customer_type
    current["name"] = name
    return current


def label_customer_on_folio(folio_id: str, name: Optional[str], caller_uid: str) -> dict:
    """Store a seller-facing client name on a draft and its sibling vehicles.

    Only a member of the selling shop can do this. Does not assign a buyer
    business and does not change folio status.
    """
    from app.dependencies.group_auth import assert_group_membership

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    origin_group_id = str(doc.get("origin_group_id") or "")
    assert_group_membership(caller_uid, origin_group_id)
    if _is_assigned_to_buyer(doc):
        raise HTTPException(
            status_code=409,
            detail="Este borrador ya está asignado a un negocio",
        )

    cleaned = " ".join((name or "").split())
    if not cleaned:
        raise HTTPException(status_code=400, detail="Escribe el nombre del cliente")
    if len(cleaned) > 80:
        raise HTTPException(status_code=400, detail="El nombre es demasiado largo")

    targets = [doc]
    sibling_uid = (doc.get("sibling_uid") or "").strip()
    if sibling_uid:
        siblings = folioRepository.find_by_sibling_uid(sibling_uid)
        if siblings:
            targets = siblings

    now = _now()
    for folio in targets:
        if _is_assigned_to_buyer(folio):
            continue
        sibling_origin = str(folio.get("origin_group_id") or "")
        if sibling_origin and sibling_origin != origin_group_id:
            continue
        folioRepository.edit(
            str(folio.get("_id")),
            {
                "customer": _customer_with_display_name(folio.get("customer"), cleaned),
                "updated_at": now,
            },
        )
    share_token = str(doc.get("share_token") or "")
    if share_token:
        return get_by_share_token(share_token)
    return get(folio_id)


def list_sibling_folios(sibling_uid: str) -> List[dict]:
    uid = (sibling_uid or "").strip()
    if not uid:
        return []
    return [_hydrate(doc) for doc in folioRepository.find_by_sibling_uid(uid)]


def folio_id_for_customer_change(share_token: str) -> str:
    """Public mutations stay closed while the list is hidden or view-only."""
    doc = folioRepository.find_by_share_token(share_token)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if not _folio_share_ready(doc):
        raise HTTPException(status_code=404, detail="Folio not found")
    if not customer_can_view(doc):
        raise HTTPException(
            status_code=409,
            detail="El mostrador todavía está preparando esta lista",
        )
    if customer_view_only(doc):
        raise HTTPException(status_code=409, detail="Esta lista es solo de consulta")
    return str(doc["_id"])


def folio_id_by_share_token(share_token: str) -> str:
    doc = folioRepository.find_by_share_token(share_token)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if not _folio_share_ready(doc):
        raise HTTPException(status_code=404, detail="Folio not found")
    return str(doc["_id"])


def folio_and_shop_by_tube_token(tube_token: str):
    """Resolve (folio_id, shop) for a temp-shop tube token."""
    doc = folioRepository.find_by_tube_token(tube_token)
    if not doc:
        raise HTTPException(status_code=404, detail="Tube not found")
    shop = next(
        (s for s in (doc.get("participant_shops") or []) if s.get("tube_token") == tube_token),
        None,
    )
    return str(doc["_id"]), shop, doc


def update_pieces(folio_id: str, pieces: List[dict]) -> dict:
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_seller_edit_allowed(doc)
    pieces = _merge_hidden_options(doc, pieces)
    _reject_sent_quote_changes(doc, pieces=pieces)
    _reject_new_pieces_when_ordered(doc, pieces)
    _reject_ordered_piece_option_changes(doc, pieces)
    # validate through schema by round-tripping the whole doc
    merged = {**doc, "pieces": pieces, "updated_at": _now()}
    validated = MostradorFolio(**merged)
    normalized = [p.model_dump() for p in validated.pieces]
    edition = edition_update(doc, normalized, doc.get("vehicle"), now=_now())
    updated = folioRepository.set_pieces(folio_id, normalized, _now())
    record_option_labels(
        _labelable_options(normalized),
        doc.get("creator_user"),
        known=_labelable_options(doc.get("pieces") or []),
    )
    if edition:
        folioRepository.edit(folio_id, edition)
    sync_assigned_folio(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed)


def update(folio_id: str, patch: Dict[str, Any]) -> dict:
    """Generic patch of top-level folio fields (vehicle, customer, status, source)."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if isinstance(patch.get("pieces"), list):
        patch = {**patch, "pieces": _merge_hidden_options(doc, patch["pieces"])}
    if any(k in patch for k in ("pieces", "vehicle")):
        _require_seller_edit_allowed(doc)
        _reject_sent_quote_changes(doc, pieces=patch.get("pieces"), vehicle=patch.get("vehicle"))
    if "pieces" in patch:
        _reject_new_pieces_when_ordered(doc, patch["pieces"])
        _reject_ordered_piece_option_changes(doc, patch["pieces"])
    _reject_sent_field_changes(doc, patch)
    allowed = {
        "vehicle",
        "customer",
        "status",
        "source",
        "pieces",
        "participant_shops",
        "visibility",
        "part_request_ids",
        "assignment_with_options",
        "sibling_uid",
        "whatsapp_pending_questions",
        "share_prices",
        "share_codes",
    }
    # Raises when a piece is already ordered and the value would change.
    _visibility_patch(doc, patch.get("share_prices"), patch.get("share_codes"))
    merged = {**doc}
    for key, value in patch.items():
        if key in allowed:
            merged[key] = value
    if "vehicle" in patch and "whatsapp_pending_questions" not in patch:
        from app.services.WhatsappClarificationService import close_vehicle_questions

        merged["whatsapp_pending_questions"] = close_vehicle_questions(
            doc.get("whatsapp_pending_questions"), merged.get("vehicle")
        )
    edition = edition_update(
        doc,
        merged.get("pieces") or [],
        merged.get("vehicle"),
        now=_now(),
    )
    if edition:
        merged.update(edition)
    merged["updated_at"] = _now()
    validated = MostradorFolio(**merged)
    data = validated.toJson()
    data.pop("_id", None)
    updated = folioRepository.edit(folio_id, data)
    return _hydrate(updated)


def patch_for_seller(folio_id: str, patch: Dict[str, Any], caller_uid: str) -> dict:
    """PUT /mostrador/{id}: only a member of the selling store edits its quote."""
    from app.dependencies.group_auth import assert_group_membership

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    assert_group_membership(caller_uid, _seller_origin(doc))
    if set(patch) == {"pieces"}:
        return update_pieces(folio_id, patch["pieces"])
    return update(folio_id, patch)


def _visibility_patch(
    doc: dict, share_prices: Optional[bool], share_codes: Optional[bool]
) -> Dict[str, Any]:
    """Fields to store for what the customer sees of the seller's offers.

    Only values that change count. Once any piece is ordered nothing about
    this may change, in either direction.
    """
    patch: Dict[str, Any] = {}
    for key, value in (("share_prices", share_prices), ("share_codes", share_codes)):
        if value is None:
            continue
        wanted = bool(value)
        if (doc.get(key) is not False) != wanted:
            patch[key] = wanted
    if patch and _has_ordered_pieces(doc):
        raise HTTPException(
            status_code=409,
            detail="Ya hay piezas ordenadas: no se puede cambiar lo que ve el cliente",
        )
    return patch


def mark_customer_ready(
    folio_id: str,
    share_prices: Optional[bool] = None,
    share_codes: Optional[bool] = None,
) -> dict:
    """One-way: the customer may look at the list. Ordering stays on Compartir."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if doc.get("customer_ready") is True:
        return _hydrate(doc)
    now = _now()
    folioRepository.edit(
        folio_id,
        {
            "customer_ready": True,
            "customer_ready_at": now,
            "customer_visible_baseline": {
                "pieces": doc.get("pieces") or [],
                "vehicle": doc.get("vehicle"),
            },
            "customer_editions": doc.get("customer_editions") or [],
            "updated_at": now,
            **_visibility_patch(doc, share_prices, share_codes),
        },
    )
    return get(folio_id)


def enable_for_buyer(
    folio_ids: List[str],
    acknowledged: bool,
    caller_uid: str,
    share_prices: Optional[bool] = None,
    share_codes: Optional[bool] = None,
) -> dict:
    """Seller: let the buyer look at one or more drafts in one step.

    Only a missing year, make or model blocks a draft; warnings never do and
    need no acknowledgment (the argument is accepted and ignored). Blocked
    drafts are reported and skipped while the rest are enabled.
    """
    from app.dependencies.group_auth import assert_group_membership
    from app.services.WhatsappClarificationService import (
        car_identity_line,
        car_identity_missing,
    )

    ids = []
    for raw in folio_ids or []:
        value = str(raw or "").strip()
        if value and value not in ids:
            ids.append(value)
    if not ids:
        raise HTTPException(status_code=400, detail="Elige al menos un borrador")

    plans = []
    for folio_id in ids:
        doc = folioRepository.find_by_id(folio_id)
        if not doc:
            raise HTTPException(status_code=404, detail="Folio not found")
        assert_group_membership(caller_uid, str(doc.get("origin_group_id") or ""))

        if doc.get("customer_ready") is True or customer_can_view(doc):
            plans.append({"folio_id": folio_id, "doc": doc, "status": "already_enabled"})
            continue

        missing = car_identity_missing(doc)
        if missing:
            plans.append(
                {
                    "folio_id": folio_id,
                    "doc": doc,
                    "status": "blocked",
                    "blocked_by": [car_identity_line(missing)],
                }
            )
            continue
        plans.append({"folio_id": folio_id, "doc": doc, "status": "enabled"})

    results = []
    for plan in plans:
        entry = {"folio_id": plan["folio_id"], "status": plan["status"]}
        if plan["status"] == "blocked":
            entry["blocked_by"] = plan["blocked_by"]
        elif plan["status"] == "enabled":
            doc = plan["doc"]
            # The choice only matters for a draft that has offers to hide.
            visibility = {}
            if seller_offer_count(doc) > 0:
                if share_prices is not None:
                    visibility["share_prices"] = share_prices
                if share_codes is not None:
                    visibility["share_codes"] = share_codes
            mark_customer_ready(plan["folio_id"], **visibility)
        results.append(entry)
    return {"results": results}


def send_to_customer(
    folio_id: str,
    caller_uid: str,
    *,
    whatsapp_phone: str,
    customer_name: Optional[str],
    share_prices: Optional[bool],
    share_codes: Optional[bool],
    client_origin: Optional[str],
) -> dict:
    """Seller: enable a quote and its sibling quotes for the buyer and share one link.

    The set is the anchor folio plus the other cars of the same sibling_uid
    (anchor first). Any missing year, make or model refuses the whole set.
    """
    from app.dependencies.group_auth import assert_group_membership
    from app.services.WhatsappClarificationService import (
        car_identity_line,
        car_identity_missing,
    )

    anchor = folioRepository.find_by_id(folio_id)
    if not anchor:
        raise HTTPException(status_code=404, detail="Folio not found")
    anchor_origin = str(anchor.get("origin_group_id") or "")
    assert_group_membership(caller_uid, anchor_origin)

    typed_name = " ".join((customer_name or "").split())
    if len(typed_name) > 80:
        raise HTTPException(status_code=400, detail="El nombre es demasiado largo")

    anchor_id = str(anchor.get("_id") or folio_id)
    folios = [anchor]
    sibling_uid = (anchor.get("sibling_uid") or "").strip()
    if sibling_uid:
        siblings = list_sibling_folios(sibling_uid)
        if len(siblings) >= 2:
            # Only this store's cars: a sibling moved to another store is not this link's to send.
            folios += [
                s
                for s in siblings
                if str(s.get("_id") or s.get("id")) != anchor_id
                and str(s.get("origin_group_id") or "") == anchor_origin
            ]
    with_siblings = len(folios) > 1

    for doc in folios:
        missing = car_identity_missing(doc)
        if not missing:
            continue
        vehicle = doc.get("vehicle") or {}
        car = " ".join(
            part for part in (str(vehicle.get("maker") or "").strip(), str(vehicle.get("model") or "").strip()) if part
        )
        detail = car_identity_line(missing, verb="enviar", car=(car or None) if with_siblings else None)
        raise HTTPException(status_code=409, detail=detail)

    digits = "".join(ch for ch in str(whatsapp_phone or "") if ch.isdigit())
    if len(digits) != 10:
        raise HTTPException(status_code=400, detail="Escribe los 10 dígitos del WhatsApp.")

    ids = [anchor_id] + [str(d.get("_id") or d.get("id")) for d in folios[1:]]
    # Raises 409 for a visibility change on an ordered quote, before any sibling is enabled.
    _visibility_patch(anchor, share_prices, share_codes)
    enable_for_buyer(ids, True, caller_uid, share_prices=share_prices, share_codes=share_codes)

    stored = anchor.get("customer") or {}
    customer: Dict[str, Any] = {**stored, "type": stored.get("type") or "guest", "phone": digits}
    if typed_name and not stored.get("name"):
        customer["name"] = typed_name

    shared = share(
        anchor_id,
        customer=customer,
        whatsapp_phone=digits,
        client_origin=client_origin,
        share_prices=share_prices,
        share_codes=share_codes,
    )
    _append_activity_log(
        anchor_id,
        "sent_to_customer",
        "Cotización enviada al cliente",
        notify_guest=False,
        by=caller_uid,
        folio_ids=ids,
    )
    return {"folio_ids": ids, "share_url": shared["share_url"], "folio": shared["folio"]}


def _filter_pieces_for_visibility(folio_doc: dict, key: str) -> dict:
    """Return a copy of the folio exposing only pieces allowed for a given visibility key."""
    visibility = folio_doc.get("visibility") or {}
    allowed_ids = visibility.get(key)
    if allowed_ids is None:
        return folio_doc
    pieces = [p for p in (folio_doc.get("pieces") or []) if p.get("piece_id") in allowed_ids]
    return {**folio_doc, "pieces": pieces}


def _option_of_shop(option: dict, shop_key: str) -> bool:
    return option.get("source_shop_id") == shop_key


def _scope_options_for_shop(folio_doc: dict, shop_key: str) -> dict:
    """A participant shop only ever sees ITS OWN options — never other shops' bids."""
    pieces = []
    for p in (folio_doc.get("pieces") or []):
        pieces.append({
            **p,
            "options": [
                o for o in (p.get("options") or [])
                if _option_of_shop(o, shop_key)
            ],
        })
    return {**folio_doc, "pieces": pieces}


def _offer_to_mostrador_option(offer: dict, fallback_group_id: str) -> dict:
    """Map a PartRequest Offer document into a folio MostradorOption shape."""
    group_info = offer.get("group_info") or {}
    shop_name = group_info.get("name") if isinstance(group_info, dict) else None
    group_id = str(offer.get("group_id") or fallback_group_id or "")
    brand = (offer.get("brand") or "").strip()
    price = offer.get("price")
    return {
        "brand": offer.get("brand"),
        "code": offer.get("code"),
        "price": price,
        "guarantee": offer.get("guarantee"),
        "unit_of_measure": offer.get("unit_of_measure") or "Pieza",
        "photos": offer.get("photos") or [],
        "note": offer.get("internalComments") or offer.get("publicComments"),
        "ready": bool(brand and price is not None),
        "availability_status": "",
        "source_shop_id": group_id,
        "source_shop_name": shop_name,
        "captured_by_buyer": False,
        "source_confirmation": None,
    }


def _merge_part_request_offers_into_folio(doc: dict, shop_group_id: str) -> dict:
    """Project seller PartRequest offers back into folio options for assist/capture reads."""
    if not shop_group_id or not _assignment_context(doc):
        return doc

    from app.repositories import PartRequestRepository as partRequestRepository
    from app.repositories import OfferRepository as offerRepository
    from app.schemas.Offer import OfferStatus

    folio_id_str = str(doc.get("_id") or "")
    if not folio_id_str:
        return doc

    active_statuses = [
        OfferStatus.created.value,
        OfferStatus.selected.value,
        OfferStatus.pending_approval.value,
        OfferStatus.workshop_approval_pending.value,
        OfferStatus.pending_changes.value,
    ]

    prs = list(partRequestRepository.find(
        {"mostrador_folio_id": folio_id_str, "isActive": True}, {}
    ))
    pr_by_piece = {
        str(pr.get("mostrador_piece_id")): str(pr["_id"])
        for pr in prs
        if pr.get("mostrador_piece_id")
    }

    pieces: List[dict] = []
    for piece in doc.get("pieces") or []:
        piece_id = piece.get("piece_id")
        if not piece_id or piece.get("status") in _DISCARDED_PIECE_STATUSES:
            pieces.append(piece)
            continue

        pr_id = pr_by_piece.get(str(piece_id))
        if not pr_id:
            pieces.append(piece)
            continue

        options = list(piece.get("options") or [])
        option_by_key = {
            _option_match_key(opt, shop_group_id): idx
            for idx, opt in enumerate(options)
        }

        offers = list(offerRepository.find({
            "request_id": pr_id,
            "group_id": str(shop_group_id),
            "status": {"$in": active_statuses},
        }, {}))

        for offer in offers:
            opt = _offer_to_mostrador_option(offer, shop_group_id)
            if not opt.get("brand") or opt.get("price") is None:
                continue
            key = _option_match_key(opt, shop_group_id)
            if key in option_by_key:
                idx = option_by_key[key]
                options[idx] = {**options[idx], **opt}
            else:
                option_by_key[key] = len(options)
                options.append(opt)

        pieces.append({**piece, "options": options})

    return {**doc, "pieces": pieces}


def _participant_shop_entry(doc: dict, group_id: str) -> Optional[dict]:
    return next(
        (
            s for s in (doc.get("participant_shops") or [])
            if s.get("eassymo") and str(s.get("group_id") or "") == str(group_id)
        ),
        None,
    )


def _require_participant_or_origin(doc: dict, group_id: str) -> dict:
    """Return participant shop entry, or allow origin seller group (full access)."""
    if str(doc.get("origin_group_id") or "") == str(group_id):
        return {}
    shop = _participant_shop_entry(doc, group_id)
    if not shop:
        raise HTTPException(status_code=403, detail="Group is not a participant on this folio")
    return shop


def get_tube(tube_token: str) -> dict:
    """Temp-shop restricted view: only pieces the tube is allowed to quote."""
    doc = folioRepository.find_by_tube_token(tube_token)
    if not doc:
        raise HTTPException(status_code=404, detail="Tube not found")
    shop_entry = next(
        (s for s in (doc.get("participant_shops") or []) if s.get("tube_token") == tube_token),
        None,
    )
    scoped = _filter_pieces_for_visibility(doc, tube_token)
    scoped = _scope_options_for_shop(scoped, tube_token)
    hydrated = _hydrate(scoped)
    if shop_entry:
        hydrated["tube_shop"] = {
            "tube_token": tube_token,
            "name": shop_entry.get("name") or "Tienda invitada",
        }
        hydrated["participant_shops"] = [shop_entry]
    else:
        hydrated["participant_shops"] = []
    return hydrated


def require_tube_token(tube_token: str) -> dict:
    """Validate tube token and return the matching participant shop entry."""
    doc = folioRepository.find_by_tube_token(tube_token)
    if not doc:
        raise HTTPException(status_code=404, detail="Tube not found")
    shop = next(
        (s for s in (doc.get("participant_shops") or []) if s.get("tube_token") == tube_token),
        None,
    )
    if not shop:
        raise HTTPException(status_code=404, detail="Tube shop not found")
    return shop


def get_for_group(folio_id: str, group_id: str) -> dict:
    """Invited Eassymo group view: visibility-scoped pieces + own options only."""
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")

    origin = str(doc.get("origin_group_id") or "")
    if origin == str(group_id):
        hydrated = _origin_view(doc, group_id)
        hydrated["linked_quotes"] = _linked_quotes(doc)
        return hydrated

    shop = _participant_shop_entry(doc, group_id)
    if not shop:
        raise HTTPException(status_code=403, detail="Group is not a participant on this folio")

    scoped = _filter_pieces_for_visibility(doc, group_id)
    merged = _merge_part_request_offers_into_folio(scoped, group_id)
    scoped = _scope_options_for_shop(merged, group_id)
    hydrated = _hydrate(scoped)
    hydrated["linked_quotes"] = []
    return hydrated


def _origin_view(doc: dict, group_id: str) -> dict:
    """A folio as its selling store sees it: own offers merged, other shops' bids hidden."""
    merged = _merge_part_request_offers_into_folio(doc, group_id)
    return _hydrate(_scope_options_for_shop(merged, group_id))


def _linked_quotes(doc: dict) -> List[dict]:
    """The other cars' quotes from the same customer request, same store only."""
    sibling_uid = str(doc.get("sibling_uid") or "").strip()
    if not sibling_uid:
        return []
    own_id = str(doc.get("_id"))
    origin = str(doc.get("origin_group_id") or "")
    linked = []
    for sibling in folioRepository.find_by_sibling_uid(sibling_uid):
        if str(sibling.get("_id")) == own_id:
            continue
        if str(sibling.get("origin_group_id") or "") != origin:
            continue
        hydrated = _origin_view(sibling, origin)
        vehicle = hydrated.get("vehicle") or {}
        linked.append(
            {
                "folio_id": str(sibling.get("_id")),
                "vehicle_label": _public_vehicle_label(vehicle),
                "vehicle": vehicle,
                "pieces": hydrated.get("pieces") or [],
            }
        )
    return linked


def move_targets(folio_id: str, caller_uid: str) -> List[dict]:
    """Stores the caller can create quotes in, other than the folio's current one."""
    from app.dependencies.group_auth import assert_group_membership
    from app.repositories import GroupRepository as groupRepository
    from app.services import authz

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    current = str(doc.get("origin_group_id") or "")
    assert_group_membership(caller_uid, current)
    targets = []
    for group in groupRepository.find_by_user(caller_uid):
        group_id = str(group.get("_id"))
        if group_id == current or not authz.can(caller_uid, group_id, "pos.create"):
            continue
        targets.append({"group_id": group_id, "name": group.get("name")})
    return targets


def move_to_store(folio_id: str, target_group_id: str, caller_uid: str) -> dict:
    """Seller: move a quote that has not been sent to another of their stores."""
    from app.dependencies.group_auth import assert_group_membership
    from app.services import authz

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    origin_group_id = str(doc.get("origin_group_id") or "")
    assert_group_membership(caller_uid, origin_group_id)
    if not authz.can(caller_uid, origin_group_id, "pos.create"):
        raise HTTPException(status_code=403, detail="No puedes mover esta cotización.")
    # Part requests are what a send to a business in Red creates; they make the quote read as sent too,
    # so this is checked first to say what actually happened.
    if doc.get("part_request_ids"):
        raise HTTPException(
            status_code=409, detail="Ya pediste precios a otras tiendas; no se puede mover."
        )

    status = doc.get("status")
    status = getattr(status, "value", status)
    if customer_can_view(doc) or status != "draft":
        raise HTTPException(
            status_code=409, detail="Ya se la enviaste a tu cliente; no se puede mover."
        )
    if _has_ordered_pieces(doc):
        raise HTTPException(
            status_code=409, detail="Ya tiene piezas ordenadas; no se puede mover."
        )
    if _is_assigned_to_buyer(doc):
        raise HTTPException(
            status_code=409, detail="Este borrador ya está asignado a un negocio"
        )
    target = str(target_group_id or "")
    entry = next((t for t in move_targets(folio_id, caller_uid) if t["group_id"] == target), None)
    if not entry:
        raise HTTPException(status_code=403, detail="No puedes mover la cotización a esa tienda.")

    now = _now()
    moved = folioRepository.move_origin_store(
        folio_id,
        from_group_id=origin_group_id,
        to_group_id=target,
        to_group_name=entry["name"],
        now=now,
    )
    if not moved:
        raise HTTPException(status_code=409, detail="La cotización cambió. Vuelve a intentarlo.")
    _append_activity_log(
        folio_id,
        "moved_store",
        f"Cotización movida a {entry['name']}",
        notify_guest=False,
        now=now,
        **{"from": origin_group_id, "to": target, "by": caller_uid},
    )
    return get(folio_id)


def store_switch_target(folio_id: str, caller_uid: str) -> Optional[dict]:
    """The folio's store, when the caller works there and may view it; else None."""
    from app.dependencies.group_auth import user_belongs_to_group
    from app.repositories import GroupRepository as groupRepository
    from app.services import authz

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    group_id = str(doc.get("origin_group_id") or "")
    if not group_id:
        return None
    group = groupRepository.find_by_id(group_id)
    if not group or not user_belongs_to_group(caller_uid, group_id):
        return None
    if not authz.can(caller_uid, group_id, "pos.view"):
        return None
    return {"_id": group_id, "name": group.get("name"), "type": group.get("type")}


def _canonical_phone_for_match(phone: Optional[str]) -> str:
    """Canonical E.164 phone for strict equality checks (handles MX +521 legacy prefix)."""
    if not isinstance(phone, str):
        return ""
    raw = phone.strip()
    if not raw:
        return ""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return ""
    if len(digits) == 13 and digits.startswith("521"):
        return f"+52{digits[3:]}"
    return _normalize_phone_e164(raw)


def _caller_belongs_to_group(uid: str, group_id: Optional[str]) -> bool:
    from app.dependencies.group_auth import user_belongs_to_group

    gid = str(group_id or "").strip()
    if not uid or not gid or not ObjectId.is_valid(gid):
        return False
    try:
        return bool(user_belongs_to_group(uid, gid))
    except (InvalidId, ValueError, TypeError):
        return False


def _is_entitled_for_redirect_share_token(doc: dict, claims: Optional[dict]) -> bool:
    if not isinstance(claims, dict):
        return False
    if claims.get("super_admin") is True:
        return True
    uid = str(claims.get("uid") or "").strip()
    if not uid:
        return False

    if _caller_belongs_to_group(uid, doc.get("origin_group_id")):
        return True

    customer = doc.get("customer") or {}
    if isinstance(customer, dict):
        customer_uid = str(customer.get("user_uid") or "").strip()
        if customer.get("type") != "guest" and customer_uid and customer_uid == uid:
            return True
        if _caller_belongs_to_group(uid, customer.get("group_id")):
            return True
        caller_phone = _canonical_phone_for_match(claims.get("phone_number"))
        customer_phone = _canonical_phone_for_match(customer.get("phone"))
        if caller_phone and customer_phone and caller_phone == customer_phone:
            return True

    return False


def _redirect_info_payload(folio_id: str, doc: dict, *, include_share_token: bool) -> dict:
    share_token: Optional[str] = None
    if include_share_token:
        share_token = doc.get("share_token")
        if not share_token:
            share_token = uuid4().hex
            folioRepository.edit(folio_id, {"share_token": share_token, "updated_at": _now()})

    status = doc.get("status")
    if hasattr(status, "value"):
        status = status.value

    return {
        "origin_group_id": doc.get("origin_group_id"),
        "share_token": share_token,
        "status": status,
        "folio_code": doc.get("folio_code"),
    }


def get_redirect_info(folio_id: str, *, include_share_token: bool = True) -> dict:
    """Minimal routing fields for a folio (no pieces/pricing/customer)."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    return _redirect_info_payload(folio_id, doc, include_share_token=include_share_token)


def get_redirect_info_for_claims(folio_id: str, claims: Optional[dict]) -> dict:
    """Public redirect-info: return/mint share_token ONLY when verified claims prove entitlement."""
    if not folio_id or not ObjectId.is_valid(str(folio_id)):
        raise HTTPException(status_code=400, detail="folio_id inválido.")
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    entitled = _is_entitled_for_redirect_share_token(doc, claims)
    return _redirect_info_payload(folio_id, doc, include_share_token=entitled)


def assert_folio_claimable_by_caller(
    folio_id: str,
    caller_uid: str,
    *,
    claims: Optional[dict] = None,
    group_id: Optional[str] = None,
) -> dict:
    """Validate folio_id, caller entitlement (403), and non-guest ownership conflict (409)."""
    if not folio_id or not ObjectId.is_valid(str(folio_id)):
        raise HTTPException(status_code=400, detail="folio_id inválido.")
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")

    effective_claims = claims if isinstance(claims, dict) else {"uid": str(caller_uid)}
    if not _is_entitled_for_redirect_share_token(doc, effective_claims):
        raise HTTPException(status_code=403, detail="No tienes acceso a este folio.")

    is_super_admin = effective_claims.get("super_admin") is True
    in_origin_group = _caller_belongs_to_group(caller_uid, doc.get("origin_group_id"))
    if not (is_super_admin or in_origin_group):
        customer = doc.get("customer") or {}
        is_guest_customer = isinstance(customer, dict) and customer.get("type") == "guest"
        existing_uid = (
            "" if is_guest_customer else str((customer.get("user_uid") if isinstance(customer, dict) else "") or "").strip()
        )
        existing_group_id = str((customer.get("group_id") if isinstance(customer, dict) else "") or "").strip()
        has_part_requests = bool(doc.get("part_request_ids"))
        if existing_uid or existing_group_id or has_part_requests:
            is_owner_uid = bool(existing_uid and existing_uid == str(caller_uid))
            in_customer_group = bool(
                existing_group_id
                and (
                    (group_id and str(existing_group_id) == str(group_id))
                    or _caller_belongs_to_group(caller_uid, existing_group_id)
                )
            )
            if not (is_owner_uid or in_customer_group):
                raise HTTPException(status_code=409, detail="Este folio ya fue reclamado.")
    return doc


def _folio_access_scope(
    doc: dict,
    *,
    allow_participant: bool = False,
    allow_customer: bool = False,
) -> tuple[List[Optional[str]], List[Optional[str]]]:
    allowed_groups: List[Optional[str]] = [doc.get("origin_group_id")]
    allowed_uids: List[Optional[str]] = []
    if allow_participant:
        for shop in doc.get("participant_shops") or []:
            if isinstance(shop, dict) and shop.get("eassymo") and shop.get("group_id"):
                allowed_groups.append(shop.get("group_id"))
    if allow_customer:
        customer = doc.get("customer") or {}
        if isinstance(customer, dict):
            if customer.get("group_id"):
                allowed_groups.append(customer.get("group_id"))
            if customer.get("type") != "guest" and customer.get("user_uid"):
                allowed_uids.append(customer.get("user_uid"))
    return allowed_groups, allowed_uids


def assert_folio_access(
    request: Request,
    folio_id: str,
    *,
    write: bool,
    allow_participant: bool = False,
    allow_customer: bool = False,
) -> dict:
    """Validate folio_id (400), load folio (404), and enforce caller access (401/403)."""
    validated_id = validate_oid(folio_id, "folio_id")
    doc = folioRepository.find_by_id(validated_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    allowed_groups, allowed_uids = _folio_access_scope(
        doc,
        allow_participant=allow_participant,
        allow_customer=allow_customer,
    )
    if write:
        assert_any_group_membership(
            request,
            allowed_groups,
            allowed_uids=allowed_uids,
            detail="No tienes permiso para modificar este folio.",
        )
    else:
        assert_read_any_group_access(
            request,
            allowed_groups,
            allowed_uids=allowed_uids,
            detail="No tienes acceso a este folio.",
        )
    return doc


def assert_order_pickup_access(request: Request, order_id: str) -> dict:
    """Validate order_id (400), load order (404), and enforce seller/buyer membership (401/403)."""
    from app.repositories import OrderRepository as orderRepository

    validated_id = validate_oid(order_id, "order_id")
    order_doc = orderRepository.find_one({"_id": ObjectId(validated_id)})
    if not order_doc:
        raise HTTPException(status_code=404, detail="Order not found")
    offer = order_doc.get("offer") or {}
    seller_gid = offer.get("group_id") if isinstance(offer, dict) else None
    assert_any_group_membership(
        request,
        [seller_gid, order_doc.get("group")],
        detail="No tienes permiso para confirmar la recolección de esta orden.",
    )
    return order_doc


def claim_owner(
    folio_id: str,
    uid: str,
    group_id: str,
    name: Optional[str] = None,
    phone: Optional[str] = None,
) -> dict:
    """Claim an unclaimed folio for the authenticated user's selected group."""
    from app.dependencies.group_auth import assert_group_membership

    if not uid:
        raise HTTPException(status_code=400, detail="uid is required")
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")
    # The GroupSelected header is the caller's word only: check it before any answer.
    try:
        assert_group_membership(uid, str(group_id))
    except InvalidId:
        raise HTTPException(status_code=400, detail="La tienda seleccionada no es válida.")

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")

    customer = doc.get("customer") or {}
    existing_uid = customer.get("user_uid")
    existing_group_id = customer.get("group_id")

    if _is_claimed(doc):
        if existing_uid and str(existing_uid) == str(uid):
            return {
                "folio": _hydrate(doc),
                "claimed": False,
                "group_id": existing_group_id,
            }
        if existing_group_id and str(existing_group_id) == str(group_id):
            return {
                "folio": _hydrate(doc),
                "claimed": False,
                "group_id": existing_group_id,
            }
        raise HTTPException(status_code=409, detail="El folio ya tiene dueño")

    _refuse_selling_store(doc, uid)

    result = _link_folio_to_customer(
        folio_id,
        doc,
        uid,
        name,
        phone,
        str(group_id),
    )
    return {
        **result,
        "claimed": True,
    }


def claim_guest(
    folio_id: str, guest_device_id: str, caller_uid: Optional[str] = None
) -> dict:
    """Claim an unclaimed folio for an anonymous guest (device-scoped, no account).

    caller_uid is the signed-in user behind the request, when there is one.
    """
    if not guest_device_id:
        raise HTTPException(status_code=400, detail="guest_device_id is required")

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")

    customer = doc.get("customer") or {}
    existing_uid = customer.get("user_uid")

    if _is_claimed(doc):
        if existing_uid and str(existing_uid) == str(guest_device_id):
            return {
                "folio": _hydrate(doc),
                "claimed": False,
            }
        raise HTTPException(status_code=409, detail="El folio ya tiene dueño")

    _refuse_selling_store(doc, caller_uid)

    guest_customer = {
        "type": "guest",
        "name": customer.get("name"),
        "phone": customer.get("phone"),
        "user_uid": str(guest_device_id),
        "group_id": None,
    }
    updated = folioRepository.edit(
        folio_id,
        {"customer": guest_customer, "updated_at": _now()},
    )
    refreshed = folioRepository.find_by_id(folio_id)
    return {
        "folio": _hydrate(refreshed or updated),
        "claimed": True,
    }


def submit_group_options(
    folio_id: str,
    piece_id: str,
    options: List[dict],
    group_id: str,
) -> dict:
    """Origin or invited Eassymo group submits options (own bids only)."""
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_piece_options_editable(doc, piece_id)

    is_origin = str(doc.get("origin_group_id") or "") == str(group_id)
    shop = _participant_shop_entry(doc, group_id)
    if not is_origin and not shop:
        raise HTTPException(status_code=403, detail="Group is not a participant on this folio")

    if not is_origin:
        visibility = (doc.get("visibility") or {}).get(group_id)
        if visibility is not None and piece_id not in visibility:
            raise HTTPException(status_code=403, detail="Piece is not visible to this group")

    shop_name = (shop.get("name") if shop else None) or _group_name(group_id)
    return _merge_piece_options(
        doc,
        folio_id,
        piece_id,
        options,
        shop_id=group_id,
        shop_name=shop_name,
        captured_by_buyer=False,
        log_activity=True,
    )


def confirm_guest_option(
    folio_id: str,
    piece_id: str,
    option_index: int,
    group_id: str,
) -> dict:
    """A participant shop confirms a guest-captured option as its official bid."""
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_piece_options_editable(doc, piece_id)

    shop = _require_participant_or_origin(doc, group_id)
    shop_name = shop.get("name") if shop else _group_name(group_id)

    is_origin = str(doc.get("origin_group_id") or "") == str(group_id)
    visibility = (doc.get("visibility") or {}).get(group_id)
    if not is_origin and visibility is not None and piece_id not in visibility:
        raise HTTPException(status_code=403, detail="Piece is not visible to this group")

    target = next((p for p in (doc.get("pieces") or []) if p.get("piece_id") == piece_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Piece not found")

    options = list(target.get("options") or [])
    if option_index < 0 or option_index >= len(options):
        raise HTTPException(status_code=404, detail="Option not found")

    opt = options[option_index]
    if not opt.get("captured_by_buyer"):
        raise HTTPException(status_code=400, detail="Option was not captured by buyer")
    if opt.get("source_confirmation") == "confirmed":
        raise HTTPException(status_code=400, detail="Option already confirmed")

    options[option_index] = {
        **opt,
        "source_shop_id": group_id,
        "source_shop_name": shop_name,
        "captured_by_buyer": False,
        "source_confirmation": "confirmed",
        "ready": _option_is_ready(opt),
    }

    merged_piece = {**target, "options": options}
    new_status = _recompute_piece_status(merged_piece)
    from app.schemas.MostradorFolio import MostradorPiece
    normalized = MostradorPiece(**{**merged_piece, "status": new_status}).model_dump()

    updated = folioRepository.set_piece_options(
        folio_id, piece_id, normalized["options"], new_status, _now())
    if not updated:
        raise HTTPException(status_code=500, detail="Could not confirm option")
    sync_assigned_folio(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed)


def _labelable_options(pieces: List[dict]) -> List[dict]:
    """Options complete enough to feed the Brands / Guarantees autocomplete.

    A guest's option counts too, but only with a brand and a price filled, so
    half-typed text does not reach the shared catalog.
    """
    return [
        option
        for piece in pieces or []
        for option in (piece.get("options") or [])
        if str(option.get("brand") or "").strip()
        and option.get("price") not in (None, "")
    ]


def _option_is_ready(option: dict) -> bool:
    brand = (option.get("brand") or "").strip()
    price = option.get("price")
    return bool(brand) and price is not None and price != ""


def _recompute_piece_status(piece: dict) -> str:
    options = piece.get("options") or []
    if any(o.get("availability_status") == "no_manejo" for o in options) and not any(_option_is_ready(o) for o in options):
        return "no_manejo"
    if any(o.get("availability_status") == "agotada" for o in options) and not any(_option_is_ready(o) for o in options):
        return "agotada"
    if any(_option_is_ready(o) for o in options):
        return "cotizada"
    if options:
        return "cotizando"
    return "pendiente"


def _merge_piece_options(
    doc: dict,
    folio_id: str,
    piece_id: str,
    options: List[dict],
    shop_id: Optional[str],
    shop_name: Optional[str],
    captured_by_buyer: bool = False,
    *,
    log_activity: bool = True,
) -> dict:
    """Merge options for one shop onto a piece; preserve other shops' options."""
    target = next((p for p in (doc.get("pieces") or []) if p.get("piece_id") == piece_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Piece not found")

    others = [o for o in (target.get("options") or []) if o.get("source_shop_id") != shop_id]
    existing_keys = {_option_match_key(o, shop_id or "") for o in others}
    incoming = []
    for opt in options:
        tagged = {
            **opt,
            "source_shop_id": shop_id,
            "source_shop_name": shop_name,
            "ready": _option_is_ready(opt),
            "captured_by_buyer": captured_by_buyer,
        }
        if captured_by_buyer and not tagged.get("source_confirmation"):
            tagged["source_confirmation"] = "not_confirmed_by_shop"
        key = _option_match_key(tagged, shop_id or "")
        if key in existing_keys:
            continue
        existing_keys.add(key)
        incoming.append(tagged)

    merged_options = others + incoming
    merged_piece = {**target, "options": merged_options}
    _reject_sent_option_changes(doc, target, merged_piece)
    new_status = _recompute_piece_status(merged_piece)

    from app.schemas.MostradorFolio import MostradorPiece
    normalized = MostradorPiece(**{**merged_piece, "status": new_status}).model_dump()

    updated = folioRepository.set_piece_options(
        folio_id, piece_id, normalized["options"], new_status, _now())
    if not updated:
        raise HTTPException(status_code=500, detail="Could not update piece options")
    record_option_labels(
        _labelable_options([{"options": incoming}]),
        doc.get("creator_user"),
    )
    if log_activity:
        piece_label = _piece_display_name(target)
        shop_label = shop_name or "Una tienda"
        _append_activity_log(
            folio_id,
            "shop_option_added",
            f"{shop_label} agregó una opción para {piece_label}",
            piece_id=piece_id,
            shop_name=shop_name,
        )
    sync_assigned_folio(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed)


def submit_shop_options(
    folio_id: str,
    piece_id: str,
    options: List[dict],
    shop_id: Optional[str],
    shop_name: Optional[str],
    captured_by_buyer: bool = False,
) -> dict:
    """
    Offer Creator: a shop (or buyer-proxy) sets ITS options on a piece. Other shops'
    options on the same piece are preserved (merge by source_shop_id).
    """
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_seller_folio_editable(doc)
    _require_piece_options_editable(doc, piece_id)

    return _merge_piece_options(
        doc,
        folio_id,
        piece_id,
        options,
        shop_id,
        shop_name,
        captured_by_buyer,
        log_activity=True,
    )


def add_piece_by_shop(folio_id: str, group_id: str, piece_data: dict) -> dict:
    """Origin or invited shop appends a piece while bidding on a shared folio."""
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_capture_editable_after_order(doc)

    shop = _require_participant_or_origin(doc, group_id)
    is_origin = str(doc.get("origin_group_id") or "") == str(group_id)
    shop_name = (shop.get("name") if shop else None) or _group_name(group_id)

    name = (piece_data.get("name") or piece_data.get("tipoParteDescripcion") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")

    from app.schemas.MostradorFolio import MostradorPiece
    tipo_parte_id = piece_data.get("tipoParteId")
    if tipo_parte_id is not None and tipo_parte_id != "":
        tipo_parte_id = str(tipo_parte_id)

    piece_id = uuid4().hex
    new_piece = MostradorPiece(
        piece_id=piece_id,
        name=name,
        tipoParteDescripcion=name,
        tipoParteId=tipo_parte_id,
        categoriaId=piece_data.get("categoriaId"),
        subCategoriaId=piece_data.get("subCategoriaId"),
        qty=int(piece_data.get("qty") or 1),
        unitOfMeasure=piece_data.get("unitOfMeasure") or "Pieza",
        position=piece_data.get("position") or "No aplica",
        note=bool(piece_data.get("note", False)),
        sample=bool(piece_data.get("sample", False)),
        status="pendiente",
        options=[],
        added_by_shop_id=group_id,
        added_by_shop_name=shop_name,
    )
    pieces = list(doc.get("pieces") or [])
    pieces.insert(0, new_piece.model_dump())
    folioRepository.set_pieces(folio_id, pieces, _now())

    if not is_origin:
        visibility = dict(doc.get("visibility") or {})
        allowed = list(visibility.get(group_id) or [])
        if group_id in visibility and piece_id not in allowed:
            allowed.append(piece_id)
            visibility[group_id] = allowed
            folioRepository.edit(folio_id, {"visibility": visibility, "updated_at": _now()})

    sync_assigned_folio(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed)


def add_piece_by_guest(folio_id: str, piece_data: dict) -> dict:
    """Guest appends a free-text piece to a shared folio."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_capture_editable_after_order(doc)

    name = (piece_data.get("name") or piece_data.get("tipoParteDescripcion") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")

    from app.schemas.MostradorFolio import MostradorPiece
    tipo_parte_id = piece_data.get("tipoParteId")
    if tipo_parte_id is not None and tipo_parte_id != "":
        tipo_parte_id = str(tipo_parte_id)

    new_piece = MostradorPiece(
        piece_id=uuid4().hex,
        name=name,
        tipoParteDescripcion=name,
        tipoParteId=tipo_parte_id,
        categoriaId=piece_data.get("categoriaId"),
        subCategoriaId=piece_data.get("subCategoriaId"),
        qty=int(piece_data.get("qty") or 1),
        unitOfMeasure=piece_data.get("unitOfMeasure") or "Pieza",
        position=piece_data.get("position") or "No aplica",
        note=bool(piece_data.get("note", False)),
        sample=bool(piece_data.get("sample", False)),
        status="pendiente",
        options=[],
        added_by_guest=True,
    )
    pieces = list(doc.get("pieces") or [])
    pieces.insert(0, new_piece.model_dump())
    folioRepository.set_pieces(folio_id, pieces, _now())
    sync_assigned_folio(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed)


def remove_guest_piece(folio_id: str, piece_id: str) -> dict:
    """Guest removes a piece they added, only before it is ordered."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_capture_editable_after_order(doc)

    target = next((p for p in (doc.get("pieces") or []) if p.get("piece_id") == piece_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Piece not found")
    if not target.get("added_by_guest"):
        raise HTTPException(status_code=403, detail="Solo puedes quitar piezas que agregaste")
    if _has_live_order(target):
        raise HTTPException(status_code=403, detail="No se puede quitar una pieza ya ordenada")

    pieces = [p for p in (doc.get("pieces") or []) if p.get("piece_id") != piece_id]
    folioRepository.set_pieces(folio_id, pieces, _now())
    sync_assigned_folio(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed)


def submit_guest_piece_options(
    folio_id: str,
    piece_id: str,
    options: List[dict],
    shop_id: Optional[str] = None,
    shop_name: Optional[str] = None,
) -> dict:
    """Guest manually captures options on a piece (buyer-proxy quote)."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_piece_options_editable(doc, piece_id)

    return _merge_piece_options(
        doc,
        folio_id,
        piece_id,
        options,
        shop_id=shop_id or "guest",
        shop_name=shop_name,
        captured_by_buyer=True,
        log_activity=False,
    )


def invite_shop(
    folio_id: str,
    group_id: Optional[str],
    name: Optional[str],
    eassymo: bool,
    visible_piece_ids: Optional[List[str]],
    *,
    client_origin: Optional[str] = None,
    captured_by_buyer: bool = False,
) -> dict:
    """Add a participant shop. Temp shops (no account) get a tube_token + visibility scope.

    A piece that is already ordered stays with its order; the new shop only
    gets the pieces still open, so one ordered piece never blocks sharing the rest.
    """
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    visible_piece_ids = _open_piece_ids_for_invite(doc, visible_piece_ids)

    tube_token = None if eassymo else uuid4().hex
    shop = {
        "group_id": group_id,
        "name": name,
        "eassymo": eassymo,
        "tube_token": tube_token,
        "captured_by_buyer": captured_by_buyer or None,
    }

    updated = folioRepository.push_participant_shop(folio_id, shop, visible_piece_ids, _now())

    # apply visibility scope keyed by tube_token (temp shop) or group_id (eassymo shop)
    if visible_piece_ids is not None:
        visibility = dict(updated.get("visibility") or {})
        key = tube_token or group_id
        if key:
            visibility[key] = visible_piece_ids
            updated = folioRepository.edit(folio_id, {"visibility": visibility, "updated_at": _now()})

    share_meta: Dict[str, Any] = {}
    if tube_token:
        share_path = f"/pos/tube/{tube_token}"
        base_url = _resolve_client_base_url(client_origin)
        absolute = f"{base_url}{share_path}" if base_url else share_path
        wa_text = f"Te compartieron piezas para cotizar en Eassymo: {absolute}"
        share_meta = _build_share_urls(share_path, wa_text, client_origin=client_origin)
        share_meta["tube_token"] = tube_token
    elif eassymo and group_id:
        share_meta = {"group_id": group_id, "eassymo": True}

    notification = None
    if eassymo and group_id:
        from app.repositories import GroupRepository as groupRepository
        from app.factories import NotificationsCreator

        group_doc = groupRepository.find_by_id(group_id)
        if group_doc:
            buyer_uid = _resolve_buyer_uid_for_group(group_doc)
            if buyer_uid:
                inviter_name = (doc.get("customer") or {}).get("name") or "Un cliente"
                piece_count = len(visible_piece_ids or [])
                navigate_to_url = f"/pos/mostrador-invite/{folio_id}"
                notif = NotificationsCreator.create_mostrador_shop_invited_notification(
                    inviter_name=inviter_name,
                    piece_count=piece_count,
                    owner=buyer_uid,
                    owner_group=str(group_id),
                    navigate_to_url=navigate_to_url,
                    meta_data={
                        "folioId": folio_id,
                        "groupId": str(group_id),
                        "visiblePieceIds": visible_piece_ids or [],
                    },
                )
                notif_dict = notif.model_dump()
                if hasattr(notif_dict.get("type"), "value"):
                    notif_dict["type"] = notif_dict["type"].value
                notification = notif_dict

    return _dispatch_notifications({
        "folio": _hydrate(updated),
        **share_meta,
        "notification": notification,
    })


def _group_name(group_id: Optional[str]) -> str:
    info = _group_public_info(group_id)
    return info.get("name") or "La tienda"


def _group_public_info(group_id: Optional[str]) -> Optional[dict]:
    if not group_id:
        return None
    try:
        from app.repositories import GroupRepository as groupRepository
        doc = groupRepository.find_by_id(group_id)
        if not doc:
            return None
        logo = (
            doc.get("logo_url")
            or doc.get("logoUrl")
            or doc.get("profileImage")
            or doc.get("photo")
        )
        phone = doc.get("phone") or doc.get("whatsAppNumber")
        return {
            "name": doc.get("name"),
            "logo_url": str(logo) if logo else None,
            "address": doc.get("address"),
            "phone": phone,
            "whatsapp": doc.get("whatsAppNumber") or phone,
        }
    except Exception:
        return None


def _resolve_client_base_url(client_origin: Optional[str] = None) -> str:
    import os
    from urllib.parse import urlparse

    env_base = (os.getenv("CLIENT_BASE_URL") or "").rstrip("/")
    if env_base:
        return env_base
    origin = (client_origin or "").strip().rstrip("/")
    if origin and origin.startswith(("http://", "https://")):
        return origin
    if origin:
        parsed = urlparse(origin if "://" in origin else f"https://{origin}")
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    return ""


def _client_origin_from_request(request) -> Optional[str]:
    if request is None:
        return None
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    origin = headers.get("origin")
    if origin:
        return origin.rstrip("/")
    referer = headers.get("referer")
    if referer:
        from urllib.parse import urlparse
        parsed = urlparse(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return None


def _build_share_urls(
    share_path: str,
    wa_text: str,
    whatsapp_phone: Optional[str] = None,
    *,
    client_origin: Optional[str] = None,
) -> dict:
    from urllib.parse import quote

    base_url = _resolve_client_base_url(client_origin)
    share_url = f"{base_url}{share_path}" if base_url else share_path
    whatsapp_url = None
    if whatsapp_phone:
        digits = "".join(ch for ch in str(whatsapp_phone) if ch.isdigit())
        if digits:
            whatsapp_url = f"https://wa.me/{digits}?text={quote(wa_text)}"
    return {
        "share_path": share_path,
        "share_url": share_url,
        "whatsapp_url": whatsapp_url,
    }


def _append_activity_log(
    folio_id: str,
    entry_type: str,
    message: str,
    *,
    piece_id: Optional[str] = None,
    shop_name: Optional[str] = None,
    notify_guest: bool = True,
    now: Optional[datetime] = None,
    **extra: Any,
) -> None:
    """Append an activity entry. Seller audit entries pass notify_guest=False so the
    guest buyer's feed never turns them into notifications."""
    stamp = now or _now()
    entry = {
        "id": uuid4().hex,
        "type": entry_type,
        "message": message,
        "piece_id": piece_id,
        "shop_name": shop_name,
        "created_at": stamp,
        "migrated": not notify_guest,
    }
    clash = sorted(set(extra) & set(entry))
    if clash:
        raise ValueError(f"extra fields collide with entry keys: {', '.join(clash)}")
    entry.update(extra)
    folioRepository.push_activity_log(folio_id, entry, stamp)


def _migrate_guest_notifications(folio_id: str, uid: str, group_id: str) -> List[dict]:
    """Build notification descriptors for unmigrated activity_log entries."""
    from app.factories import NotificationsCreator

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        return []
    notifications: List[dict] = []
    migrated_ids: List[str] = []
    for entry in (doc.get("activity_log") or []):
        if entry.get("migrated"):
            continue
        entry_id = entry.get("id")
        if not entry_id:
            continue
        notif = NotificationsCreator.create_mostrador_option_added_notification(
            message=entry.get("message") or "Nueva actividad en tu lista de mostrador",
            owner=uid,
            owner_group=group_id,
            navigate_to_url="/folio",
            meta_data={"folioId": folio_id, "pieceId": entry.get("piece_id")},
        )
        nd = notif.model_dump()
        if hasattr(nd.get("type"), "value"):
            nd["type"] = nd["type"].value
        notifications.append(nd)
        migrated_ids.append(entry_id)
    if migrated_ids:
        folioRepository.mark_activity_entries_migrated(folio_id, migrated_ids, _now())
    return notifications


# Group types mirror eassymo-2.0-client TypeOfGroup: BUYER=1, SELLER=2
_GROUP_TYPE_BUYER = 1
_GROUP_TYPE_SELLER = 2


def _resolve_user_group_by_type(user_doc: dict, group_type: int) -> Optional[dict]:
    from app.repositories import GroupRepository as groupRepository
    for gid in (user_doc.get("groups") or []):
        try:
            g = groupRepository.find_by_id(str(gid))
        except Exception:
            g = None
        if g and int(g.get("type") or -1) == int(group_type):
            return g
    return None


def _guest_provision_email(uid: str) -> str:
    """Synthetic email for phone-only guest signups (must pass EmailStr validation)."""
    local = "".join(c for c in (uid or "user") if c.isalnum()).lower() or "user"
    return f"{local}@guest.eassymo.mx"


def _ensure_platform_user(
    uid: str,
    name: Optional[str],
    phone: Optional[str],
) -> dict:
    """Ensure Mongo user exists (upsert). Group creation is deferred to shop-creator-v3."""
    from app.services import UserService as userService
    from app.schemas.Users import UserSchema
    from app.repositories import UserRepository as userRepository

    userService.create_user(UserSchema(
        uid=uid,
        name=name or "",
        phone=phone or "",
        email=_guest_provision_email(uid),
    ))
    return userRepository.find_one({"uid": uid}) or {}


def _resolve_existing_group_id(uid: str, group_type: int) -> Optional[str]:
    from app.repositories import UserRepository as userRepository
    fresh_user = userRepository.find_one({"uid": uid}) or {}
    existing = _resolve_user_group_by_type(fresh_user, group_type)
    if existing:
        return str(existing["_id"])
    return None


def _claim_user(uid: str) -> Optional[dict]:
    """User doc for a claim response, made JSON-safe (datetimes, ObjectIds)."""
    from app.services import UserService as userService
    from app.utils import TypeUtilities as typeUtilities
    user = userService.get_user_with_groups(uid)
    return typeUtilities.parse_json(user) if user is not None else None


def _link_folio_to_customer(
    folio_id: str,
    doc: dict,
    uid: str,
    name: Optional[str],
    phone: Optional[str],
    group_id: str,
    *,
    include_siblings: bool = True,
) -> dict:
    """Full buyer folio assignment: customer record, orders, sync, materialize, notifications."""
    customer = {
        "type": "eassymo",
        "name": name,
        "phone": phone,
        "user_uid": uid,
        "group_id": group_id,
    }
    updated = folioRepository.edit(folio_id, {"customer": customer, "updated_at": _now()})
    _propagate_customer_to_orders(doc.get("order_ids") or [], customer)
    sync_assigned_folio(folio_id)
    _ensure_mostrador_orders_materialized(folio_id)
    notifications = _migrate_guest_notifications(folio_id, uid, group_id)
    refreshed = folioRepository.find_by_id(folio_id)
    if include_siblings:
        for sibling in _other_sibling_docs(doc):
            if _is_assigned_to_buyer(sibling):
                continue
            _link_folio_to_customer(
                str(sibling.get("_id")),
                sibling,
                uid,
                name,
                phone,
                group_id,
                include_siblings=False,
            )
    return _dispatch_notifications({
        "folio": _hydrate(refreshed or updated),
        "group_id": group_id,
        "needs_group": False,
        "user": _claim_user(uid),
        "notifications": notifications,
    })


def finish_claim(
    folio_id: str,
    uid: str,
    group_id: str,
    account_kind: str,
) -> dict:
    """Complete folio claim after shop-creator-v3 creates the group."""
    if not uid:
        raise HTTPException(status_code=400, detail="uid is required")
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")

    _require_not_claimed_by_other(doc, uid, group_id, allow_guest_reassign=True)

    from app.repositories import UserRepository as userRepository
    user_doc = userRepository.find_one({"uid": uid}) or {}
    name = user_doc.get("name")
    phone = user_doc.get("phone")

    if account_kind == "buyer":
        return _link_folio_to_customer(folio_id, doc, uid, name, phone, group_id)

    notifications = _migrate_guest_notifications(folio_id, uid, group_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _dispatch_notifications({
        "folio": _hydrate(refreshed or doc),
        "group_id": group_id,
        "needs_group": False,
        "user": _claim_user(uid),
        "notifications": notifications,
    })


def share(
    folio_id: str,
    customer: Optional[dict],
    channel: str = "whatsapp",
    whatsapp_phone: Optional[str] = None,
    *,
    client_origin: Optional[str] = None,
    share_prices: Optional[bool] = None,
    share_codes: Optional[bool] = None,
) -> dict:
    """
    Mark a folio as shared with the customer. Persists customer info, ensures a share_token,
    and returns share links + an in-app notification descriptor (dispatched client-side,
    matching the app's existing notification pattern) when the customer is an existing user.
    """
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")

    share_token = doc.get("share_token") or uuid4().hex
    patch: Dict[str, Any] = {
        "share_token": share_token,
        "status": (
            doc["status"]
            if str(doc.get("status") or "") in _SETTLED_STATUSES
            else FolioStatus.SHARED.value
        ),
        "updated_at": _now(),
        **_visibility_patch(doc, share_prices, share_codes),
    }
    existing_customer = doc.get("customer") or {}
    existing_group_id = existing_customer.get("group_id")
    if customer and not existing_group_id:
        patch["customer"] = customer
    elif customer and existing_group_id:
        # Re-share link for end customer without breaking buyer business assignment.
        patch["customer"] = existing_customer

    updated = folioRepository.edit(folio_id, patch)
    if patch.get("customer") and not existing_group_id:
        _copy_customer_to_open_siblings(doc, patch["customer"])

    share_path = f"/folio/{share_token}"
    base_url = _resolve_client_base_url(client_origin)
    share_url = f"{base_url}{share_path}" if base_url else share_path

    store_name = _group_name(doc.get("origin_group_id"))
    wa_text = f"{store_name} te compartió tu cotización en Eassymo: {share_url}"
    whatsapp_url = None
    phone = (
        whatsapp_phone
        or (customer or {}).get("phone")
        or existing_customer.get("phone")
    )
    if phone:
        digits = "".join(ch for ch in str(phone) if ch.isdigit())
        from urllib.parse import quote
        whatsapp_url = f"https://wa.me/{digits}?text={quote(wa_text)}"

    notification = None
    cust = customer or existing_customer or {}
    if cust.get("type") == "eassymo" and cust.get("user_uid") and cust.get("group_id"):
        from app.factories import NotificationsCreator
        notif = NotificationsCreator.create_mostrador_folio_shared_notification(
            store_name=store_name,
            owner=cust["user_uid"],
            owner_group=cust["group_id"],
            navigate_to_url=share_path,
            meta_data={"folioId": folio_id, "shareToken": share_token},
        )
        notif_dict = notif.model_dump()
        if hasattr(notif_dict.get("type"), "value"):
            notif_dict["type"] = notif_dict["type"].value
        notification = notif_dict

    return _dispatch_notifications({
        "folio": _hydrate(updated),
        "share_token": share_token,
        "share_path": share_path,
        "share_url": share_url,
        "whatsapp_url": whatsapp_url,
        "notification": notification,
    })


def _validated_delivery(delivery: dict) -> dict:
    """Validate delivery input and return the order fields it sets (mode, address, contact, pickup time)."""
    mode = delivery.get("mode") or "tienda"
    address = delivery.get("address")
    contact = delivery.get("contact")
    pickup_at = delivery.get("pickup_at")
    if mode == "domicilio":
        if not address or not (address.get("address") or "").strip():
            raise HTTPException(status_code=400, detail="delivery_address is required for domicilio")
        contact_name = (contact or {}).get("name") or ""
        contact_phone = (contact or {}).get("phone") or ""
        if not str(contact_name).strip() or not str(contact_phone).strip():
            raise HTTPException(status_code=400, detail="delivery_contact is required for domicilio")
    fields: Dict[str, Any] = {"delivery_mode": mode}
    if mode == "domicilio":
        fields["delivery_address"] = address
        fields["delivery_contact"] = contact
    if mode == "pickup" and pickup_at:
        try:
            parsed = datetime.fromisoformat(str(pickup_at).replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="pickup_at must be ISO 8601")
        if parsed.tzinfo is None:
            raise HTTPException(status_code=400, detail="pickup_at must be ISO 8601")
        fields["pickup_at"] = parsed.astimezone(ZoneInfo('UTC'))
    return fields


def _build_piece_order(options: List[dict], option_index: int, delivery_fields: dict) -> dict:
    """The embedded order dict for one chosen option, normalized through MostradorPieceOrder."""
    from app.schemas.MostradorFolio import MostradorPieceOrder
    chosen = options[option_index]
    order = {
        "option_index": option_index,
        "shop_id": chosen.get("source_shop_id"),
        "shop_name": chosen.get("source_shop_name"),
        "status": "ordenada",
        "ordered_at": _now(),
        "order_doc_id": None,
        **delivery_fields,
    }
    return MostradorPieceOrder(**order).model_dump()


def order_pieces(
    folio_id: str,
    caller_uid: str,
    *,
    attempt_id: str,
    picks: List[dict],
    delivery: dict,
    customer_name: Optional[str],
) -> dict:
    """Seller orders one chosen option per piece in a single atomic write.

    attempt_id makes a retry safe: an attempt that already landed returns the folio
    without writing again.
    """
    from app.dependencies.group_auth import assert_group_membership
    from app.services.WhatsappClarificationService import (
        car_identity_line,
        car_identity_missing,
    )

    attempt_id = (attempt_id or "").strip()
    if not attempt_id:
        raise HTTPException(status_code=400, detail="attempt_id is required")
    if not picks:
        raise HTTPException(status_code=400, detail="picks are required")

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    assert_group_membership(caller_uid, str(doc.get("origin_group_id") or ""))
    if attempt_id in (doc.get("order_attempts") or []):
        return _hydrate(doc)

    _require_seller_folio_editable(doc)

    missing = car_identity_missing(doc)
    if missing:
        raise HTTPException(status_code=409, detail=car_identity_line(missing, verb="ordenar"))

    pieces = {p.get("piece_id"): p for p in (doc.get("pieces") or [])}

    def piece_name(piece: dict) -> str:
        return (piece.get("name") or piece.get("tipoParteDescripcion") or "").strip()

    reordered_ids = {piece_id for piece_id, piece in pieces.items() if _canceled_piece_reordered(folio_id, piece)}
    picked_ids = {pick.get("piece_id") for pick in picks}
    for piece in pieces.values():
        if _has_live_order(piece) or piece.get("piece_id") in reordered_ids \
                or piece.get("status") in _DISCARDED_PIECE_STATUSES:
            continue
        if piece.get("piece_id") not in picked_ids:
            raise HTTPException(status_code=400, detail=f"Elige la marca de {piece_name(piece)}.")

    chosen_options: Dict[str, dict] = {}
    for pick in picks:
        piece_id = pick.get("piece_id")
        piece = pieces.get(piece_id)
        if piece is None:
            raise HTTPException(status_code=400, detail="Piece not found")
        if _has_live_order(piece) or piece_id in reordered_ids:
            raise HTTPException(status_code=409, detail=f"{piece_name(piece)} ya se ordenó. Revisa el pedido.")
        options = piece.get("options") or []
        index = pick.get("option_index")
        if not isinstance(index, int) or index < 0 or index >= len(options):
            raise HTTPException(status_code=400, detail="Invalid option_index")
        if not _option_is_ready(options[index]):
            raise HTTPException(status_code=400, detail="Esa opción no tiene marca y precio.")
        chosen_options[piece_id] = options[index]

    delivery_fields = _validated_delivery(delivery or {})
    orders = {
        pick["piece_id"]: _build_piece_order(pieces[pick["piece_id"]]["options"], pick["option_index"], delivery_fields)
        for pick in picks
    }

    typed_name = " ".join((customer_name or "").split())
    if len(typed_name) > 80:
        raise HTTPException(status_code=400, detail="El nombre es demasiado largo")
    stored_customer = doc.get("customer") or {}
    customer_to_write = (
        {**stored_customer, "name": typed_name} if typed_name and not stored_customer.get("name") else None
    )
    now = _now()
    updated = folioRepository.set_piece_orders(
        folio_id,
        orders,
        expected_updated_at=doc.get("updated_at"),
        attempt_id=attempt_id,
        customer=customer_to_write,
        now=now,
    )
    if not updated:
        reloaded = folioRepository.find_by_id(folio_id)
        if reloaded and attempt_id in (reloaded.get("order_attempts") or []):
            return _hydrate(reloaded)
        raise HTTPException(status_code=409, detail="La cotización cambió. Vuelve a intentarlo.")

    sync_assigned_folio(folio_id)
    if any(not option.get("captured_by_buyer") for option in chosen_options.values()):
        _ensure_mostrador_orders_materialized(folio_id)
        sync_assigned_folio(folio_id)
    _append_activity_log(
        folio_id,
        "order_batch",
        "Pedido confirmado en mostrador",
        notify_guest=False,
        now=now,
        attempt_id=attempt_id,
        piece_ids=list(orders),
        delivery_mode=delivery_fields["delivery_mode"],
        by=caller_uid,
    )
    return _hydrate(folioRepository.find_by_id(folio_id))


def order_piece(
    folio_id: str,
    piece_id: str,
    option_index: int,
    delivery_mode: str = "tienda",
    delivery_address: Optional[dict] = None,
    delivery_contact: Optional[dict] = None,
    pickup_at: Optional[str] = None,
    *,
    allow_when_assigned: bool = False,
) -> dict:
    """Buyer/seller orders a piece by choosing one of its options (embedded order)."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if not allow_when_assigned:
        _require_seller_folio_editable(doc)
    target = next((p for p in (doc.get("pieces") or []) if p.get("piece_id") == piece_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Piece not found")
    if _canceled_piece_reordered(folio_id, target):
        name = (target.get("name") or target.get("tipoParteDescripcion") or "").strip()
        raise HTTPException(status_code=409, detail=f"{name} ya se ordenó. Revisa el pedido.")
    options = target.get("options") or []
    if option_index < 0 or option_index >= len(options):
        raise HTTPException(status_code=400, detail="Invalid option_index")
    chosen = options[option_index]
    if not _option_is_ready(chosen):
        raise HTTPException(status_code=400, detail="Option is not orderable (missing brand/price)")

    extras = _validated_delivery(
        {
            "mode": delivery_mode,
            "address": delivery_address,
            "contact": delivery_contact,
            "pickup_at": pickup_at,
        }
    )
    order = _build_piece_order(options, option_index, extras)
    from app.schemas.MostradorFolio import MostradorPieceOrder
    normalized = MostradorPieceOrder(**order).model_dump()
    updated = folioRepository.set_piece_order(folio_id, piece_id, normalized, _now())
    sync_assigned_folio(folio_id)
    if not chosen.get("captured_by_buyer"):
        _ensure_mostrador_orders_materialized(folio_id)
        sync_assigned_folio(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed)


def unorder_piece(
    folio_id: str,
    piece_id: str,
    *,
    allow_when_assigned: bool = False,
) -> dict:
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if not allow_when_assigned:
        _require_seller_folio_editable(doc)
    piece = next((p for p in doc.get("pieces") or [] if p.get("piece_id") == piece_id), None)
    if ((piece or {}).get("order") or {}).get("status") == "entregada":
        raise HTTPException(status_code=400, detail="Order already delivered")
    updated = folioRepository.set_piece_order(folio_id, piece_id, None, _now())
    if not updated:
        raise HTTPException(status_code=404, detail="Piece not found")
    sync_assigned_folio(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed)


def _resolve_taller_group_for_user(user_doc: dict) -> Optional[dict]:
    """Return the user's first buyer taller group (type=1), if any."""
    return _resolve_user_group_by_type(user_doc, _GROUP_TYPE_BUYER)


def link_existing_customer(folio_id: str, phone: str) -> dict:
    """Seller links an existing Eassymo customer by phone; attaches their taller group."""
    from app.repositories import UserRepository as userRepository
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if not phone:
        raise HTTPException(status_code=400, detail="phone is required")

    user = userRepository.find_by_phone(phone)
    if not user:
        raise HTTPException(status_code=404, detail="No Eassymo customer found with that phone")

    taller = _resolve_taller_group_for_user(user)
    customer = {
        "type": "eassymo",
        "name": user.get("name"),
        "phone": phone,
        "user_uid": user.get("uid"),
        "group_id": str(taller["_id"]) if taller else None,
    }
    updated = folioRepository.edit(folio_id, {"customer": customer, "updated_at": _now()})
    _propagate_customer_to_orders(doc.get("order_ids") or [], customer)
    sync_assigned_folio(folio_id)
    _ensure_mostrador_orders_materialized(folio_id)
    refreshed = folioRepository.find_by_id(folio_id)
    return _hydrate(refreshed or updated)


def claim_account(
    folio_id: str,
    uid: str,
    name: Optional[str],
    phone: Optional[str],
    group_name: Optional[str],
) -> dict:
    """
    Provision a real Eassymo buyer (taller) for a folio and reassign folio data.
    Firebase user is created client-side (OTP).
    When the user has no buyer group yet, defers group creation to shop-creator-v3.
    """
    if not uid:
        raise HTTPException(status_code=400, detail="uid is required to create an account")

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")

    _ensure_platform_user(uid, name, phone)
    group_id = _resolve_existing_group_id(uid, _GROUP_TYPE_BUYER)
    _require_not_claimed_by_other(doc, uid, group_id, allow_guest_reassign=True)

    if group_id:
        return _link_folio_to_customer(
            folio_id, doc, uid, name or group_name, phone, group_id
        )

    customer = {
        "type": "eassymo",
        "name": name or group_name,
        "phone": phone,
        "user_uid": uid,
        "group_id": None,
    }
    updated = folioRepository.edit(folio_id, {"customer": customer, "updated_at": _now()})
    refreshed = folioRepository.find_by_id(folio_id)
    return {
        "folio": _hydrate(refreshed or updated),
        "group_id": None,
        "needs_group": True,
        "user": _claim_user(uid),
        "notifications": [],
    }


def create_taller_account(
    folio_id: str,
    uid: str,
    name: Optional[str],
    phone: Optional[str],
    group_name: Optional[str],
) -> dict:
    """
    Create a seller shop account without reassigning the guest folio.
    When the user has no seller group yet, defers group creation to shop-creator-v3.
    """
    if not uid:
        raise HTTPException(status_code=400, detail="uid is required to create an account")

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")

    _ensure_platform_user(uid, name, phone)
    group_id = _resolve_existing_group_id(uid, _GROUP_TYPE_SELLER)
    _require_not_claimed_by_other(doc, uid, group_id, allow_guest_reassign=True)

    if group_id:
        notifications = _migrate_guest_notifications(folio_id, uid, group_id)
        refreshed = folioRepository.find_by_id(folio_id)
        return _dispatch_notifications({
            "folio": _hydrate(refreshed or doc),
            "group_id": group_id,
            "needs_group": False,
            "user": _claim_user(uid),
            "notifications": notifications,
        })

    refreshed = folioRepository.find_by_id(folio_id)
    return {
        "folio": _hydrate(refreshed or doc),
        "group_id": None,
        "needs_group": True,
        "user": _claim_user(uid),
        "notifications": [],
    }


def _piece_display_name(piece: dict) -> str:
    return (
        piece.get("tipoParteDescripcion")
        or piece.get("name")
        or "Pieza"
    )


def _folio_part_payload(piece: dict, unit: Optional[str] = None) -> dict:
    u = unit or piece.get("unitOfMeasure") or "Pieza"
    return {
        "tipoParteId": piece.get("tipoParteId"),
        "tipoParteDescripcion": _piece_display_name(piece),
        "categoriaId": piece.get("categoriaId"),
        "subCategoriaId": piece.get("subCategoriaId"),
        "quantity": piece.get("qty", 1),
        "unitOfMeasure": u,
        "position": piece.get("position"),
        "comments": piece.get("comments"),
    }


def _seller_group_for_piece(folio: dict, piece: dict) -> Optional[str]:
    order_info = piece.get("order") or {}
    options = piece.get("options") or []
    option_index = order_info.get("option_index")
    if option_index is not None and 0 <= option_index < len(options):
        sid = options[option_index].get("source_shop_id")
        if sid:
            return str(sid)
    for opt in options:
        if opt.get("ready") and opt.get("source_shop_id"):
            return str(opt["source_shop_id"])
    origin = folio.get("origin_group_id")
    return str(origin) if origin else None


def _resolve_buyer_uid_for_group(group: dict) -> Optional[str]:
    owner = group.get("owner")
    if owner:
        return str(owner)
    users = group.get("users") or []
    return str(users[0]) if users else None


_DISCARDED_PIECE_STATUSES = {"agotada", "no_manejo"}


def _materializable_pieces(folio: dict) -> List[dict]:
    pieces = folio.get("pieces") or []
    return [p for p in pieces if p.get("piece_id") and p.get("status") not in _DISCARDED_PIECE_STATUSES]


def _assignment_context(doc: dict) -> Optional[tuple]:
    customer = doc.get("customer") or {}
    group_id = customer.get("group_id")
    buyer_uid = customer.get("user_uid")
    if not group_id or not buyer_uid:
        return None
    return str(group_id), str(buyer_uid)


def _is_claimed(doc: dict) -> bool:
    """Folio has an owner (customer uid/group) or was materialized to part requests."""
    customer = doc.get("customer") or {}
    if customer.get("user_uid"):
        return True
    if customer.get("group_id"):
        return True
    return bool(doc.get("part_request_ids"))


def _require_not_claimed_by_other(
    doc: dict,
    uid: str,
    group_id: Optional[str] = None,
    *,
    allow_guest_reassign: bool = False,
) -> None:
    """Raise 409 when the folio is already owned by a different user/group."""
    if not _is_claimed(doc):
        return
    customer = doc.get("customer") or {}
    is_guest = isinstance(customer, dict) and customer.get("type") == "guest"
    if (
        allow_guest_reassign
        and is_guest
        and not customer.get("group_id")
        and not doc.get("part_request_ids")
    ):
        return
    existing_uid = None if is_guest else (customer.get("user_uid") if isinstance(customer, dict) else None)
    existing_group_id = customer.get("group_id") if isinstance(customer, dict) else None
    if existing_uid and str(existing_uid) == str(uid):
        return
    if existing_group_id and (
        (group_id and str(existing_group_id) == str(group_id))
        or _caller_belongs_to_group(str(uid), str(existing_group_id))
    ):
        return
    raise HTTPException(status_code=409, detail="Este folio ya fue reclamado.")


def _is_assigned_to_buyer(doc: dict) -> bool:
    customer = doc.get("customer") or {}
    if customer.get("group_id"):
        return True
    return bool(doc.get("part_request_ids"))


def _other_sibling_docs(doc: dict) -> List[dict]:
    sibling_uid = str(doc.get("sibling_uid") or "").strip()
    if not sibling_uid:
        return []
    current_id = str(doc.get("_id"))
    return [
        sibling
        for sibling in folioRepository.find_by_sibling_uid(sibling_uid)
        if str(sibling.get("_id")) != current_id
    ]


def _assign_same_client_to_siblings(
    doc: dict,
    group_id: str,
    with_options: bool,
    customer: dict,
) -> None:
    """One buyer assignment covers every sibling vehicle that is still open."""
    for sibling in _other_sibling_docs(doc):
        sibling_id = str(sibling.get("_id"))
        sibling_group = str((sibling.get("customer") or {}).get("group_id") or "")
        if sibling_group and sibling_group != str(group_id):
            continue
        if sibling_group == str(group_id) and _is_assigned_to_buyer(sibling):
            continue
        try:
            assign_to_group(
                sibling_id,
                group_id,
                with_options,
                include_siblings=False,
            )
        except HTTPException:
            if not _is_assigned_to_buyer(sibling):
                folioRepository.edit(
                    sibling_id,
                    {"customer": customer, "updated_at": _now()},
                )


def _copy_customer_to_open_siblings(doc: dict, customer: dict) -> None:
    """Guest or display client on one sibling draft is the client for the whole set."""
    if not customer:
        return
    now = _now()
    for sibling in _other_sibling_docs(doc):
        if _is_assigned_to_buyer(sibling):
            continue
        folioRepository.edit(
            str(sibling.get("_id")),
            {"customer": customer, "updated_at": now},
        )


def _require_seller_folio_editable(doc: dict) -> None:
    if _is_assigned_to_buyer(doc):
        raise HTTPException(
            status_code=403,
            detail="Este folio ya fue asignado a un comprador y ya no puede editarse desde mostrador",
        )


_SENT_STATUSES = {"shared", "confirmed", "closed"}
_SETTLED_STATUSES = {"confirmed", "closed"}
_VEHICLE_KEYS = ("year", "maker", "model", "version", "engine")


def _quote_sent(doc: dict) -> bool:
    """The customer can already see this quote."""
    customer = doc.get("customer") or {}
    return bool(
        doc.get("customer_ready") is True
        or str(doc.get("status") or "") in _SENT_STATUSES
        or customer.get("group_id")
        or customer.get("user_uid")
    )


def _seller_origin(doc: dict) -> str:
    return str(doc.get("origin_group_id") or "")


def _refuse_selling_store(doc: dict, uid: Optional[str]) -> None:
    """The store that made the quote never claims it as its own customer."""
    from app.dependencies.group_auth import user_belongs_to_group

    origin = _seller_origin(doc)
    if origin and uid and user_belongs_to_group(uid, origin):
        raise HTTPException(status_code=409, detail="Esta cotización es de tu tienda.")


_SENT_FIXED_FIELDS = ("status", "customer", "part_request_ids")


def _comparable(value: Any) -> Any:
    """A field as the sent lock compares it: None, "", [] and {} all mean "not set"."""
    if isinstance(value, dict):
        kept = {key: _comparable(item) for key, item in value.items()}
        value = {key: item for key, item in kept.items() if item is not None}
    if value is None or value == "" or value == [] or value == {}:
        return None
    return value


def _reject_sent_field_changes(doc: dict, patch: Dict[str, Any]) -> None:
    """After sending, update() keeps who the quote is for, its status and its part requests.

    The flows that set them after sending (share, send_to_customer, the claims and
    assign_to_group) write through the repository, not through update().
    """
    if not _quote_sent(doc):
        return
    for key in _SENT_FIXED_FIELDS:
        if key in patch and _comparable(patch[key]) != _comparable(doc.get(key)):
            raise HTTPException(
                status_code=403,
                detail="Ya se envió al cliente: no se puede cambiar el cliente ni el estado.",
            )


def _seller_visible_options(piece: dict, origin: str) -> List[dict]:
    """The options the seller screen shows: the origin store's own (see _scope_options_for_shop)."""
    return [o for o in (piece.get("options") or []) if _option_of_shop(o, origin)]


def _option_key(option: dict) -> tuple:
    return tuple(
        str(option.get(field) or "").strip().lower()
        for field in ("source_shop_id", "brand", "code")
    )


def _merge_hidden_options(doc: dict, pieces: List[dict]) -> List[dict]:
    """The seller screen never receives other shops' or untagged options; keep them on save."""
    origin = _seller_origin(doc)
    stored = {p.get("piece_id"): p for p in (doc.get("pieces") or []) if p.get("piece_id")}
    merged = []
    for piece in pieces:
        old = stored.get(piece.get("piece_id")) if isinstance(piece, dict) else None
        if old is None:
            merged.append(piece)
            continue
        old_options = old.get("options") or []
        incoming = piece.get("options") or []
        if _has_live_order(old):
            # order.option_index points into the stored list: keep it exactly, unless the
            # seller changed what they see, which the ordered-piece check then refuses.
            if _options_unchanged(
                [o for o in old_options if _option_of_shop(o, origin)],
                [o for o in incoming if isinstance(o, dict) and _option_of_shop(o, origin)],
            ):
                piece = {**piece, "options": copy.deepcopy(old_options)}
            merged.append(piece)
            continue
        present = {_option_key(o) for o in incoming if isinstance(o, dict)}
        hidden = [
            copy.deepcopy(o)
            for o in old_options
            if not _option_of_shop(o, origin) and _option_key(o) not in present
        ]
        merged.append({**piece, "options": [*incoming, *hidden]} if hidden else piece)
    return merged


def _piece_priced(piece: dict, origin: Optional[str] = None) -> bool:
    """A seller-visible option with a brand and a price (or a hidden price), or an order."""
    if piece.get("order"):
        return True
    options = piece.get("options") or []
    if origin is not None:
        options = _seller_visible_options(piece, origin)
    for option in options:
        if not str(option.get("brand") or "").strip():
            continue
        if option.get("price_hidden") is True or option.get("price") is not None:
            return True
    return False


def _vehicle_signature(vehicle: Any) -> tuple:
    if vehicle is not None and not isinstance(vehicle, dict):
        vehicle = vehicle.model_dump()
    vehicle = vehicle or {}
    return tuple(str(vehicle.get(key) or "").strip() for key in _VEHICLE_KEYS)


def _normalized_piece(piece: dict) -> dict:
    """The piece as update_pieces stores it, so schema defaults never look like a change."""
    from pydantic import ValidationError
    from app.schemas.MostradorFolio import MostradorPiece

    try:
        return MostradorPiece(**piece).model_dump(mode="json")
    except ValidationError:
        return piece


def _seller_view(piece: dict, origin: str) -> dict:
    return {**piece, "options": _seller_visible_options(piece, origin)}


# Tags the options routes compute themselves: a re-sent option that differs only there is the same.
_ROUTE_OPTION_TAGS = ("source_shop_name", "ready")


def _seen_options(piece: dict, origin: str) -> List[dict]:
    return [
        {key: value for key, value in option.items() if key not in _ROUTE_OPTION_TAGS}
        for option in _seller_visible_options(_normalized_piece(piece), origin)
    ]


def _reject_sent_option_changes(doc: dict, old: dict, new: dict) -> None:
    """The options routes follow update_pieces: once sent, a priced piece keeps what the seller sees."""
    origin = _seller_origin(doc)
    if not _quote_sent(doc) or not _piece_priced(old, origin):
        return
    if _seen_options(old, origin) != _seen_options(new, origin):
        raise HTTPException(
            status_code=403,
            detail="Ya se envió al cliente: no se puede cambiar lo que ya vio.",
        )


def _reject_sent_quote_changes(
    doc: dict,
    *,
    pieces: Optional[List[dict]] = None,
    vehicle: Optional[dict] = None,
) -> None:
    """After sending, the car and every priced piece are fixed; unpriced pieces stay editable."""
    if not _quote_sent(doc):
        return
    if vehicle is not None and _vehicle_signature(vehicle) != _vehicle_signature(doc.get("vehicle")):
        raise HTTPException(
            status_code=403, detail="Ya se envió al cliente: no se puede cambiar el auto."
        )
    if pieces is None:
        return
    from app.schemas.MostradorFolio import MostradorPiece

    # A malformed piece raises the schema error update_pieces would raise anyway.
    validated = [MostradorPiece(**p).model_dump(mode="json") for p in pieces]
    origin = _seller_origin(doc)
    stored = {p.get("piece_id"): p for p in (doc.get("pieces") or [])}
    incoming = {p["piece_id"]: p for p in validated}
    if len(incoming) != len(validated) or set(incoming) - set(stored):
        raise HTTPException(
            status_code=403, detail="Ya se envió al cliente: no se pueden agregar piezas."
        )
    seen = HTTPException(
        status_code=403,
        detail="Ya se envió al cliente: no se puede cambiar lo que ya vio.",
    )
    if set(stored) - set(incoming):
        raise seen
    for piece_id, old in stored.items():
        if _piece_priced(old, origin):
            if _seller_view(_normalized_piece(old), origin) != _seller_view(
                incoming[piece_id], origin
            ):
                raise seen


def _require_seller_edit_allowed(doc: dict) -> None:
    """The seller's edit path: only a quote sent to the network is fully read-only."""
    if doc.get("part_request_ids"):
        raise HTTPException(
            status_code=403,
            detail="Este folio ya fue asignado a un comprador y ya no puede editarse desde mostrador",
        )


def _has_live_order(piece: dict) -> bool:
    """The piece has an order that was not canceled; a canceled piece is back at its pre-order stage."""
    order = piece.get("order")
    return bool(order) and order.get("status") != "cancelada"


def _canceled_piece_reordered(folio_id: str, piece: dict) -> bool:
    """A canceled piece the buyer picked again through the generic selection: a live order hangs from one of its
    projected offers, though the embed still reads «cancelada»."""
    if (piece.get("order") or {}).get("status") != "cancelada":
        return False
    from app.repositories import OfferRepository as offerRepository
    from app.repositories import OrderRepository as orderRepository
    from app.schemas.Order import live_order_for_offer_query

    projected = offerRepository.find(
        {"origin": "mostrador", "mostrador_folio_id": folio_id, "mostrador_piece_id": piece.get("piece_id")},
        {"_id": 1},
    )
    return any(orderRepository.find_one(live_order_for_offer_query(str(offer["_id"]))) for offer in projected)


def _live_order_info(piece: Optional[dict]) -> dict:
    """The piece's order embed, or {} when it has none or it was canceled (the buyer projection ignores it)."""
    return (piece or {}).get("order") or {} if _has_live_order(piece or {}) else {}


def _has_ordered_pieces(doc: dict) -> bool:
    return any(_has_live_order(p) for p in (doc.get("pieces") or []))


def _reject_new_pieces_when_ordered(doc: dict, pieces: List[dict]) -> None:
    if not _has_ordered_pieces(doc):
        return
    old_ids = {p.get("piece_id") for p in (doc.get("pieces") or []) if p.get("piece_id")}
    new_ids = {p.get("piece_id") for p in pieces if p.get("piece_id")}
    if new_ids - old_ids:
        raise HTTPException(
            status_code=403,
            detail="No se pueden agregar piezas después de crear una orden",
        )


def _piece_has_order(piece: dict) -> bool:
    return _has_live_order(piece)


def _options_unchanged(old: List[dict], new: List[dict]) -> bool:
    import json

    return json.dumps(old or [], sort_keys=True, default=str) == json.dumps(
        new or [], sort_keys=True, default=str
    )


def _reject_ordered_piece_option_changes(doc: dict, pieces: List[dict]) -> None:
    old_by_id = {
        p.get("piece_id"): p for p in (doc.get("pieces") or []) if p.get("piece_id")
    }
    for updated in pieces:
        piece_id = updated.get("piece_id")
        if not piece_id or piece_id not in old_by_id:
            continue
        old = old_by_id[piece_id]
        if not _piece_has_order(old):
            continue
        if not _options_unchanged(old.get("options") or [], updated.get("options") or []):
            raise HTTPException(
                status_code=403,
                detail="No se pueden modificar opciones de una pieza ya ordenada",
            )


def _require_piece_options_editable(doc: dict, piece_id: str) -> None:
    target = next(
        (p for p in (doc.get("pieces") or []) if p.get("piece_id") == piece_id),
        None,
    )
    if target is None:
        raise HTTPException(status_code=404, detail="Piece not found")
    if _piece_has_order(target):
        raise HTTPException(
            status_code=403,
            detail="No se pueden modificar opciones de una pieza ya ordenada",
        )


def _open_piece_ids_for_invite(
    doc: dict, visible_piece_ids: Optional[List[str]]
) -> Optional[List[str]]:
    """Drop ordered pieces from an invite; refuse when nothing is left to quote."""
    ordered = {
        p.get("piece_id") for p in (doc.get("pieces") or []) if _piece_has_order(p)
    }
    if not ordered:
        return visible_piece_ids
    if visible_piece_ids is None:
        candidates = [p.get("piece_id") for p in (doc.get("pieces") or [])]
    else:
        candidates = list(visible_piece_ids)
    open_ids = [pid for pid in candidates if pid and pid not in ordered]
    if not open_ids:
        raise HTTPException(
            status_code=400,
            detail="Todas las piezas elegidas ya fueron ordenadas",
        )
    return open_ids


def _require_capture_editable_after_order(doc: dict) -> None:
    if _has_ordered_pieces(doc):
        raise HTTPException(
            status_code=403,
            detail="No se pueden modificar el folio después de crear una orden",
        )


def _offer_match_key(brand: Optional[str], code: Optional[str], group_id: Optional[str]) -> tuple:
    return (
        (brand or "").strip().lower(),
        (code or "").strip().lower(),
        str(group_id or ""),
    )


def _option_match_key(option: dict, fallback_group: str = "") -> tuple:
    return _offer_match_key(
        option.get("brand"),
        option.get("code"),
        option.get("source_shop_id") or fallback_group,
    )


def _load_vehicle_information(vehicle: dict):
    from app.repositories import GroupCarRepository as groupCarRepository

    vehicle_id = str(vehicle.get("group_vehicle_id") or "")
    if not vehicle_id:
        return None
    try:
        return groupCarRepository.find_by_id(vehicle_id)
    except Exception:
        return None


def _ensure_folio_group_vehicle(folio: dict, owner_group_id: str, owner_uid: str, folio_id: str) -> str:
    """The folio's car record id, saving one for the buyer when the folio only has the car as text.

    WhatsApp drafts, and folios whose car step was never opened (no version picked), keep maker, model and year
    without a `group_vehicle_id`. The buyer's part requests need a real record, or they lose the car name and
    every such folio falls into one unnamed group. The id is written back to the folio (and to `folio` in place),
    so every piece and the order embeds share one record.
    """
    vehicle = folio.get("vehicle") or {}
    existing = str(vehicle.get("group_vehicle_id") or "")
    if existing:
        return existing
    maker = (vehicle.get("maker") or "").strip()
    model = (vehicle.get("model") or "").strip()
    if not (maker or model):
        return ""

    from app.repositories import GroupCarRepository as groupCarRepository
    from app.schemas.GroupVehicle import GroupVehicle

    record = GroupVehicle(
        year=str(vehicle.get("year") or "").strip(),
        maker=maker,
        model=model,
        subModel=(vehicle.get("version") or "").strip(),
        engine=(vehicle.get("engine") or "").strip() or None,
        vin=vehicle.get("vin") or None,
        licensePlate=vehicle.get("licensePlate") or None,
        serviceOrder=vehicle.get("serviceOrder") or None,
        group=str(owner_group_id),
        user=owner_uid or "",
        createdAt=_now(),
    ).toJson()
    record.pop("_id", None)
    # Plate and VIN keys like the Garage; a plate another car of the shop holds is flagged, never refused.
    from app.services import GroupCarService
    vehicle_id = str(GroupCarService.insert_lenient(str(owner_group_id), record).inserted_id)
    folio["vehicle"] = {**vehicle, "group_vehicle_id": vehicle_id}
    folioRepository.edit(folio_id, {"vehicle.group_vehicle_id": vehicle_id})
    return vehicle_id


def _vehicle_information_schema(raw) -> Optional["GroupVehicle"]:
    """Coerce Mongo dict or GroupVehicle into PartRequest.vehicleInformation."""
    if not raw:
        return None
    from app.schemas.GroupVehicle import GroupVehicle

    if isinstance(raw, GroupVehicle):
        return raw
    if isinstance(raw, dict):
        return GroupVehicle(**raw)
    return None


def _relink_order_for_piece(
    order_doc_id: str,
    pr_id: str,
    buyer_group_id: str,
    buyer_uid: str,
    folio_id: str,
    piece_id: str,
) -> None:
    from app.repositories import OrderRepository as orderRepository
    from app.schemas.Order import Order

    order_doc = orderRepository.find_one({"_id": ObjectId(order_doc_id)})
    if not order_doc:
        return
    order_doc = dict(order_doc)
    order_doc["group"] = str(buyer_group_id)
    order_doc["creator_user"] = buyer_uid
    pr_embed = dict(order_doc.get("part_request") or {})
    pr_embed["creatorGroup"] = str(buyer_group_id)
    pr_embed["creatorUser"] = buyer_uid
    pr_embed["_id"] = pr_id
    pr_embed["id"] = pr_id
    pr_embed["origin"] = "mostrador"
    pr_embed["mostrador_folio_id"] = folio_id
    pr_embed["mostrador_piece_id"] = piece_id
    order_doc["part_request"] = pr_embed
    offer_embed = dict(order_doc.get("offer") or {})
    offer_embed["request_id"] = pr_id
    offer_embed["origin"] = "mostrador"
    offer_embed["mostrador_folio_id"] = folio_id
    offer_embed["mostrador_piece_id"] = piece_id
    order_doc["offer"] = offer_embed
    order_doc["origin"] = order_doc.get("origin") or "mostrador"
    order_doc["mostrador_folio_id"] = order_doc.get("mostrador_folio_id") or folio_id
    order = Order(**order_doc)
    order_data = order.toJson()
    order_data.pop("_id", None)
    orderRepository.edit(ObjectId(order_doc_id), order_data)


def _shared_specific_order_uid(folio: dict) -> str:
    """Sibling drafts share one part-request batch, independent of vehicle."""
    sibling = str(folio.get("sibling_uid") or "").strip()
    if sibling:
        return sibling
    existing = str(folio.get("specific_order_uid") or "").strip()
    if existing:
        return existing
    return uuid4().hex


def _ensure_folio_specific_order_uid(folio_id: str, folio: dict) -> tuple[dict, str]:
    """Ensure folio and in-memory doc share one canonical specific_order_uid."""
    uid = _shared_specific_order_uid(folio)
    if folio.get("specific_order_uid") != uid:
        folioRepository.edit(folio_id, {"specific_order_uid": uid, "updated_at": _now()})
        folio = {**folio, "specific_order_uid": uid}
    return folio, uid


def _sync_part_request_specific_order_uid(
    folio_id: str,
    specific_order_uid: str,
    sibling_uid: str = "",
) -> None:
    """Align all materialized PartRequests with the folio batch uid."""
    from app.repositories import PartRequestRepository as partRequestRepository

    if not specific_order_uid:
        return
    sibling_uid = (sibling_uid or "").strip()
    now = _now()
    for pr in list(partRequestRepository.find({"mostrador_folio_id": folio_id}, {})):
        same_order = pr.get("specific_order_uid") == specific_order_uid
        same_parent = not sibling_uid or pr.get("parent_request_uid") == sibling_uid
        if same_order and same_parent:
            continue
        patch = {
            "specific_order_uid": specific_order_uid,
            "updatedAt": now,
        }
        if sibling_uid:
            patch["parent_request_uid"] = sibling_uid
        partRequestRepository.edit_part_request(str(pr["_id"]), patch)


def _domicilio_delivery_fields(order_info: dict) -> dict:
    if (order_info.get("delivery_mode") or "tienda") != "domicilio":
        return {}
    fields = {}
    if order_info.get("delivery_address"):
        fields["delivery_address"] = order_info.get("delivery_address")
    if order_info.get("delivery_contact"):
        fields["delivery_contact"] = order_info.get("delivery_contact")
    return fields


def _ensure_part_request_for_piece(
    folio: dict,
    piece: dict,
    buyer_group_id: str,
    buyer_uid: str,
    folio_id: str,
) -> str:
    from app.repositories import PartRequestRepository as partRequestRepository
    from app.schemas.PartRequest import PartRequestStatus, FulfillmentType

    piece_id = piece.get("piece_id")
    existing = list(partRequestRepository.find(
        {"mostrador_folio_id": folio_id, "mostrador_piece_id": piece_id}, {}
    ))
    seller_group_id = _seller_group_for_piece(folio, piece)
    unit = piece.get("unitOfMeasure") or "Pieza"
    specific_order_uid = _shared_specific_order_uid(folio)
    sibling_uid = str(folio.get("sibling_uid") or "").strip()
    vehicle_id = _ensure_folio_group_vehicle(folio, buyer_group_id, buyer_uid, folio_id)
    vehicle_information = _load_vehicle_information(folio.get("vehicle") or {})
    order_info = _live_order_info(piece)
    is_ordered = bool(order_info.get("order_doc_id") or order_info.get("option_index") is not None)
    pr_status = (
        PartRequestStatus.OFFER_SELECTED.value
        if is_ordered and order_info.get("order_doc_id")
        else PartRequestStatus.CREATED.value
    )
    part_payload = _folio_part_payload(piece, unit)
    subscribed = [seller_group_id] if seller_group_id else []
    now = _now()

    if existing:
        pr_id = str(existing[0]["_id"])
        patch = {
            "part": part_payload,
            "subscribedSellers": subscribed,
            "status": pr_status,
            "specific_order_uid": specific_order_uid,
            "isActive": True,
            "updatedAt": now,
            "mostrador_delivery_mode": order_info.get("delivery_mode") or "tienda",
            **_domicilio_delivery_fields(order_info),
        }
        if sibling_uid:
            patch["parent_request_uid"] = sibling_uid
        if vehicle_information:
            patch["vehicleId"] = vehicle_id
            patch["vehicleInformation"] = vehicle_information
        partRequestRepository.edit_part_request(pr_id, patch)
        return pr_id

    pr_payload = {
        "creatorGroup": str(buyer_group_id),
        "creatorUser": buyer_uid,
        "vehicleId": vehicle_id,
        "part": part_payload,
        "partList": [],
        "parent_request_uid": sibling_uid,
        "status": pr_status,
        "specific_order_uid": specific_order_uid,
        "subscribedSellers": subscribed,
        "isActive": True,
        "fulfillment_type": FulfillmentType.pickup.value,
        "origin": "mostrador",
        "mostrador_folio_id": folio_id,
        "mostrador_piece_id": piece_id,
        "mostrador_delivery_mode": order_info.get("delivery_mode") or "tienda",
        "createdAt": now,
        "updatedAt": now,
        **_domicilio_delivery_fields(order_info),
    }
    if vehicle_information:
        pr_payload["vehicleInformation"] = vehicle_information

    result = partRequestRepository.insert(pr_payload)
    return str(result.inserted_id)


def _sync_offers_for_piece(
    pr_id: str,
    folio: dict,
    piece: dict,
    seller_uid: str,
    folio_id: str,
) -> None:
    from app.repositories import PartRequestRepository as partRequestRepository
    from app.repositories import OfferRepository as offerRepository
    from app.repositories import OrderRepository as orderRepository
    from app.schemas.PartRequest import PartRequestStatus
    from app.schemas.Offer import Offer, OfferStatus
    from app.schemas.Order import live_order_for_offer_query

    piece_id = piece.get("piece_id")
    seller_group_id = _seller_group_for_piece(folio, piece) or ""
    unit = piece.get("unitOfMeasure") or "Pieza"
    order_info = _live_order_info(piece)
    ordered_option_index = order_info.get("option_index")
    is_ordered = ordered_option_index is not None

    existing_offers = list(offerRepository.find({
        "request_id": pr_id,
        "origin": "mostrador",
        "mostrador_piece_id": piece_id,
    }, {}))

    protected_keys: set = set()
    protected_ids: List[str] = []
    for offer in existing_offers:
        status = offer.get("status")
        status_val = status.value if hasattr(status, "value") else status
        # only a canceled piece is back at its pre-order stage: its selected offer is rebuilt as Created.
        # A selected offer with no embed (picked through the generic selection) still has a live order, and so
        # does one the buyer picked again after the counter cancel, while the embed still reads «cancelada».
        if status_val == OfferStatus.selected.value and (
            (piece.get("order") or {}).get("status") != "cancelada"
            or orderRepository.find_one(live_order_for_offer_query(str(offer["_id"])))
        ):
            protected_keys.add(_offer_match_key(
                offer.get("brand"), offer.get("code"), offer.get("group_id")))
            protected_ids.append(str(offer["_id"]))

    delete_filter = {
        "request_id": pr_id,
        "origin": "mostrador",
        "mostrador_piece_id": piece_id,
    }
    if protected_ids:
        delete_filter["_id"] = {"$nin": [ObjectId(oid) for oid in protected_ids]}
    offerRepository.delete_many(delete_filter)

    has_selected = len(protected_ids) > 0
    options = piece.get("options") or []
    for idx, option in enumerate(options):
        if not option.get("ready"):
            continue
        opt_seller = str(option.get("source_shop_id") or seller_group_id or "")
        key = _option_match_key(option, seller_group_id)
        if key in protected_keys:
            continue
        offer_status = OfferStatus.selected.value if (
            is_ordered and idx == ordered_option_index
        ) else OfferStatus.created.value
        if offer_status == OfferStatus.selected.value:
            has_selected = True
        offer = Offer(
            request_id=pr_id,
            user_uid=seller_uid,
            group_id=opt_seller,
            brand=option.get("brand"),
            guarantee=option.get("guarantee"),
            price=option.get("price"),
            unit_of_measure=option.get("unit_of_measure") or unit,
            code=option.get("code"),
            photos=option.get("photos") or [],
            internalComments=option.get("note"),
            publicComments=option.get("note"),
            status=offer_status,
            origin="mostrador",
            mostrador_folio_id=folio_id,
            mostrador_piece_id=piece_id,
        )
        offer_data = offer.toJson()
        offer_data.pop("_id", None)
        offerRepository.insert(offer_data)

    pr_status = (
        PartRequestStatus.OFFER_SELECTED.value
        if has_selected or (is_ordered and order_info.get("order_doc_id"))
        else PartRequestStatus.CREATED.value
    )
    partRequestRepository.edit_part_request(pr_id, {
        "status": pr_status,
        "updatedAt": _now(),
    })


def _deactivate_piece_projection(
    folio_id: str,
    piece_id: str,
    piece: Optional[dict] = None,
) -> None:
    from app.repositories import PartRequestRepository as partRequestRepository
    from app.repositories import OfferRepository as offerRepository
    from app.schemas.Offer import OfferStatus

    existing = list(partRequestRepository.find(
        {"mostrador_folio_id": folio_id, "mostrador_piece_id": piece_id}, {}
    ))
    if not existing:
        return
    pr = existing[0]
    pr_id = str(pr["_id"])
    order_info = _live_order_info(piece)
    if order_info.get("order_doc_id"):
        return

    offers = list(offerRepository.find({
        "request_id": pr_id,
        "origin": "mostrador",
        "mostrador_piece_id": piece_id,
    }, {}))
    for offer in offers:
        status = offer.get("status")
        status_val = status.value if hasattr(status, "value") else status
        if status_val == OfferStatus.selected.value:
            return

    offerRepository.delete_many({
        "request_id": pr_id,
        "origin": "mostrador",
        "mostrador_piece_id": piece_id,
    })
    partRequestRepository.edit_part_request(pr_id, {"isActive": False, "updatedAt": _now()})


def sync_assigned_folio(folio_id: str) -> None:
    """Project folio pieces/options to buyer PartRequests + Offers when assigned."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        return
    ctx = _assignment_context(doc)
    if not ctx:
        return

    doc, specific_order_uid = _ensure_folio_specific_order_uid(folio_id, doc)
    buyer_group_id, buyer_uid = ctx
    folio_id_str = str(doc["_id"])
    seller_uid = doc.get("creator_user") or ""
    pr_ids: List[str] = []
    current_piece_ids: set = set()

    for piece in doc.get("pieces") or []:
        piece_id = piece.get("piece_id")
        if not piece_id:
            continue
        current_piece_ids.add(piece_id)

        if piece.get("status") in _DISCARDED_PIECE_STATUSES:
            _deactivate_piece_projection(folio_id_str, piece_id, piece)
            continue

        pr_id = _ensure_part_request_for_piece(
            doc, piece, buyer_group_id, buyer_uid, folio_id_str)
        pr_ids.append(pr_id)
        _sync_offers_for_piece(pr_id, doc, piece, seller_uid, folio_id_str)

        order_doc_id = _live_order_info(piece).get("order_doc_id")
        if order_doc_id:
            _relink_order_for_piece(
                order_doc_id, pr_id, buyer_group_id, buyer_uid, folio_id_str, piece_id)

    from app.repositories import PartRequestRepository as partRequestRepository

    orphaned = list(partRequestRepository.find(
        {"mostrador_folio_id": folio_id_str, "isActive": True}, {}
    ))
    for pr in orphaned:
        pid = pr.get("mostrador_piece_id")
        if pid and pid not in current_piece_ids:
            _deactivate_piece_projection(folio_id_str, pid)

    all_prs = list(partRequestRepository.find({"mostrador_folio_id": folio_id_str}, {}))
    active_pr_ids = [str(p["_id"]) for p in all_prs if p.get("isActive", True)]
    folioRepository.edit(folio_id, {
        "part_request_ids": active_pr_ids,
        "updated_at": _now(),
    })
    _sync_part_request_specific_order_uid(
        folio_id_str,
        specific_order_uid,
        str(doc.get("sibling_uid") or ""),
    )
    _ensure_mostrador_orders_materialized(folio_id)


def _materialize_part_requests_for_folio(
    folio: dict,
    buyer_group_id: str,
    buyer_uid: str,
    with_options: bool,
    folio_id: str,
) -> List[str]:
    """Assignment-time projection: ensure PRs; optionally push initial offers snapshot."""
    created_ids: List[str] = []
    seller_uid = folio.get("creator_user") or ""

    for piece in _materializable_pieces(folio):
        piece_id = piece.get("piece_id")
        pr_id = _ensure_part_request_for_piece(
            folio, piece, buyer_group_id, buyer_uid, folio_id)
        created_ids.append(pr_id)

        if with_options:
            _sync_offers_for_piece(pr_id, folio, piece, seller_uid, folio_id)

        order_doc_id = _live_order_info(piece).get("order_doc_id")
        if order_doc_id:
            _relink_order_for_piece(
                order_doc_id, pr_id, buyer_group_id, buyer_uid, folio_id, piece_id)

    return created_ids


def assign_to_group(
    folio_id: str,
    group_id: str,
    with_options: bool = True,
    *,
    include_siblings: bool = True,
) -> dict:
    """Assign a POS folio to a buyer business group and materialize PartRequests."""
    from app.repositories import GroupRepository as groupRepository

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if not group_id:
        raise HTTPException(status_code=400, detail="group_id is required")

    if not _materializable_pieces(doc):
        raise HTTPException(
            status_code=400,
            detail="Agrega al menos una pieza antes de asignar",
        )

    existing_customer = doc.get("customer") or {}
    existing_group_id = existing_customer.get("group_id")
    existing_pr_ids = doc.get("part_request_ids") or []
    was_already_assigned = bool(existing_group_id)
    if existing_group_id and str(existing_group_id) != str(group_id):
        raise HTTPException(
            status_code=409,
            detail="El folio ya fue asignado a un comprador",
        )
    if not existing_group_id and existing_pr_ids:
        raise HTTPException(
            status_code=409,
            detail="El folio ya fue asignado a un comprador",
        )

    group = groupRepository.find_by_id(group_id)
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    buyer_uid = _resolve_buyer_uid_for_group(group)
    if not buyer_uid:
        raise HTTPException(status_code=400, detail="Could not resolve a user for the target group")

    folio_id_str = str(doc["_id"])
    doc, specific_order_uid = _ensure_folio_specific_order_uid(folio_id, doc)
    pr_ids = _materialize_part_requests_for_folio(
        doc, group_id, buyer_uid, with_options, folio_id_str)

    customer = {
        "type": "eassymo",
        "name": group.get("name"),
        "phone": group.get("phone") or group.get("whatsAppNumber"),
        "user_uid": buyer_uid,
        "group_id": group_id,
    }
    _propagate_customer_to_orders(doc.get("order_ids") or [], customer)

    merged_pr_ids = list({*(doc.get("part_request_ids") or []), *pr_ids})
    new_status = doc.get("status")
    if new_status not in (FolioStatus.CONFIRMED.value, FolioStatus.CLOSED.value):
        new_status = FolioStatus.SHARED.value

    updated = folioRepository.edit(folio_id, {
        "customer": customer,
        "status": new_status,
        "part_request_ids": merged_pr_ids,
        "specific_order_uid": specific_order_uid,
        "assignment_with_options": with_options,
        "updated_at": _now(),
    })
    refreshed = folioRepository.find_by_id(folio_id)
    _ensure_mostrador_orders_materialized(folio_id_str)
    sync_assigned_folio(folio_id_str)
    refreshed = folioRepository.find_by_id(folio_id)
    notification = None
    if buyer_uid and not was_already_assigned:
        from app.factories import NotificationsCreator

        store_name = _group_name(doc.get("origin_group_id"))
        piece_count = len(_materializable_pieces(refreshed or doc))
        first_pr_id = merged_pr_ids[0] if merged_pr_ids else None
        navigate_to_url = (
            f"/dynamic-offer-selector/{specific_order_uid}"
            if specific_order_uid
            else "/dashboard-v2"
        )
        notif = NotificationsCreator.create_mostrador_folio_assigned_notification(
            store_name=store_name,
            piece_count=piece_count,
            owner=buyer_uid,
            owner_group=str(group_id),
            navigate_to_url=navigate_to_url,
            meta_data={
                "folioId": folio_id_str,
                "requestId": first_pr_id,
                "partRequestIds": merged_pr_ids,
                "parentRequestUid": specific_order_uid,
                "originGroupId": str(doc.get("origin_group_id") or ""),
            },
        )
        notif_dict = notif.model_dump()
        if hasattr(notif_dict.get("type"), "value"):
            notif_dict["type"] = notif_dict["type"].value
        notification = notif_dict

    if include_siblings:
        _assign_same_client_to_siblings(doc, group_id, with_options, customer)

    return _dispatch_notifications({"folio": _hydrate(refreshed), "part_request_ids": pr_ids, "notification": notification})


def _build_order_for_piece(folio: dict, piece: dict, specific_order_uid: str, folio_id: str):
    """Build an embed-only Order (Offer + PartRequest) for one confirmed piece."""
    from app.schemas.Order import Order, OrderStatus, StatusChange
    from app.schemas.Offer import Offer, OfferStatus
    from app.schemas.PartRequest import PartRequest, FulfillmentType

    order_info = piece.get("order") or {}
    options = piece.get("options") or []
    option_index = order_info.get("option_index")
    if option_index is None or option_index < 0 or option_index >= len(options):
        return None
    option = options[option_index]

    seller_group_id = option.get("source_shop_id") or folio.get("origin_group_id")
    customer = folio.get("customer") or {}
    customer_group_id = customer.get("group_id") or ""
    customer_uid = customer.get("user_uid") or folio.get("creator_user")
    unit = option.get("unit_of_measure") or piece.get("unitOfMeasure") or "Pieza"

    vehicle = folio.get("vehicle") or {}
    part = _folio_part_payload(piece, unit)
    vehicle_information = _vehicle_information_schema(_load_vehicle_information(vehicle))

    request_id = f"mostrador:{folio_id}:{piece.get('piece_id')}"
    from app.repositories import PartRequestRepository as partRequestRepository
    existing_prs = list(partRequestRepository.find(
        {"mostrador_folio_id": folio_id, "mostrador_piece_id": piece.get("piece_id")}, {}
    ))
    if existing_prs:
        pr_doc = existing_prs[0]
        request_id = str(pr_doc["_id"])
        if not vehicle_information:
            vehicle_information = _vehicle_information_schema(pr_doc.get("vehicleInformation"))

    offer = Offer(
        request_id=request_id,
        user_uid=folio.get("creator_user") or "",
        group_id=str(seller_group_id) if seller_group_id else "",
        brand=option.get("brand"),
        guarantee=option.get("guarantee"),
        price=option.get("price"),
        unit_of_measure=unit,
        code=option.get("code"),
        photos=option.get("photos") or [],
        internalComments=option.get("note"),
        publicComments=option.get("note"),
        status=OfferStatus.selected.value,
        origin="mostrador",
        mostrador_folio_id=folio_id,
        mostrador_piece_id=piece.get("piece_id"),
    )

    part_request = PartRequest(
        creatorGroup=str(customer_group_id) if customer_group_id else "",
        creatorUser=customer_uid or "",
        vehicleId=str(vehicle.get("group_vehicle_id") or ""),
        subscribedSellers=[str(seller_group_id)] if seller_group_id else [],
        part=part,
        partList=[],
        specific_order_uid=specific_order_uid,
        fulfillment_type=FulfillmentType.pickup,
        origin="mostrador",
        mostrador_folio_id=folio_id,
        mostrador_piece_id=piece.get("piece_id"),
        mostrador_delivery_mode=order_info.get("delivery_mode") or "tienda",
        delivery_address=order_info.get("delivery_address"),
        delivery_contact=order_info.get("delivery_contact"),
        vehicleInformation=vehicle_information,
    )

    order = Order(
        offer=offer,
        part_request=part_request,
        status=OrderStatus.IN_PERSON_PENDING,
        status_history=[StatusChange(
            status=OrderStatus.IN_PERSON_PENDING, timestamp=_now())],
        creator_user=folio.get("creator_user") or "",
        group=str(customer_group_id) if customer_group_id else str(seller_group_id or ""),
        origin="mostrador",
        mostrador_folio_id=folio_id,
    )
    return order


def _piece_has_seller_order_pending_materialization(piece: dict) -> bool:
    order = piece.get("order")
    if not order or order.get("order_doc_id"):
        return False
    option_index = order.get("option_index")
    options = piece.get("options") or []
    if option_index is None or option_index < 0 or option_index >= len(options):
        return False
    return not options[option_index].get("captured_by_buyer")


def _ensure_mostrador_orders_materialized(folio_id: str, *, swallow_errors: bool = False) -> None:
    """Create in-person Order docs for embedded piece orders (buyer optional until assign)."""
    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        return
    has_unmaterialized = any(
        _piece_has_seller_order_pending_materialization(p)
        for p in (doc.get("pieces") or [])
    )
    if not has_unmaterialized:
        return
    try:
        confirm(folio_id, allow_when_assigned=True)
    except HTTPException:
        if swallow_errors:
            return
        raise
    except Exception:
        if swallow_errors:
            import logging
            logging.exception(
                "Failed to materialize mostrador orders for folio %s", folio_id)
            return
        raise


def confirm(folio_id: str, *, allow_when_assigned: bool = False) -> dict:
    """
    Turn confirmed (ordered) pieces into real in-person Orders. One Order per ordered
    piece, all grouped by a shared specific_order_uid + the folio id. Embed-only:
    no separate Offers/PartRequests documents are inserted.
    """
    from app.repositories import OrderRepository as orderRepository
    from app.schemas.Order import Order

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    if not allow_when_assigned:
        _require_seller_folio_editable(doc)

    ordered_pieces = [p for p in (doc.get("pieces") or []) if p.get("order")]
    if not ordered_pieces:
        raise HTTPException(status_code=400, detail="No ordered pieces to confirm")

    seller_pending = [
        p for p in ordered_pieces
        if _piece_has_seller_order_pending_materialization(p)
    ]
    if not seller_pending:
        return {
            "folio": _hydrate(doc),
            "order_ids": [],
            "specific_order_uid": doc.get("specific_order_uid") or "",
            "notifications": [],
        }

    specific_order_uid = doc.get("specific_order_uid") or uuid4().hex
    created_ids: List[str] = []
    pieces = [dict(p) for p in (doc.get("pieces") or [])]
    materialized: Dict[str, dict] = {}
    notifications: List[dict] = []
    store_name = _group_name(doc.get("origin_group_id"))

    for piece in pieces:
        if not piece.get("order"):
            continue
        if piece["order"].get("order_doc_id"):
            continue  # already created
        option_index = piece["order"].get("option_index")
        piece_options = piece.get("options") or []
        if (
            option_index is not None
            and 0 <= option_index < len(piece_options)
            and piece_options[option_index].get("captured_by_buyer")
        ):
            continue  # buyer walk-in capture — no seller order doc
        order = _build_order_for_piece(doc, piece, specific_order_uid, folio_id)
        if order is None:
            continue
        order_data = order.toJson()
        order_data.pop("_id", None)
        result = orderRepository.insert(order_data)
        order_doc_id = str(result.inserted_id)
        created_ids.append(order_doc_id)
        piece["order"] = {**piece["order"], "order_doc_id": order_doc_id, "status": "confirmada"}
        materialized[piece["piece_id"]] = piece["order"]

        customer = doc.get("customer") or {}
        if customer.get("type") == "eassymo" and customer.get("user_uid") and customer.get("group_id"):
            from app.factories import NotificationsCreator
            from app.utils.notification_routes import ORDERS_ROUTE
            notif = NotificationsCreator.create_mostrador_order_created_notification(
                store_name=store_name,
                part_name=_piece_display_name(piece),
                order_id=order.order_id,
                owner=customer["user_uid"],
                owner_group=customer["group_id"],
                navigate_to_url=ORDERS_ROUTE,
                meta_data={"orderId": order_doc_id, "folioId": folio_id},
            )
            nd = notif.model_dump()
            if hasattr(nd.get("type"), "value"):
                nd["type"] = nd["type"].value
            notifications.append(nd)

    # Write only the pieces that got an Order doc. This also runs from every
    # public GET, so rewriting the whole array would erase a guest's mark made
    # on another piece in between.
    if created_ids:
        for piece_id, order_embed in materialized.items():
            folioRepository.set_piece_order(folio_id, piece_id, order_embed, _now())
        updated = folioRepository.edit(folio_id, {
            "status": FolioStatus.CONFIRMED.value,
            "specific_order_uid": specific_order_uid,
            "order_ids": (doc.get("order_ids") or []) + created_ids,
            "updated_at": _now(),
        })
    else:
        updated = doc

    return _dispatch_notifications({
        "folio": _hydrate(updated),
        "order_ids": created_ids,
        "specific_order_uid": specific_order_uid,
        "notifications": notifications,
    })


# An ordered piece in one of these embed states is finished: never pending, never re-delivered, never revived.
_FINAL_PIECE_ORDER_STATUSES = frozenset({"entregada", "cancelada"})


def mark_piece_order_canceled(folio_id: str, order_id: str, at: datetime) -> None:
    """Mark the folio piece that points at this order as canceled (its embed keeps the rest of its data)."""
    if folioRepository.mark_piece_order_canceled(folio_id, order_id, at, _now()) is None:
        logger.warning("no folio piece to mark canceled for order %s in folio %s", order_id, folio_id)


# An in-person order can be handed over only while it is in one of these states.
_DELIVERABLE_ORDER_STATUSES = ["IN_PERSON_PENDING", "IN_PERSON_READY_FOR_PICKUP"]


def _order_doc_is_canceled(order_doc: dict) -> bool:
    status = order_doc.get("status")
    return getattr(status, "value", status) in ("IN_PERSON_CANCELED", "CANCELED")


def _order_doc_is_completed(order_doc: dict) -> bool:
    status = order_doc.get("status")
    return getattr(status, "value", status) == "IN_PERSON_COMPLETED"


def _mark_piece_canceled_from_order(folio_id: str, order_doc: dict) -> None:
    """The Order was canceled: make its folio piece say so, so it is never delivered."""
    at = (order_doc.get("cancellation") or {}).get("at") or _now()
    mark_piece_order_canceled(folio_id, str(order_doc["_id"]), at)


def _is_pending_store_piece(piece: dict) -> bool:
    """
    An ordered piece that is handed over in store and not delivered yet (no delivery_mode means tienda).
    A part the customer marked as bought elsewhere (captured_by_buyer) is not the seller's to hand over.
    """
    order = piece.get("order") or {}
    options = piece.get("options") or []
    index = order.get("option_index")
    chosen = options[index] if isinstance(index, int) and 0 <= index < len(options) else {}
    if (chosen or {}).get("captured_by_buyer"):
        return False
    return bool(order) and (order.get("delivery_mode") or "tienda") == "tienda" and order.get("status") not in _FINAL_PIECE_ORDER_STATUSES


def complete_in_person_delivery(folio_id: str) -> dict:
    """
    Mark the ordered pieces handed over in store as delivered (entregada). Pieces that go home (domicilio) or
    are picked up later (pickup) are not touched; orders saved before delivery modes existed count as tienda.
    Confirms the folio first when real Order docs have not been created yet.
    """
    from app.repositories import OrderRepository as orderRepository
    from app.schemas.Order import Order, OrderStatus

    doc = folioRepository.find_by_id(folio_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Folio not found")
    _require_seller_folio_editable(doc)

    ordered = [p for p in (doc.get("pieces") or []) if p.get("order")]
    if not ordered:
        raise HTTPException(status_code=400, detail="No ordered pieces to deliver")
    if not any(_is_pending_store_piece(p) for p in ordered):
        raise HTTPException(status_code=400, detail="No in-store pieces to deliver")

    if doc.get("status") != FolioStatus.CONFIRMED.value:
        confirm(folio_id)
        doc = folioRepository.find_by_id(folio_id)
        if not doc:
            raise HTTPException(status_code=404, detail="Folio not found")

    delivered_count = 0
    for piece in doc.get("pieces") or []:
        order_embed = piece.get("order")
        if not order_embed or not _is_pending_store_piece(piece):
            continue
        order_doc_id = order_embed.get("order_doc_id")
        if order_doc_id:
            order_doc = orderRepository.find_one({"_id": ObjectId(order_doc_id)})
            if order_doc:
                if _order_doc_is_canceled(order_doc):
                    _mark_piece_canceled_from_order(folio_id, order_doc)
                    continue
                order = Order(**order_doc)
                order.change_status(OrderStatus.IN_PERSON_COMPLETED.name)
                order_data = order.toJson()
                order_data.pop("_id", None)
                saved = orderRepository.edit_if_status(ObjectId(order_doc_id), _DELIVERABLE_ORDER_STATUSES, order_data)
                if saved is None:
                    # a teammate moved the order after our read
                    latest = orderRepository.find_one({"_id": ObjectId(order_doc_id)})
                    if latest and _order_doc_is_canceled(latest):
                        _mark_piece_canceled_from_order(folio_id, latest)
                        continue
                    if not (latest and _order_doc_is_completed(latest)):
                        continue
                    # completed by an attempt whose piece write failed: finish that write below
        now = _now()
        # one piece at a time: never write back the pieces array we read, a teammate may have changed others
        folioRepository.set_piece_order_fields(
            folio_id, {"piece_id": piece.get("piece_id")}, {"status": "entregada", "delivered_at": now}, now)
        delivered_count += 1

    if delivered_count == 0:
        raise HTTPException(status_code=400, detail="No in-store pieces to deliver")

    return {"folio": _hydrate(folioRepository.find_by_id(folio_id)), "delivered_count": delivered_count}


def confirm_pickup(
    order_id: str,
    signature_url: Optional[str],
    received_by_name: Optional[str],
    pictures: Optional[List[str]] = None,
    notes: Optional[str] = None,
) -> dict:
    """In-person pickup completion. Reuses the delivery-proof fields (signature + received-by)."""
    from app.repositories import OrderRepository as orderRepository
    from app.schemas.Order import Order, OrderStatus

    if not (signature_url or "").strip():
        raise HTTPException(status_code=400, detail="Se requiere la firma de quien recibe.")
    if not (received_by_name or "").strip():
        raise HTTPException(status_code=400, detail="Se requiere el nombre de quien recibe.")

    order_doc = orderRepository.find_one({"_id": ObjectId(order_id)})
    if not order_doc:
        raise HTTPException(status_code=404, detail="Order not found")

    folio_id = order_doc.get("mostrador_folio_id")
    folio = folioRepository.find_by_id(folio_id) if folio_id else None
    if folio:
        _require_seller_folio_editable(folio)
        # Another device may have confirmed this pickup already: never overwrite its evidence.
        embed = next((p.get("order") or {} for p in (folio.get("pieces") or []) if (p.get("order") or {}).get("order_doc_id") == order_id), {})
        if embed.get("status") in _FINAL_PIECE_ORDER_STATUSES:
            raise HTTPException(status_code=400, detail=f"Order already {'delivered' if embed['status'] == 'entregada' else 'canceled'}")

    if _order_doc_is_canceled(order_doc):
        if folio:
            _mark_piece_canceled_from_order(folio_id, order_doc)
        raise HTTPException(status_code=400, detail="Order already canceled")

    order_doc = {
        **order_doc,
        "delivery_customer_signature_url": signature_url,
        "delivery_received_by_name": received_by_name,
        "delivery_pictures_seller": pictures or order_doc.get("delivery_pictures_seller") or [],
    }
    if notes is not None:
        order_doc["delivery_notes_seller"] = notes
    order = Order(**order_doc)
    order.change_status(OrderStatus.IN_PERSON_COMPLETED.name)
    order_data = order.toJson()
    order_data.pop("_id", None)
    edited = orderRepository.edit_if_status(ObjectId(order_id), _DELIVERABLE_ORDER_STATUSES, order_data)
    if edited is None:
        # a teammate moved the order after our read; never complete a canceled one
        latest = orderRepository.find_one({"_id": ObjectId(order_id)})
        if latest and _order_doc_is_canceled(latest):
            if folio:
                _mark_piece_canceled_from_order(folio_id, latest)
            raise HTTPException(status_code=400, detail="Order already canceled")
        if not (latest and _order_doc_is_completed(latest)):
            raise HTTPException(status_code=409, detail="Order changed meanwhile")
        # completed by an attempt whose piece write failed: finish that write and answer as a success
        edited = latest

    # reflect completion on the folio piece order (best-effort)
    if folio:
        now = _now()
        folioRepository.set_piece_order_fields(
            folio_id, {"order.order_doc_id": order_id}, {"status": "entregada", "delivered_at": now}, now)

    return Order(**edited).toJson()


def _normalize_part_to_piece(part: dict, index: int) -> dict:
    """Map a marketplace/cart part entry into a MostradorPiece-shaped dict."""
    part = part or {}
    return {
        "piece_id": str(part.get("id") or part.get("_id") or f"imp-{index}-{uuid4().hex[:6]}"),
        "tipoParteId": str(part["tipoParteId"]) if part.get("tipoParteId") is not None else None,
        "tipoParteDescripcion": part.get("tipoParteDescripcion") or part.get("name"),
        "categoriaId": part.get("categoriaId"),
        "subCategoriaId": part.get("subCategoriaId"),
        "name": part.get("tipoParteDescripcion") or part.get("name"),
        "qty": part.get("quantity") or part.get("qty") or 1,
        "unitOfMeasure": part.get("unitOfMeasure") or "Pieza",
        "position": part.get("position") or "No aplica",
        "comments": part.get("comments") or part.get("comment"),
        "status": "pendiente",
        "options": [],
        "order": None,
    }


def _normalize_vehicle(vehicle_info: Optional[dict]) -> Optional[dict]:
    if not vehicle_info:
        return None
    return {
        "year": str(vehicle_info.get("year")) if vehicle_info.get("year") is not None else None,
        "maker": vehicle_info.get("maker") or vehicle_info.get("brand"),
        "model": vehicle_info.get("model"),
        "version": vehicle_info.get("version") or vehicle_info.get("trim") or vehicle_info.get("subModel"),
        "engine": vehicle_info.get("engine"),
        "vin": vehicle_info.get("vin"),
        "licensePlate": vehicle_info.get("licensePlate") or vehicle_info.get("license_plate"),
        "serviceOrder": vehicle_info.get("serviceOrder") or vehicle_info.get("service_order"),
        "group_vehicle_id": str(vehicle_info.get("_id")) if vehicle_info.get("_id") else None,
        "vehicle_type": vehicle_info.get("vehicle_type") or vehicle_info.get("vehicleType"),
    }


def _part_request_to_import(pr_doc: dict) -> dict:
    parts = pr_doc.get("partList") or []
    if not parts and pr_doc.get("part"):
        parts = [pr_doc.get("part")]
    pieces = [_normalize_part_to_piece(p, i) for i, p in enumerate(parts)]
    return {
        "vehicle": _normalize_vehicle(pr_doc.get("vehicleInformation")),
        "pieces": pieces,
        "source_part_request_id": str(pr_doc.get("_id")),
        "specific_order_uid": pr_doc.get("specific_order_uid"),
    }


def _assert_import_doc_access(request: Request, doc_type: str, raw_doc: dict) -> None:
    allowed_groups: List[Optional[str]] = []
    allowed_uids: List[Optional[str]] = []
    if doc_type == "mostrador_folio":
        allowed_groups, allowed_uids = _folio_access_scope(
            raw_doc, allow_participant=True, allow_customer=True
        )
    elif doc_type in ("part_request", "part_request_group"):
        allowed_groups.append(raw_doc.get("creatorGroup"))
        allowed_groups.append(raw_doc.get("commissioner_group"))
        for field in ("subscribedSellers", "subscribedFollowers"):
            subscribed = raw_doc.get(field) or []
            if isinstance(subscribed, (list, tuple, set)):
                allowed_groups.extend(subscribed)
        if raw_doc.get("creatorUser"):
            allowed_uids.append(raw_doc.get("creatorUser"))
    elif doc_type == "pending_cart":
        allowed_groups.append(raw_doc.get("group_id"))
        if raw_doc.get("user_uid"):
            allowed_uids.append(raw_doc.get("user_uid"))

    assert_read_any_group_access(
        request,
        allowed_groups,
        allowed_uids=allowed_uids,
        detail="No tienes acceso a este folio.",
    )


def _resolve_import(code: str, *, request: Optional[Request] = None) -> dict:
    from app.repositories import PartRequestRepository as partRequestRepository
    from app.repositories import PendingCartRepository as pendingCartRepository

    if not code:
        raise HTTPException(status_code=400, detail="code is required")
    code = code.strip()

    # 1) Mostrador folio (short human code, then share token)
    doc = folioRepository.find_by_folio_code(code) or folioRepository.find_by_folio_code(code.upper())
    if doc:
        if request is not None:
            _assert_import_doc_access(request, "mostrador_folio", doc)
        return {"type": "mostrador_folio", "data": _hydrate(doc)}
    doc = folioRepository.find_by_share_token(code)
    if doc:
        if request is not None:
            _assert_import_doc_access(request, "mostrador_folio", doc)
        return {"type": "mostrador_folio", "data": _hydrate(doc)}

    # 2) By ObjectId: a marketplace PartRequest or a buyer pending_cart
    is_object_id = ObjectId.is_valid(code)
    if is_object_id:
        pr = partRequestRepository.find_one_by_id(code)
        if pr:
            if request is not None:
                _assert_import_doc_access(request, "part_request", pr)
            return {"type": "part_request", "data": _part_request_to_import(pr)}
        cart = pendingCartRepository.find_by_id(code)
        if cart:
            if request is not None:
                _assert_import_doc_access(request, "pending_cart", cart)
            pieces = [_normalize_part_to_piece(p, i) for i, p in enumerate(cart.get("part_list") or [])]
            return {"type": "pending_cart", "data": {
                "vehicle": None,
                "vehicle_id": cart.get("vehicle_id"),
                "pieces": pieces,
            }}

    # 3) A group of marketplace requests sharing a specific_order_uid
    grouped = list(partRequestRepository.find_by_specific_order_uid(code))
    if grouped:
        pieces: List[dict] = []
        vehicle = None
        for pr in grouped:
            if request is not None:
                _assert_import_doc_access(request, "part_request_group", pr)
            imported = _part_request_to_import(pr)
            vehicle = vehicle or imported.get("vehicle")
            pieces.extend(imported["pieces"])
        return {"type": "part_request_group", "data": {
            "vehicle": vehicle,
            "pieces": pieces,
            "specific_order_uid": code,
        }}

    raise HTTPException(status_code=404, detail="No request found for that code")


def resolve_import(code: str) -> dict:
    """
    'Existente' import resolver. Detects what a folio code / QR payload refers to and
    returns a normalized envelope { type, data }: a Mostrador folio, a buyer
    pending_cart, or a marketplace PartRequest (single or grouped by specific_order_uid).
    """
    return _resolve_import(code)


def resolve_import_for_request(code: str, request: Request) -> dict:
    """Authorized import resolver: verifies read access against unstripped owner fields per record."""
    if not is_super_admin_request(request):
        require_authenticated_uid(request)
    return _resolve_import(code, request=request)
