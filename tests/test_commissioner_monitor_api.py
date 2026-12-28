"""ASGI & service tests for Commissioner Monitor, Add Network Sellers, Reject Offer, and Hardened Reminders."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException, Request

from app.dependencies import group_auth
from app.routers import CommissionerRoutes, PartRequestRouter
from app.schemas.Offer import OfferStatus
from app.services import CommissionerService, PartRequestService, SellerReachService
from app.services.SellerReachService import Limits, SellerReachError
from tests.asgi_client import AsgiClient


OID_COMM = str(ObjectId())
OID_WORKSHOP = str(ObjectId())
OID_FOREIGN = str(ObjectId())
OID_SELLER_BUYER = str(ObjectId())
OID_SELLER_COMM_1 = str(ObjectId())
OID_SELLER_COMM_2 = str(ObjectId())
OID_SELLER_OUTSIDE = str(ObjectId())
OID_REQUEST = str(ObjectId())
OID_REQUEST_SIB = str(ObjectId())
OID_OFFER_1 = str(ObjectId())
OID_OFFER_SELECTED = str(ObjectId())


def _build_app(router, user_state=None, group_selected=None):
    app = FastAPI()

    @app.middleware("http")
    async def inject_state(request: Request, call_next):
        if user_state is not None:
            request.state.user = user_state
        if group_selected is not None:
            request.state.groupSelected = group_selected
        return await call_next(request)

    app.include_router(router)
    return app


def _comm_group_doc(gid=OID_COMM, name="AutoPartes Ramirez", is_commissioner=True):
    return {
        "_id": ObjectId(gid),
        "name": name,
        "city": "Guadalajara",
        "state": "Jalisco",
        "is_commissioner": is_commissioner,
        "group_store_type": 1,
        "owner": "u-comm",
    }


def _store_doc(gid, name, city="Zapopan"):
    return {
        "_id": ObjectId(gid),
        "name": name,
        "city": city,
        "state": "Jalisco",
        "is_commissioner": False,
        "group_store_type": 1,
        "owner": "u-seller",
    }


def _part_request_doc(
    *,
    req_id=OID_REQUEST,
    created_ago_min=40,
    last_widened_ago_min=None,
    last_reminder_ago_min=None,
    commissioner_group=OID_COMM,
    subscribed_sellers=None,
    commissioner_added=None,
    status_val="Created",
):
    now = datetime.now(timezone.utc)
    doc = {
        "_id": ObjectId(req_id),
        "specific_order_uid": "spec-mon-1",
        "creatorUser": "u-buyer",
        "creatorGroup": OID_WORKSHOP,
        "commissioner_group": commissioner_group,
        "subscribedSellers": list(subscribed_sellers if subscribed_sellers is not None else [OID_SELLER_BUYER]),
        "subscribedFollowers": [],
        "commissioner_added_sellers": list(commissioner_added or []),
        "vehicleId": "veh-1",
        "part": {"tipoParteDescripcion": "Filtro de aire", "amount": 1, "unitOfMeasure": "Pieza"},
        "vehicleInformation": {
            "group": OID_WORKSHOP,
            "user": "u-buyer",
            "maker": "Volkswagen",
            "model": "Jetta",
            "subModel": "Trendline",
            "year": "2015",
        },
        "status": status_val,
        "isActive": True,
        "createdAt": now - timedelta(minutes=created_ago_min),
        "updatedAt": now - timedelta(minutes=created_ago_min),
    }
    if last_widened_ago_min is not None:
        doc["last_widened_at"] = now - timedelta(minutes=last_widened_ago_min)
    if last_reminder_ago_min is not None:
        doc["last_reminder_at"] = now - timedelta(minutes=last_reminder_ago_min)
    return doc


def _offer_doc(offer_id=OID_OFFER_1, group_id=OID_SELLER_COMM_1, price=520.0, status_val=OfferStatus.pending_approval.value):
    return {
        "_id": offer_id,
        "request_id": OID_REQUEST,
        "user_uid": "u-seller",
        "group_id": group_id,
        "brand": "BOSCH",
        "code": "0 986 494 702",
        "guarantee": "12 meses",
        "price": price,
        "unit_of_measure": "Pieza",
        "internalComments": "",
        "publicComments": "",
        "status": status_val,
        "createdAt": datetime.now(timezone.utc) - timedelta(minutes=5),
    }


def _allow_group(monkeypatch, allowed_group):
    def fake_require(request):
        user = getattr(request.state, "user", None)
        gid = getattr(request.state, "groupSelected", None)
        if not user or not gid:
            raise HTTPException(status_code=401, detail="No autenticado")
        return str(gid)

    def fake_assert_read(request, target_gid):
        user = getattr(request.state, "user", None)
        gid = getattr(request.state, "groupSelected", None)
        if not user:
            raise HTTPException(status_code=401, detail="No autenticado")
        if str(gid) != str(target_gid) or str(gid) != str(allowed_group):
            raise HTTPException(status_code=403, detail="No autorizado")
        return str(gid)

    monkeypatch.setattr(group_auth, "require_group_membership_from_header", fake_require)
    monkeypatch.setattr(group_auth, "assert_read_group_access", fake_assert_read)


# ---------------------------------------------------------------------------
# 1. Hardened POST /partRequest/{id}/send-reminder + __store_view stripping
# ---------------------------------------------------------------------------


def test_send_reminder_authz_and_validation(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)

    # 401 unauthenticated
    client_unauth = AsgiClient(_build_app(PartRequestRouter.partRequestRouter))
    res = client_unauth.post(f"/partRequest/{OID_REQUEST}/send-reminder", json={"pending_group_ids": [OID_SELLER_BUYER], "store_name": "Taller"})
    assert res.status_code == 401

    # 400 malformed ObjectId
    client_comm = AsgiClient(_build_app(PartRequestRouter.partRequestRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))
    res = client_comm.post("/partRequest/not-an-oid/send-reminder", json={"pending_group_ids": [], "store_name": "Taller"})
    assert res.status_code == 400

    # 403 foreign tenant
    doc = _part_request_doc(created_ago_min=20)
    client_foreign = AsgiClient(_build_app(PartRequestRouter.partRequestRouter, user_state=SimpleNamespace(uid="u-x"), group_selected=OID_FOREIGN))
    with patch.object(PartRequestService.partRequestRepository, "find_one_by_id", return_value=doc):
        res = client_foreign.post(f"/partRequest/{OID_REQUEST}/send-reminder", json={"pending_group_ids": [OID_SELLER_BUYER], "store_name": "X"})
    assert res.status_code == 403


def test_send_reminder_shared_15m_and_60m_between_buyer_and_commissioner(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)
    client_comm = AsgiClient(_build_app(PartRequestRouter.partRequestRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))

    # 409 before 15 minutes
    early_doc = _part_request_doc(created_ago_min=10)
    with patch.object(PartRequestService.partRequestRepository, "find_one_by_id", return_value=early_doc):
        res = client_comm.post(f"/partRequest/{OID_REQUEST}/send-reminder", json={"pending_group_ids": [OID_SELLER_BUYER], "store_name": "AutoPartes"})
    assert res.status_code == 409

    # 403 when an unsubscribed store is passed in pending_group_ids
    ready_doc = _part_request_doc(created_ago_min=20)
    with patch.object(PartRequestService.partRequestRepository, "find_one_by_id", return_value=ready_doc):
        res_unsub = client_comm.post(
            f"/partRequest/{OID_REQUEST}/send-reminder",
            json={"pending_group_ids": [OID_SELLER_BUYER, OID_SELLER_OUTSIDE], "store_name": "AutoPartes"},
        )
    assert res_unsub.status_code == 403

    # 200 after 15 minutes for commissioner with subscribed sellers (store_name derived from DB)
    with patch.object(PartRequestService.partRequestRepository, "find_one_by_id", return_value=ready_doc), \
         patch.object(PartRequestService.partRequestRepository, "edit_part_request") as edit_mock, \
         patch.object(PartRequestService, "__format_part_request", return_value={"_id": OID_REQUEST}), \
         patch("app.repositories.GroupRepository.find_by_id", return_value={"name": "Taller DB"}), \
         patch("app.services.notification_fanout.fanout_part_request_reminder", return_value=1) as fanout:
        res = client_comm.post(
            f"/partRequest/{OID_REQUEST}/send-reminder",
            json={"pending_group_ids": [OID_SELLER_BUYER], "store_name": "Spoofed"},
        )
    assert res.status_code == 200
    assert fanout.call_args.kwargs["pending_group_ids"] == [OID_SELLER_BUYER]
    assert fanout.call_args.kwargs["store_name"] == "Taller DB"
    edit_mock.assert_called_once()

    # 409 for buyer 5 minutes after commissioner sent reminder (shared 60m cooldown)
    client_buyer = AsgiClient(_build_app(PartRequestRouter.partRequestRouter, user_state=SimpleNamespace(uid="u-buyer"), group_selected=OID_WORKSHOP))
    cooled_doc = _part_request_doc(created_ago_min=40, last_reminder_ago_min=5)
    with patch.object(PartRequestService.partRequestRepository, "find_one_by_id", return_value=cooled_doc):
        res = client_buyer.post(f"/partRequest/{OID_REQUEST}/send-reminder", json={"pending_group_ids": [OID_SELLER_BUYER], "store_name": "Taller"})
    assert res.status_code == 409


def test_store_view_strips_commissioner_added_sellers_for_regular_seller():
    raw_part = {
        "_id": OID_REQUEST,
        "subscribedSellers": [OID_SELLER_BUYER, OID_SELLER_COMM_1],
        "commissioner_added_sellers": [OID_SELLER_COMM_1, OID_SELLER_COMM_2],
    }
    stripped = PartRequestService.__store_view(raw_part, OID_SELLER_BUYER)
    assert stripped["subscribedSellers"] == [OID_SELLER_BUYER]
    assert stripped["commissioner_added_sellers"] == []

    own_comm_seller = PartRequestService.__store_view(raw_part, OID_SELLER_COMM_1)
    assert own_comm_seller["commissioner_added_sellers"] == [OID_SELLER_COMM_1]


# ---------------------------------------------------------------------------
# 2. GET /commissioner/{id}/monitor & /{part_request_id}
# ---------------------------------------------------------------------------


def test_monitor_endpoints_authz_401_400_403(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)

    # 401 unauthenticated
    c_unauth = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter))
    assert c_unauth.get(f"/commissioner/{OID_COMM}/monitor").status_code == 401
    assert c_unauth.get(f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}").status_code == 401

    # 400 malformed OID
    c_comm = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))
    assert c_comm.get("/commissioner/bad-oid/monitor").status_code == 400
    assert c_comm.get(f"/commissioner/{OID_COMM}/monitor/bad-oid").status_code == 400

    # 403 foreign commissioner
    c_foreign = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter, user_state=SimpleNamespace(uid="u-x"), group_selected=OID_FOREIGN))
    assert c_foreign.get(f"/commissioner/{OID_COMM}/monitor").status_code == 403

    # 403 when part_request belongs to a different commissioner
    other_req = _part_request_doc(commissioner_group=OID_FOREIGN)
    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=other_req):
        res = c_comm.get(f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}")
    assert res.status_code == 403


def test_monitor_detail_returns_unredacted_offers_siblings_and_network_pool(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)
    c_comm = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))

    req_doc = _part_request_doc(
        subscribed_sellers=[OID_SELLER_BUYER, OID_SELLER_COMM_1],
        commissioner_added=[OID_SELLER_COMM_1],
    )
    sib_doc = _part_request_doc(req_id=OID_REQUEST_SIB, subscribed_sellers=[OID_SELLER_BUYER])
    sib_doc["part"]["tipoParteDescripcion"] = "Balatas delanteras"
    offer_comm = _offer_doc(OID_OFFER_1, group_id=OID_SELLER_COMM_1, price=520.0)

    comm_lists = [
        {"name": "Comisionables", "groups": [OID_WORKSHOP]},
        {"name": "Mi Red", "groups": [OID_SELLER_COMM_1, OID_SELLER_COMM_2]},
    ]
    groups_docs = [
        _store_doc(OID_WORKSHOP, "Taller El Progreso"),
        _store_doc(OID_SELLER_BUYER, "Refaccionaria del Centro"),
        _store_doc(OID_SELLER_COMM_1, "Autopartes Juarez"),
        _store_doc(OID_SELLER_COMM_2, "Partes Europeas Occidente"),
    ]

    # 200 happy path for monitor list (with autospec=True on partRequestRepository.find!)
    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find", autospec=True, return_value=[req_doc]), \
         patch.object(CommissionerService.offerRepository, "find", return_value=[offer_comm]), \
         patch.object(CommissionerService.groupRepository, "find", return_value=[_store_doc(OID_WORKSHOP, "Taller El Progreso")]):
        list_res = c_comm.get(f"/commissioner/{OID_COMM}/monitor")
    assert list_res.status_code == 200
    assert len(list_res.json()["body"]) == 1
    assert list_res.json()["body"][0]["lowest_price"] == 520.0

    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=req_doc), \
         patch.object(CommissionerService.partRequestRepository, "find", autospec=True, return_value=[req_doc, sib_doc]), \
         patch.object(CommissionerService.offerRepository, "find", side_effect=[[offer_comm], [offer_comm]]), \
         patch.object(CommissionerService.listRepository, "find_by_user_and_group", return_value=comm_lists), \
         patch.object(CommissionerService.groupRepository, "find", return_value=groups_docs), \
         patch.object(SellerReachService, "room", return_value=None), \
         patch.object(SellerReachService, "limits_for", return_value=Limits(50, 2, 20, True)):
        res = c_comm.get(f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}")

    assert res.status_code == 200
    body = res.json()["body"]
    assert body["part_request"]["workshop_name"] == "Taller El Progreso"
    assert len(body["sibling_parts"]) == 2
    assert len(body["stores"]["have_offered"]) == 1
    assert body["stores"]["have_offered"][0]["offer"]["price"] == 520.0
    assert body["stores"]["have_offered"][0]["source"] == "commissioner"
    assert [s["group_id"] for s in body["stores"]["have_not_offered"]] == [OID_SELLER_BUYER]
    # Comisionables (OID_WORKSHOP) and already-subscribed (OID_SELLER_COMM_1) are excluded:
    assert [s["group_id"] for s in body["available_network_sellers"]] == [OID_SELLER_COMM_2]


# ---------------------------------------------------------------------------
# 3. POST /commissioner/{id}/monitor/{part_request_id}/add-sellers
# ---------------------------------------------------------------------------


def test_add_sellers_enforces_30m_cooldown_network_ownership_and_reach_cap(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)
    c_comm = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))

    # 409 cooldown when request is only 20 min old
    early_doc = _part_request_doc(created_ago_min=20)
    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=early_doc):
        res = c_comm.post(f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}/add-sellers", json={"seller_group_ids": [OID_SELLER_COMM_2]})
    assert res.status_code == 409

    # 409 cooldown when request is 60 min old but buyer widened 10 min ago (shared 30m rule!)
    widened_doc = _part_request_doc(created_ago_min=60, last_widened_ago_min=10)
    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=widened_doc):
        res = c_comm.post(f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}/add-sellers", json={"seller_group_ids": [OID_SELLER_COMM_2]})
    assert res.status_code == 409

    # 400 when seller is NOT in commissioner's network
    ready_doc = _part_request_doc(created_ago_min=45)
    comm_lists = [{"name": "Mi Red", "groups": [OID_SELLER_COMM_2]}]
    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=ready_doc), \
         patch.object(CommissionerService.listRepository, "find_by_user_and_group", return_value=comm_lists):
        res = c_comm.post(f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}/add-sellers", json={"seller_group_ids": [OID_SELLER_OUTSIDE]})
    assert res.status_code == 400

    # 409 seller_cap_exceeded when reach cap blocks growth past 20
    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=ready_doc), \
         patch.object(CommissionerService.listRepository, "find_by_user_and_group", return_value=comm_lists), \
         patch.object(CommissionerService.ArmadoraCompatibilityService, "evaluate_bulk", return_value={"compatible": [OID_SELLER_COMM_2], "excluded": []}), \
         patch.object(CommissionerService.SistemasCompatibilityService, "evaluate_bulk_for_car_part", return_value={"compatible": [OID_SELLER_COMM_2], "excluded": []}), \
         patch.object(SellerReachService, "decide", side_effect=SellerReachError("seller_cap_exceeded", "Límite diario alcanzado", {"max_allowed": 20})), \
         patch.object(CommissionerService.partRequestRepository, "edit_part_request") as edit_mock:
        res = c_comm.post(f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}/add-sellers", json={"seller_group_ids": [OID_SELLER_COMM_2]})
    assert res.status_code == 409
    assert res.json().get("code") == "seller_cap_exceeded"
    edit_mock.assert_not_called()


def test_add_sellers_happy_path_persists_provenance_audit_and_fanout(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)
    c_comm = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))

    ready_doc = _part_request_doc(created_ago_min=45, subscribed_sellers=[OID_SELLER_BUYER])
    comm_lists = [{"name": "Mi Red", "groups": [OID_SELLER_COMM_1, OID_SELLER_COMM_2]}]

    with patch.object(CommissionerService.groupRepository, "find_by_id", side_effect=[_comm_group_doc(), _store_doc(OID_WORKSHOP, "Taller El Progreso")]), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=ready_doc), \
         patch.object(CommissionerService.listRepository, "find_by_user_and_group", return_value=comm_lists), \
         patch.object(CommissionerService.ArmadoraCompatibilityService, "evaluate_bulk", return_value={"compatible": [OID_SELLER_COMM_1, OID_SELLER_COMM_2], "excluded": []}), \
         patch.object(CommissionerService.SistemasCompatibilityService, "evaluate_bulk_for_car_part", return_value={"compatible": [OID_SELLER_COMM_1, OID_SELLER_COMM_2], "excluded": []}), \
         patch.object(SellerReachService, "limits_for", return_value=Limits(50, 2, 20, True)), \
         patch.object(SellerReachService, "decide", return_value={"tier": "normal", "day": "2026-12-16", "audience": 3}), \
         patch.object(CommissionerService.partRequestRepository, "edit_part_request") as edit_mock, \
         patch("app.services.notification_fanout.fanout_part_request_to_new_sellers", autospec=True) as fanout:
        res = c_comm.post(
            f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}/add-sellers",
            json={"seller_group_ids": [OID_SELLER_COMM_1, OID_SELLER_COMM_2]},
        )

    assert res.status_code == 200
    body = res.json()["body"]
    assert body["added_seller_ids"] == [OID_SELLER_COMM_1, OID_SELLER_COMM_2]
    set_payload = edit_mock.call_args.args[1]
    assert set_payload["commissioner_added_sellers"] == [OID_SELLER_COMM_1, OID_SELLER_COMM_2]
    assert set(set_payload["subscribedSellers"]) == {OID_SELLER_BUYER, OID_SELLER_COMM_1, OID_SELLER_COMM_2}
    assert "last_widened_at" in set_payload
    assert edit_mock.call_args.kwargs["push"]["change_log"]["action"] == "commissioner_add_sellers"
    fanout.assert_called_once()
    assert fanout.call_args.kwargs["creator_group_name"] == "Taller El Progreso"


def test_add_sellers_rejects_closed_request_and_releases_wide_slot_on_db_error(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)
    c_comm = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))

    # Closed request (isActive=False) returns 409
    closed_doc = _part_request_doc(created_ago_min=45)
    closed_doc["isActive"] = False
    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=closed_doc):
        res = c_comm.post(f"/commissioner/{OID_COMM}/monitor/{OID_REQUEST}/add-sellers", json={"seller_group_ids": [OID_SELLER_COMM_2]})
    assert res.status_code == 409

    # Wide slot released if edit_part_request raises
    ready_doc = _part_request_doc(created_ago_min=45, subscribed_sellers=[OID_SELLER_BUYER])
    comm_lists = [{"name": "Mi Red", "groups": [OID_SELLER_COMM_2]}]
    with patch.object(CommissionerService.groupRepository, "find_by_id", return_value=_comm_group_doc()), \
         patch.object(CommissionerService.partRequestRepository, "find_one_by_id", return_value=ready_doc), \
         patch.object(CommissionerService.listRepository, "find_by_user_and_group", return_value=comm_lists), \
         patch.object(CommissionerService.ArmadoraCompatibilityService, "evaluate_bulk", return_value={"compatible": [OID_SELLER_COMM_2], "excluded": []}), \
         patch.object(CommissionerService.SistemasCompatibilityService, "evaluate_bulk_for_car_part", return_value={"compatible": [OID_SELLER_COMM_2], "excluded": []}), \
         patch.object(SellerReachService, "limits_for", return_value=Limits(50, 2, 20, True)), \
         patch.object(SellerReachService, "decide", return_value={"tier": "wide", "day": "2026-12-16", "audience": 55}), \
         patch.object(SellerReachService, "release") as release_mock, \
         patch.object(CommissionerService.partRequestRepository, "edit_part_request", side_effect=RuntimeError("db down")):
        with pytest.raises(RuntimeError):
            CommissionerService.add_commissioner_network_sellers(OID_COMM, OID_REQUEST, [OID_SELLER_COMM_2])
    release_mock.assert_called_once_with(OID_WORKSHOP, "2026-12-16", OID_REQUEST)


def test_send_reminder_zero_subscribed_does_not_spam_or_burn_cooldown(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)
    c_comm = AsgiClient(_build_app(PartRequestRouter.partRequestRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))

    # Non-list pending_group_ids -> 400
    assert c_comm.post(f"/partRequest/{OID_REQUEST}/send-reminder", json={"pending_group_ids": "not-a-list", "store_name": "X"}).status_code == 400

    # Empty subscribedSellers with unsubscribed pending_group_ids -> 403 (never spams or burns cooldown)
    empty_sub_doc = _part_request_doc(created_ago_min=30, subscribed_sellers=[])
    with patch.object(PartRequestService.partRequestRepository, "find_one_by_id", return_value=empty_sub_doc), \
         patch.object(PartRequestService.partRequestRepository, "edit_part_request") as edit_mock, \
         patch("app.services.notification_fanout.fanout_part_request_reminder") as fanout:
        res = c_comm.post(f"/partRequest/{OID_REQUEST}/send-reminder", json={"pending_group_ids": [OID_SELLER_OUTSIDE], "store_name": "X"})
    assert res.status_code == 403
    fanout.assert_not_called()
    edit_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 4. POST /commissioner/reject-offer
# ---------------------------------------------------------------------------


def test_reject_offer_authz_status_guards_and_happy_path(monkeypatch):
    _allow_group(monkeypatch, OID_COMM)
    c_comm = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter, user_state=SimpleNamespace(uid="u-comm"), group_selected=OID_COMM))
    c_foreign = AsgiClient(_build_app(CommissionerRoutes.commissionerRouter, user_state=SimpleNamespace(uid="u-x"), group_selected=OID_FOREIGN))

    # 400 malformed OID
    assert c_comm.post("/commissioner/reject-offer", json={"offer_id": "bad"}).status_code == 400

    # 403 foreign commissioner
    offer = _offer_doc(OID_OFFER_1, status_val=OfferStatus.pending_approval.value)
    req = _part_request_doc()
    with patch.object(CommissionerService.offerRepository, "find_offer_by_id", return_value=offer), \
         patch.object(CommissionerService.partRequestRepository, "find_by_id", return_value=[req]):
        assert c_foreign.post("/commissioner/reject-offer", json={"offer_id": OID_OFFER_1}).status_code == 403

    # 409 already Selected
    selected_offer = _offer_doc(OID_OFFER_SELECTED, status_val=OfferStatus.selected.value)
    with patch.object(CommissionerService.offerRepository, "find_offer_by_id", return_value=selected_offer), \
         patch.object(CommissionerService.partRequestRepository, "find_by_id", return_value=[req]):
        assert c_comm.post("/commissioner/reject-offer", json={"offer_id": OID_OFFER_SELECTED}).status_code == 409

    # 200 happy path marks Rejected + discarded_by_commissioner
    with patch.object(CommissionerService.offerRepository, "find_offer_by_id", return_value=offer), \
         patch.object(CommissionerService.partRequestRepository, "find_by_id", return_value=[req]), \
         patch.object(CommissionerService.offerService, "edit_offer") as edit_offer:
        res = c_comm.post("/commissioner/reject-offer", json={"offer_id": OID_OFFER_1})
    assert res.status_code == 200
    assert res.json()["body"]["discarded_by_commissioner"] is True
    saved_offer = edit_offer.call_args.args[1]
    assert saved_offer.status == OfferStatus.rejected
    assert saved_offer.discarded_by_commissioner is True
