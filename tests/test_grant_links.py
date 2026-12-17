"""Every grant must control exactly the API sections registered for it in
app/authz/grant_sections.py: allowed with the grant, denied without it.

Each test drives the real endpoint/service code; only storage and the caller's grants are
faked. `test_every_api_grant_has_a_link_test` fails when a check is added to the registry
without a test here.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.authz import grant_keys as g
from app.authz.grant_sections import GRANT_SECTIONS, api_keys
from app.services import authz

GID = str(ObjectId())
# Grants whose API links are proven below; must equal the API entries of the registry.
TESTED_API_KEYS = {
    g.WHATSAPP_CREATE_DRAFT,
    g.TEAM_INVITE,
    g.TEAM_ASSIGN_ROLES,
    g.DELIVERIES_PERFORM,
    g.ORDERS_CHANGE_STATUS,
    g.WHATSAPP_VIEW_USAGE,
    g.WHATSAPP_REQUEST_CREDITS,
    g.OFFERS_VIEW_INCOMING,
    g.REPORTS_VIEW,
    g.REPORTS_VIEW_ALL,
    g.REPORTS_VIEW_AMOUNTS,
    g.REPORTS_VIEW_MARKET,
    g.REPORTS_VIEW_COMMISSIONER,
    g.REPORTS_VIEW_CALLCENTER,
    g.PRICES_VIEW,
}


def _request(uid="caller", group=GID):
    req = MagicMock()
    req.state = SimpleNamespace(user={"uid": uid}, groupSelected=group)
    req.headers = {}
    return req


def _grants(*keys):
    return patch.object(authz, "effective_grants", return_value=frozenset(keys))


# ── registry ────────────────────────────────────────────────────────────────

def test_registry_keys_exist_in_catalog():
    assert set(GRANT_SECTIONS) <= set(g.ALL_KEYS)
    for sections in GRANT_SECTIONS.values():
        assert sections and all(s["layer"] in ("api", "app") and s["section"] for s in sections)


def test_app_registry_matches_client_grant_sections():
    # Mirrors GRANT_SECTIONS in eassymo-2.0-client src/common/auth/grant-capabilities.ts,
    # whose links are proven by grant-sections.test.tsx.
    app_keys = {k for k, ss in GRANT_SECTIONS.items() if any(s["layer"] == "app" for s in ss)}
    assert app_keys == {
        g.REQUESTS_CREATE, g.STORE_EDIT_PROFILE, g.ORDERS_VIEW, g.DELIVERIES_PERFORM,
        g.REQUESTS_VIEW, g.OFFERS_VIEW_INCOMING, g.TEAM_ASSIGN_ROLES,
        g.TEAM_VIEW, g.REPORTS_VIEW, g.RELATIONSHIPS_MANAGE, g.NETWORK_VIEW, g.WHATSAPP_POS_INTAKE,
    }


# ── whatsapp.create_draft ───────────────────────────────────────────────────

KEY = g.WHATSAPP_CREATE_DRAFT


@pytest.mark.parametrize("granted,allowed", [(True, True), (False, False)])
def test_whatsapp_intake_requires_create_draft(granted, allowed):
    from app.services import WhatsappIntakeVerificationService as mod

    with _grants(*([KEY] if granted else [])), \
         patch.object(mod.group_auth, "user_belongs_to_group", return_value=True), \
         patch.object(mod.link_repo, "find", return_value=None):
        if allowed:
            mod.WhatsappIntakeVerificationService._assert_can_use("u", GID)
        else:
            with pytest.raises(HTTPException) as exc:
                mod.WhatsappIntakeVerificationService._assert_can_use("u", GID)
            assert exc.value.status_code == 403


@pytest.mark.parametrize("granted", [True, False])
def test_whatsapp_seller_identity_requires_create_draft(granted):
    from app.services.WhatsappSellerIdentityService import WhatsappSellerIdentityService

    with _grants(*([KEY] if granted else [])):
        assert WhatsappSellerIdentityService._link_allowed({"status": "active", "uid": "u", "group_id": GID}) is granted


def test_whatsapp_link_migration_checks_create_draft():
    from app.services import WhatsappLinkMigrationService as mod

    assert mod.PERMISSION_WHATSAPP_CREATE_DRAFT == KEY
    assert mod.can is authz.can


# ── team.invite ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("granted,status", [(True, 200), (False, 403)])
def test_team_invite_requires_team_invite(granted, status):
    from app.routers import TeamMemberInviteRouter as router
    from app.schemas.TeamMemberInvite import TeamMemberInvite

    invite = TeamMemberInvite(group=GID, role=str(ObjectId()), contact_method="+520000000000")
    role = {"value": "213", "grants": [g.OFFERS_CREATE], "assignable_by_group_admins": True}
    with _grants(*([g.OFFERS_CREATE] + ([g.TEAM_INVITE] if granted else []))), \
         patch.object(authz, "resolve_role_value", return_value="213"), \
         patch.object(authz.RolesRepository, "find_by_value", return_value=role), \
         patch.object(authz.groupRepository, "find_by_id", return_value={"_id": GID, "type": 1}), \
         patch.object(authz.group_auth, "is_group_owner", return_value=False), \
         patch.object(router.teamMemberInviteService, "insert", return_value={"invite_id": "x"}):
        resp = router.insert(_request(), invite)
    assert resp.status_code == status


# ── team.assign_roles ───────────────────────────────────────────────────────

ROLE = {"value": "r_cajero", "grants": [g.OFFERS_CREATE], "assignable_by_group_admins": True, "entity_types": ["1"]}


@pytest.fixture
def assignable_role():
    with patch.object(authz.RolesRepository, "find_by_value", return_value=ROLE), \
         patch.object(authz.groupRepository, "find_by_id", return_value={"_id": GID, "type": 1}), \
         patch.object(authz.group_auth, "is_group_owner", return_value=False), \
         patch("app.dependencies.group_auth.is_group_owner", return_value=False):
        yield


@pytest.mark.parametrize("granted,status", [(True, 200), (False, 403)])
def test_add_role_to_user_requires_assign_roles(assignable_role, granted, status):
    from app.routers import UserRolesRouter as router

    grants = [g.OFFERS_CREATE] + ([g.TEAM_ASSIGN_ROLES] if granted else [])
    with _grants(*grants), patch.object(router.userRolesService, "add_role_to_user", return_value={"ok": True}):
        resp = router.add_role_to_user(_request(), {"user_uid": "member", "role": "r_cajero", "group": GID})
    assert resp.status_code == status


@pytest.mark.parametrize("granted,status", [(True, 200), (False, 403)])
def test_remove_role_requires_assign_roles_for_non_owner(assignable_role, granted, status):
    from app.routers import UserRolesRouter as router

    grants = [g.OFFERS_CREATE] + ([g.TEAM_ASSIGN_ROLES] if granted else [])
    with _grants(*grants), patch.object(router.userRolesService, "remove_role_from_user", return_value={"ok": True}):
        resp = router.remove(_request(), {"user_uid": "member", "role": "r_cajero", "group": GID})
    assert resp.status_code == status


@pytest.mark.parametrize("granted,expected", [(True, ["r_cajero"]), (False, [])])
def test_assignable_roles_list_requires_assign_roles(assignable_role, granted, expected):
    from app.routers import RolesRouter as router

    grants = [g.OFFERS_CREATE] + ([g.TEAM_ASSIGN_ROLES] if granted else [])
    # team.invite is absent, so only team.assign_roles can put the role in the list
    with _grants(*grants), patch.object(router.rolesRepository, "find", return_value=[{**ROLE, "_id": ObjectId()}]):
        resp = router.find(_request(), assignable=True, all=False)
    assert [r["value"] for r in json.loads(resp.body)] == expected


# ── deliveries.perform ──────────────────────────────────────────────────────

DRIVER_ROLE = {"value": "tpl.v.repartidor", "grants": [g.DELIVERIES_PERFORM]}
OTHER_ROLE = {"value": "tpl.v.vendedor", "grants": [g.OFFERS_CREATE]}


def _roles_with(granted):
    return patch.object(authz.RolesRepository, "find", return_value=[DRIVER_ROLE if granted else OTHER_ROLE])


def _user_roles_matching(value):
    """UserRoles.find stub: rows only when the queried role list contains `value`."""
    def find(query):
        roles = (query.get("role") or {}).get("$in", [])
        return [SimpleNamespace(user_uid="driver", role=value)] if value in roles else []
    return find


@pytest.mark.parametrize("granted", [True, False])
def test_delivery_persons_list_follows_deliveries_perform(granted):
    from app.services import DeliveryService as svc

    with _roles_with(granted), \
         patch.object(svc, "_assert_user_in_group"), \
         patch.object(svc.userRolesRepository, "find", side_effect=_user_roles_matching("tpl.v.repartidor")), \
         patch.object(svc.userRepository, "find", return_value=[{"uid": "driver", "name": "Luis"}]):
        result = svc.get_delivery_persons(GID, "caller")
    assert [u["uid"] for u in result] == (["driver"] if granted else [])


@pytest.mark.parametrize("granted", [True, False])
def test_assign_delivery_follows_deliveries_perform(granted):
    from app.services import DeliveryService as svc

    with _roles_with(granted), \
         patch.object(svc.userRolesRepository, "find", side_effect=_user_roles_matching("tpl.v.repartidor")):
        if granted:
            assert svc.build_delivery_assignment("group_member", "driver", None, None, GID).user_id == "driver"
        else:
            with pytest.raises(HTTPException) as exc:
                svc.build_delivery_assignment("group_member", "driver", None, None, GID)
            assert exc.value.status_code == 404


@pytest.mark.parametrize("granted", [True, False])
def test_my_deliveries_follow_deliveries_perform(granted):
    from app.services import DeliveryService as svc

    with _roles_with(granted), \
         patch.object(svc.userRolesRepository, "find", side_effect=_user_roles_matching("tpl.v.repartidor")), \
         patch.object(svc, "_fetch_orders_for_delivery", return_value=[]):
        if granted:
            assert svc.get_my_orders("driver", None) == []
        else:
            with pytest.raises(HTTPException) as exc:
                svc.get_my_orders("driver", None)
            assert exc.value.status_code == 403


@pytest.mark.parametrize("granted", [True, False])
def test_invite_eligibility_follows_deliveries_perform(granted):
    from app.services import DeliveryService as svc

    with _roles_with(granted), \
         patch.object(svc.userRolesRepository, "find", side_effect=_user_roles_matching("tpl.v.repartidor")):
        assert svc._user_has_delivery_role_in_group("driver", GID) is granted


# ── deliveries.perform + orders.change_status on POST /order/change-status ─

@pytest.mark.parametrize("grants,restricted", [
    ({g.DELIVERIES_PERFORM}, True),
    ({g.DELIVERIES_PERFORM, g.ORDERS_CHANGE_STATUS}, False),
    ({g.ORDERS_CHANGE_STATUS}, False),
])
def test_change_status_restriction_follows_grants(grants, restricted):
    from app.routers import OrderRouter

    req = SimpleNamespace(state=SimpleNamespace(groupSelected=GID), headers={})
    with _grants(*grants):
        assert OrderRouter._is_delivery_restricted_caller(req, {"uid": "u"}) is restricted


# ── whatsapp.view_usage / whatsapp.request_credits on /whatsapp/usage ──────

@pytest.mark.parametrize("key,call", [
    (g.WHATSAPP_VIEW_USAGE, lambda r, req: r.get_by_seller(req, GID)),
    (g.WHATSAPP_REQUEST_CREDITS, lambda r, req: r.create_credit_request(req, r.CreditRequestIn(), GID)),
])
@pytest.mark.parametrize("granted", [True, False])
def test_usage_endpoints_follow_their_grant(key, call, granted):
    from app.routers import WhatsappUsageRouter as r

    req = _request()
    with _grants(*([key] if granted else [g.WHATSAPP_POS_INTAKE])), \
         patch.object(r, "usage_service"), patch.object(r, "usage_repo") as repo, \
         patch.object(r, "userRepository"), patch.object(r, "groupRepository"), patch.object(r, "notifier"):
        repo.by_seller.return_value = []
        repo.find_pending_credit_request.return_value = {"id": "x"}
        assert (call(r, req).status_code == 200) is granted


@pytest.mark.parametrize("held,allowed", [
    (g.OFFERS_VIEW_INCOMING, True),
    (g.OFFERS_VIEW_ALL, True),
    (g.WHATSAPP_POS_INTAKE, False),
])
def test_buyer_route_follows_offers_grant(held, allowed):
    from app.routers import PartRequestRouter as r

    with _grants(held), patch.object(r.partRequestService, "get_buyer_route", return_value={"km": 1.0, "min": 2, "polyline": None}):
        assert (r.buyer_route(_request(), str(ObjectId())).status_code == 200) is allowed


# ── completeness ────────────────────────────────────────────────

def test_every_api_grant_has_a_link_test():
    assert TESTED_API_KEYS == api_keys()


def test_change_status_restriction_cannot_be_dodged_by_header():
    """A template repartidor omits or swaps the GroupSelected header: the order's seller group still decides."""
    from app.routers import OrderRouter

    seller = str(ObjectId())
    req = SimpleNamespace(state=SimpleNamespace(groupSelected=None), headers={})
    grants_by_group = {seller: frozenset({g.DELIVERIES_PERFORM})}
    with patch.object(OrderRouter, "_order_seller_group", return_value=seller), \
         patch.object(authz, "effective_grants", side_effect=lambda uid, gid, r=None: grants_by_group.get(gid, frozenset())):
        assert OrderRouter._is_delivery_restricted_caller(req, {"uid": "driver"}, "order-1") is True


# ── actividad grants (reports.* + prices.view) ──────────────────────────────

def _build_actividad_app(uid="member-1", group_id=GID):
    from fastapi import FastAPI, Request
    from app.routers import ActivityRouter

    app = FastAPI()

    @app.middleware("http")
    async def inject(request: Request, call_next):
        request.state.user = {"uid": uid}
        request.state.groupSelected = group_id
        return await call_next(request)

    app.include_router(ActivityRouter.activityRouter)
    return app


def _actividad_patches(grants, *, actor_uid="member-1", is_commissioner=True, is_callcenter=True):
    from contextlib import ExitStack
    from datetime import datetime, timezone
    from app.dependencies import activity_scope as scope_mod
    from app.schemas.Activity import ActivitySettings
    from app.services.activity import read_service as rs_mod

    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    rec_sell = {
        "_id": "sell:req1:" + GID,
        "side": "sell",
        "group_id": GID,
        "counterpart_group_id": str(ObjectId()),
        "counterpart_name": "Taller Test",
        "source": "marketplace",
        "request_id": "req1",
        "outcome": "lost_price",
        "part": {"name": "Balatas", "categoria_id": 1, "categoria_name": "Frenos", "quantity": 1},
        "vehicle": {"maker": "Nissan", "model": "Versa", "year": "2020"},
        "your_unit_price": 800.0,
        "has_price": True,
        "winning_unit_price": 650.0,
        "winning_brand": "Bosch",
        "winning_delivery": "hoy",
        "other_prices": [650.0, 720.0, 900.0],
        "other_offers_count": 3,
        "quotes_count": 4,
        "your_rank": 3,
        "amount": 800.0,
        "actor_uid": actor_uid,
        "actor_name": "Agente",
        "delivery": {"failures": 0},
        "created_at": now,
        "updated_at": now,
    }
    rec_cc = {
        "_id": "cc:off1",
        "side": "callcenter",
        "group_id": GID,
        "counterpart_group_id": None,
        "counterpart_name": "",
        "store_group_id": str(ObjectId()),
        "store_name": "Refacciones Sur",
        "source": "marketplace",
        "offer_id": "off1",
        "outcome": "sold",
        "part": {"name": "Filtro", "categoria_id": 2, "categoria_name": "Motor", "quantity": 1},
        "vehicle": {"maker": "VW", "model": "Jetta", "year": "2019"},
        "your_unit_price": 300.0,
        "has_price": True,
        "amount": 300.0,
        "actor_uid": actor_uid,
        "actor_name": "Agente",
        "delivery": {"failures": 0},
        "created_at": now,
        "updated_at": now,
    }

    stack = ExitStack()
    group_doc = {
        "_id": GID,
        "name": "Mi Tienda",
        "owner": "owner-uid",
        "type": 1,
        "is_commissioner": is_commissioner,
        "is_callcenter": is_callcenter,
        "users": ["owner-uid", "member-1"],
    }
    settings = ActivitySettings(enabled=True, market_enabled=True)

    stack.enter_context(_grants(*grants))
    stack.enter_context(patch.object(scope_mod.group_repo, "find_by_id", return_value=group_doc))
    stack.enter_context(patch.object(scope_mod.group_auth, "user_belongs_to_group", return_value=True))
    stack.enter_context(patch.object(scope_mod.group_auth, "is_group_owner", return_value=False))
    stack.enter_context(patch.object(scope_mod.user_repo, "find_one", return_value={"uid": "owner-uid", "name": "Ramón", "lastName": "Valle"}))
    stack.enter_context(patch.object(scope_mod.activity_repo, "resolve_effective_settings", return_value=settings))
    stack.enter_context(patch.object(scope_mod.activity_repo, "has_any_records", return_value=True))

    def _find_records(flt, **kwargs):
        side = flt.get("side")
        if not side and "$and" in flt:
            for c in flt["$and"]:
                if "side" in c:
                    side = c["side"]
        src = [rec_cc] if side == "callcenter" else [rec_sell]
        actor_filter = flt.get("actor_uid")
        if not actor_filter and "$and" in flt:
            for c in flt["$and"]:
                if "actor_uid" in c:
                    actor_filter = c["actor_uid"]
        if actor_filter:
            src = [r for r in src if r.get("actor_uid") == actor_filter]
        return src

    stack.enter_context(patch.object(rs_mod.repo, "get_read_db", return_value=None))
    stack.enter_context(patch.object(rs_mod.repo, "get_last_projected_at", return_value=now))
    stack.enter_context(patch.object(rs_mod.repo, "has_any_records", return_value=True))
    stack.enter_context(patch.object(rs_mod.repo, "find_records", side_effect=_find_records))
    stack.enter_context(patch.object(rs_mod.repo, "count_records", side_effect=lambda flt, **kw: len(_find_records(flt))))
    stack.enter_context(patch.object(rs_mod.repo, "find_record_by_id", side_effect=lambda rid: rec_cc if rid == rec_cc["_id"] else rec_sell))
    stack.enter_context(patch.object(rs_mod.repo, "get_market_doc", return_value={
        "_id": f"{GID}:sell:30", "group_id": GID, "side": "sell", "days": 30,
        "status": "ok", "zone_stores_count": 6, "radius_km": 15, "by_categoria": [], "computed_at": now,
    }))
    return stack


@pytest.mark.parametrize("granted,status", [(True, 200), (False, 403)])
def test_reports_view_controls_actividad_access(granted, status):
    from tests.asgi_client import AsgiClient

    client = AsgiClient(_build_actividad_app())
    grants = [g.REPORTS_VIEW] if granted else [g.OFFERS_CREATE]
    with _actividad_patches(grants):
        res = client.get("/actividad/status")
    assert res.status_code == status


@pytest.mark.parametrize("granted,status", [(True, 200), (False, 403)])
def test_reports_view_market_controls_mercado_route(granted, status):
    from tests.asgi_client import AsgiClient

    client = AsgiClient(_build_actividad_app())
    grants = [g.REPORTS_VIEW] + ([g.REPORTS_VIEW_MARKET] if granted else [])
    with _actividad_patches(grants):
        res = client.get("/actividad/mercado?vista=venta&days=30")
    assert res.status_code == status


@pytest.mark.parametrize("granted,status", [(True, 200), (False, 403)])
def test_reports_view_commissioner_controls_red_route(granted, status):
    from tests.asgi_client import AsgiClient

    client = AsgiClient(_build_actividad_app())
    grants = [g.REPORTS_VIEW] + ([g.REPORTS_VIEW_COMMISSIONER] if granted else [])
    with _actividad_patches(grants):
        res = client.get("/actividad/red?vista=comision&kind=talleres&days=30")
    assert res.status_code == status


@pytest.mark.parametrize("granted,status", [(True, 200), (False, 403)])
def test_reports_view_callcenter_controls_tiendas_route(granted, status):
    from tests.asgi_client import AsgiClient

    client = AsgiClient(_build_actividad_app())
    grants = [g.REPORTS_VIEW] + ([g.REPORTS_VIEW_CALLCENTER] if granted else [])
    with _actividad_patches(grants):
        res = client.get("/actividad/tiendas?vista=callcenter&days=30")
    assert res.status_code == status


@pytest.mark.parametrize("granted,status", [(True, 200), (False, 403)])
def test_reports_view_all_controls_equipo_and_other_actor_records(granted, status):
    from tests.asgi_client import AsgiClient

    client = AsgiClient(_build_actividad_app(uid="member-1"))
    grants = [g.REPORTS_VIEW, g.REPORTS_VIEW_CALLCENTER] + ([g.REPORTS_VIEW_ALL] if granted else [])
    with _actividad_patches(grants, actor_uid="other-member"):
        equipo_res = client.get("/actividad/equipo?vista=callcenter&days=30")
        detail_res = client.get(f"/actividad/records/sell:req1:{GID}?vista=venta")
    assert equipo_res.status_code == status
    assert detail_res.status_code == (200 if granted else 404)


@pytest.mark.parametrize("granted", [True, False])
def test_reports_view_amounts_controls_money_totals(granted):
    from tests.asgi_client import AsgiClient

    client = AsgiClient(_build_actividad_app())
    grants = [g.REPORTS_VIEW, g.REPORTS_VIEW_ALL] + ([g.REPORTS_VIEW_AMOUNTS] if granted else [])
    with _actividad_patches(grants):
        res = client.get("/actividad/resumen?vista=venta&days=30")
    assert res.status_code == 200
    body = res.json()["body"]
    assert (body["amounts"] is not None) is granted


@pytest.mark.parametrize("granted", [True, False])
def test_prices_view_controls_unit_prices_in_actividad(granted):
    from tests.asgi_client import AsgiClient

    client = AsgiClient(_build_actividad_app())
    grants = [g.REPORTS_VIEW, g.REPORTS_VIEW_ALL] + ([g.PRICES_VIEW] if granted else [])
    with _actividad_patches(grants):
        res = client.get(f"/actividad/records/sell:req1:{GID}?vista=venta")
    assert res.status_code == 200
    body = res.json()["body"]
    assert ("your_unit_price" in body["record"]) is granted
    assert (body["comparison"] is not None) is granted
