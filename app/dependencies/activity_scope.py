"""Server-side scope resolution and strict authz checks for /actividad routes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import HTTPException, Request, status

from app.authz import grant_keys as g
from app.dependencies import group_auth
from app.repositories import ActivityRepository as activity_repo
from app.repositories import GroupRepository as group_repo
from app.repositories import UserRepository as user_repo
from app.schemas.Activity import ACTIVITY_VIEWS, ActivitySettings
from app.services import authz

_VIEW_LABELS: Dict[str, str] = {
    "compra": "Comprando",
    "venta": "Vendiendo",
    "comision": "Comisionando",
    "callcenter": "Call center",
}


@dataclass(frozen=True)
class ActivityScope:
    caller_uid: str
    group_id: str
    is_owner: bool
    is_super_admin: bool
    all_records: bool
    amounts: bool
    market: bool
    prices: bool
    offered_views: List[Dict[str, Any]]
    offered_view_keys: FrozenSet[str]
    default_view: str
    effective_settings: ActivitySettings
    store_name: str
    owner_name: str
    is_commissioner: bool
    is_callcenter: bool
    group_type: Optional[int]


def _resolve_owner_name(group_doc: Optional[Dict[str, Any]]) -> str:
    if not group_doc:
        return ""
    owner_uid = group_doc.get("owner")
    if not owner_uid:
        return ""
    user_doc = user_repo.find_one({"uid": str(owner_uid)})
    if not user_doc:
        return ""
    first = str(user_doc.get("name") or "").strip()
    last = str(user_doc.get("lastName") or "").strip()
    if last and last not in first:
        return f"{first} {last}".strip()
    return first


def _build_offered_views(
    *,
    group_id: str,
    group_type: Optional[int],
    is_commissioner: bool,
    is_callcenter: bool,
    is_super_admin: bool,
    grants: FrozenSet[str],
    market: bool,
    market_enabled: bool,
    all_records: bool,
) -> tuple[List[Dict[str, Any]], str]:
    has_buy = activity_repo.has_any_records(group_id, "buy")
    has_sell = activity_repo.has_any_records(group_id, "sell")

    can_commissioner = is_commissioner and (
        is_super_admin or g.REPORTS_VIEW_COMMISSIONER in grants
    )
    can_callcenter = is_callcenter and (
        is_super_admin or g.REPORTS_VIEW_CALLCENTER in grants
    )

    if is_callcenter and not has_buy and not has_sell:
        offer_compra = False
        offer_venta = False
    else:
        offer_compra = has_buy or (not is_callcenter and not has_sell and group_type == 2)
        offer_venta = has_sell or (not is_callcenter and not has_buy and group_type != 2)

    market_tab = ["mercado"] if (market and market_enabled) else []
    views: List[Dict[str, Any]] = []

    if offer_compra:
        views.append(
            {
                "key": "compra",
                "label": _VIEW_LABELS["compra"],
                "tabs": ["resumen", "historial", *market_tab],
                "summary_line": "",
            }
        )
    if offer_venta:
        views.append(
            {
                "key": "venta",
                "label": _VIEW_LABELS["venta"],
                "tabs": ["resumen", "historial", *market_tab],
                "summary_line": "",
            }
        )
    if can_commissioner:
        views.append(
            {
                "key": "comision",
                "label": _VIEW_LABELS["comision"],
                "tabs": ["resumen", "historial", "red"],
                "summary_line": "",
            }
        )
    if can_callcenter:
        cc_tabs = ["resumen", "historial", "tiendas"]
        if all_records:
            cc_tabs.append("equipo")
        views.append(
            {
                "key": "callcenter",
                "label": _VIEW_LABELS["callcenter"],
                "tabs": cc_tabs,
                "summary_line": "",
            }
        )

    offered_keys = {v["key"] for v in views}
    if is_callcenter and "callcenter" in offered_keys:
        default_view = "callcenter"
    elif group_type == 2 and "compra" in offered_keys:
        default_view = "compra"
    elif "venta" in offered_keys:
        default_view = "venta"
    elif views:
        default_view = views[0]["key"]
    else:
        default_view = "compra" if group_type == 2 else "venta"

    return views, default_view


def resolve_activity_scope(request: Request) -> ActivityScope:
    """Resolve and enforce the strict §4.4 authz & kill-switch check chain."""
    # 1. Authenticate caller (401)
    caller_uid = authz.caller_uid(request)

    # 2. Validate GroupSelected (400)
    group_id = authz.selected_group(request)

    try:
        group_doc = group_repo.find_by_id(group_id) or {}
    except InvalidId as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La tienda seleccionada no es válida.",
        ) from exc

    is_super_admin = group_auth.is_super_admin_request(request)

    # 3. Authorize group membership BEFORE kill switch so non-members cannot probe pilot stores (403)
    if not is_super_admin:
        if not group_auth.user_belongs_to_group(caller_uid, group_id, group_doc=group_doc):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes acceso a esta tienda.",
            )

    # 4. Evaluate kill switch (404 actividad_disabled)
    effective_settings = activity_repo.resolve_effective_settings(group_id)
    if not effective_settings.enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "actividad_disabled",
                "message": "Actividad no está disponible por ahora.",
            },
        )

    store_name = str(group_doc.get("name") or "").strip()
    owner_name = _resolve_owner_name(group_doc)

    # 5. Authorize base grant reports.view (403 missing_grant)
    grants: FrozenSet[str] = frozenset()
    if not is_super_admin:
        grants = frozenset(authz.effective_grants(caller_uid, group_id, request))
        if g.REPORTS_VIEW not in grants:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "missing_grant",
                    "owner_name": owner_name,
                    "message": "No tienes acceso a la actividad de la tienda",
                },
            )

    is_owner = True if is_super_admin else group_auth.is_group_owner(caller_uid, group_id, group_doc=group_doc)
    all_records = is_super_admin or (g.REPORTS_VIEW_ALL in grants)
    amounts = is_super_admin or (g.REPORTS_VIEW_AMOUNTS in grants)
    market = is_super_admin or (g.REPORTS_VIEW_MARKET in grants)
    prices = is_super_admin or (g.PRICES_VIEW in grants)

    is_commissioner = bool(group_doc.get("is_commissioner"))
    is_callcenter = bool(group_doc.get("is_callcenter"))
    raw_type = group_doc.get("type")
    group_type = int(raw_type) if isinstance(raw_type, int) and not isinstance(raw_type, bool) else None

    offered_views, default_view = _build_offered_views(
        group_id=group_id,
        group_type=group_type,
        is_commissioner=is_commissioner,
        is_callcenter=is_callcenter,
        is_super_admin=is_super_admin,
        grants=grants,
        market=market,
        market_enabled=bool(effective_settings.market_enabled),
        all_records=all_records,
    )

    return ActivityScope(
        caller_uid=caller_uid,
        group_id=group_id,
        is_owner=is_owner,
        is_super_admin=is_super_admin,
        all_records=all_records,
        amounts=amounts,
        market=market,
        prices=prices,
        offered_views=offered_views,
        offered_view_keys=frozenset(v["key"] for v in offered_views),
        default_view=default_view,
        effective_settings=effective_settings,
        store_name=store_name,
        owner_name=owner_name,
        is_commissioner=is_commissioner,
        is_callcenter=is_callcenter,
        group_type=group_type,
    )


def validate_vista(scope: ActivityScope, vista: str) -> str:
    """Validate `vista` query param against valid views (400) and offered views (403)."""
    if vista not in ACTIVITY_VIEWS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Vista no válida.",
        )
    if vista not in scope.offered_view_keys:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes acceso a esta vista de actividad.",
        )
    return vista


def validate_object_id_param(value: str, label: str = "id") -> str:
    raw = str(value or "").strip()
    if not ObjectId.is_valid(raw):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} inválido.",
        )
    return raw
