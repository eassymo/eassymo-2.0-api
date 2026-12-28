"""Coordinator integration & ASGI authorization matrix for Commissioner and Call Center flows."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import FastAPI

from tests.asgi_client import AsgiClient

from app.dependencies import associate_auth, group_auth
from app.factories import NotificationsCreator
from app.routers import (
    CallCenterConnectionRouter,
    CallCenterManagementListRouter,
    CallCenterRouter,
    CommissionerFilterRoutes,
    CommissionerInviteRoutes,
    CommissionerRoutes,
)
from app.schemas.Notification import NotificationType
from app.schemas.Offer import Offer, OfferStatus
from app.services import OfferService, PartRequestService, notification_fanout

CC_ID = str(ObjectId())
STORE_OWN = str(ObjectId())
STORE_FOREIGN = str(ObjectId())
COMM_OWN = str(ObjectId())
COMM_FOREIGN = str(ObjectId())
REQ_ID = str(ObjectId())
OFFER_ID = str(ObjectId())
LIST_ID = str(ObjectId())
CONN_ID = str(ObjectId())
INVITE_ID = str(ObjectId())


def _build_client(user_uid: str | None, member_groups: set[str]):
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request, call_next):
        if user_uid is not None:
            request.state.user = {"uid": user_uid, "email": f"{user_uid}@eassymo.test"}
        return await call_next(request)

    app.include_router(CommissionerRoutes.commissionerRouter)
    app.include_router(CommissionerFilterRoutes.commisionerFilterRouter)
    app.include_router(CommissionerInviteRoutes.commissionerInviteRouter)
    app.include_router(CallCenterRouter.callCenterRouter)
    app.include_router(CallCenterConnectionRouter.callCenterConnectionRouter)
    app.include_router(CallCenterManagementListRouter.callCenterManagementListRouter)
    return AsgiClient(app), member_groups


# ---------------------------------------------------------------------------
# 1. ASGI authz matrix across all 6 associate routers (401, 400, 403, 403-mixed, 200)
# ---------------------------------------------------------------------------


def test_associate_routers_401_unauthenticated(monkeypatch):
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    client, _ = _build_client(None, set())

    assert client.get(f"/commissioner/{COMM_OWN}/offers").status_code == 401
    assert client.get(f"/commissioner-filters/{COMM_OWN}").status_code == 401
    assert client.get(f"/commissioner-invites?commissioner_group_id={COMM_OWN}").status_code == 401
    assert client.get("/callCenter", headers={"groupSelected": CC_ID}).status_code == 401
    assert client.get(f"/callCenterConnection?callcenter_id={CC_ID}").status_code == 401
    assert client.get(f"/callCenterManagementList?callcenter_id={CC_ID}").status_code == 401


def test_associate_routers_400_malformed_object_ids(monkeypatch):
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    client, _ = _build_client("u1", {COMM_OWN, CC_ID, STORE_OWN})

    with patch.object(group_auth, "user_belongs_to_group", return_value=True):
        assert client.get("/commissioner/not-an-oid/offers").status_code == 400
        assert client.get("/commissioner-filters/bad-oid").status_code == 400
        assert client.get("/commissioner-invites/not-an-oid").status_code == 400
        assert client.request("DELETE", "/callCenterConnection/bad-oid").status_code == 400
        assert client.get("/callCenterManagementList/bad-oid").status_code == 400


def test_associate_routers_403_foreign_tenant_and_mixed_records(monkeypatch):
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    client, own = _build_client("u1", {COMM_OWN, CC_ID, STORE_OWN})

    def _belongs(uid, gid):
        return str(gid) in own

    with patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs):
        assert client.get(f"/commissioner/{COMM_FOREIGN}/offers").status_code == 403
        assert client.get(f"/commissioner-filters/{COMM_FOREIGN}").status_code == 403
        assert client.get(f"/callCenterConnection?callcenter_id={STORE_FOREIGN}").status_code == 403
        assert client.get(f"/callCenterManagementList?callcenter_id={STORE_FOREIGN}").status_code == 403

        # Mixed [own, foreign] record batch must fail per-record (never unioned).
        mixed_conns = [
            {"_id": CONN_ID, "callcenter_id": CC_ID, "group_id": STORE_OWN},
            {"_id": str(ObjectId()), "callcenter_id": STORE_FOREIGN, "group_id": COMM_FOREIGN},
        ]
        with patch(
            "app.services.CallCenterConnectionService.find",
            return_value=mixed_conns,
        ):
            r = client.get(f"/callCenterConnection?callcenter_id={CC_ID}")
            assert r.status_code == 403


def test_associate_routers_200_happy_path(monkeypatch):
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    client, own = _build_client("u1", {COMM_OWN, CC_ID, STORE_OWN})

    def _belongs(uid, gid):
        return str(gid) in own

    with (
        patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
        patch("app.services.CommissionerService.get_commissioner_offers", return_value=[]),
        patch(
            "app.services.CommissionerFiltersService.build_commissioner_offer_filters",
            return_value={"min_price": 0, "max_price": 0},
        ),
        patch(
            "app.services.CallCenterConnectionService.find",
            return_value=[{"_id": CONN_ID, "callcenter_id": CC_ID, "group_id": STORE_OWN}],
        ),
        patch(
            "app.services.CallCenterManagementListService.find",
            return_value=[{"_id": LIST_ID, "callcenter_id": CC_ID, "name": "Norte", "groups": [STORE_OWN]}],
        ),
    ):
        assert client.get(f"/commissioner/{COMM_OWN}/offers").status_code == 200
        assert client.get(f"/commissioner-filters/{COMM_OWN}").status_code == 200
        assert client.get(f"/callCenterConnection?callcenter_id={CC_ID}").status_code == 200
        assert client.get(f"/callCenterManagementList?callcenter_id={CC_ID}").status_code == 200


# ---------------------------------------------------------------------------
# 2. Coordinator shared edits: OfferService CC approval coercion + workshop offer_id/decision_key
# ---------------------------------------------------------------------------


def test_offer_service_coerces_callcenter_created_to_pending_approval_and_blocks_unlinked():
    req_mock = MagicMock()
    req_mock.state = MagicMock()
    req_mock.state._state = {"user": {"uid": "cc-agent"}}

    offer_payload = Offer(
        request_id=REQ_ID,
        user_uid="cc-agent",
        group_id=STORE_OWN,
        brand="Brembo",
        guarantee="6 meses",
        price=850.0,
        unit_of_measure="Pieza",
        internalComments="",
        publicComments="",
        status=OfferStatus.created,
        call_center_that_posted_offer={"_id": CC_ID, "name": "CC Central"},
    )
    pr_doc = MagicMock()
    pr_doc.commissioner_group = None

    with (
        patch.object(group_auth, "user_belongs_to_group", return_value=True),
        patch.object(associate_auth, "assert_callcenter_manages_store") as mock_assert_conn,
    ):
        OfferService._enforce_callcenter_offer_rules(offer_payload, pr_doc, req_mock)
        assert offer_payload.status == OfferStatus.pending_approval
        mock_assert_conn.assert_called_once_with(CC_ID, STORE_OWN)

    # Unlinked store raises 403
    from fastapi import HTTPException

    offer_payload.status = OfferStatus.created
    with (
        patch.object(group_auth, "user_belongs_to_group", return_value=True),
        patch.object(
            associate_auth,
            "assert_callcenter_manages_store",
            side_effect=HTTPException(status_code=403, detail="unlinked"),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            OfferService._enforce_callcenter_offer_rules(offer_payload, pr_doc, req_mock)
        assert exc.value.status_code == 403


def test_workshop_approval_notification_carries_offer_id_and_workshop_decision_key():
    n = NotificationsCreator.create_offer_workshop_approval(
        store_name="Refac Norte",
        part_name="Balatas delanteras",
        owner="u-buyer",
        owner_group=STORE_OWN,
        navigate_to_url=f"/offer-viewer/{REQ_ID}",
        meta_data={"offerId": OFFER_ID, "requestId": REQ_ID},
        offer_id=OFFER_ID,
    )
    assert n.type == NotificationType.WORKSHOP_PENDING_APPROVAL
    assert n.decision_key == f"offer:{OFFER_ID}:workshop_approve"
    assert n.metaData["offerId"] == OFFER_ID


def test_callcenter_offer_approval_request_keeps_approve_decision_key_and_callcenter_id():
    n = NotificationsCreator.create_offer_approval_request_notification(
        call_center_name="CC Norte",
        owner="u-store",
        owner_group=STORE_OWN,
        navigate_to_url=f"/offer-creator-v4/{REQ_ID}?action=approve",
        meta_data={"offerId": OFFER_ID, "requestId": REQ_ID},
        offer_id=OFFER_ID,
        callcenter_id=CC_ID,
    )
    assert n.type == NotificationType.OFFER_APPROVAL_REQUEST
    assert n.decision_key == f"offer:{OFFER_ID}:approve"
    assert n.callcenterId == CC_ID
    assert n.callcenterName == "CC Norte"


# ---------------------------------------------------------------------------
# 3. Coordinator shared edits: fanout_callcenter_offer_approved + PartRequestService buyer hiding
# ---------------------------------------------------------------------------


def test_fanout_callcenter_offer_approved_notifies_cc_group_users_directly_with_callcenter_id():
    saved = []

    with (
        patch.object(
            notification_fanout,
            "_users_by_group_ids",
            side_effect=lambda gids: [{"_id": CC_ID, "users": ["agent-2", "agent-3"]}] if gids == [CC_ID] else [],
        ),
        patch(
            "app.repositories.UserRepository.find_all",
            return_value=[{"uid": "agent-1"}, {"uid": "agent-2"}],
        ),
        patch.object(
            notification_fanout,
            "send_notifications_batch",
            side_effect=lambda batch: saved.extend(batch),
        ),
    ):
        notification_fanout.fanout_callcenter_offer_approved(
            offer={
                "_id": OFFER_ID,
                "price": 900,
                "call_center_that_posted_offer": {"_id": CC_ID, "name": "CC Norte"},
            },
            part_request={"_id": REQ_ID, "part": {"tipoParteDescripcion": "Alternador"}},
            approver_group_name="Refac Sur",
        )

    owners = {n.owner for n in saved}
    assert owners == {"agent-1", "agent-2", "agent-3"}
    assert all(n.callcenterId == CC_ID for n in saved)
    assert all(n.type == NotificationType.CALLCENTER_OFFER_APPROVAL_APPROVED for n in saved)


def test_part_request_service_hides_unapproved_callcenter_pending_offers_from_buyer():
    from types import SimpleNamespace

    cc_pending = SimpleNamespace(
        id=OFFER_ID,
        request_id=REQ_ID,
        status=OfferStatus.pending_approval,
        call_center_that_posted_offer=SimpleNamespace(id=CC_ID, name="CC Norte"),
    )
    approved = SimpleNamespace(
        id=str(ObjectId()),
        request_id=REQ_ID,
        status=OfferStatus.created,
        call_center_that_posted_offer=SimpleNamespace(id=CC_ID, name="CC Norte"),
    )
    buyer_req = SimpleNamespace(id=REQ_ID, creatorGroup=STORE_OWN, commissioner_group=None)
    comm_req = SimpleNamespace(id=REQ_ID, creatorGroup=STORE_OWN, commissioner_group=COMM_OWN)

    filter_fn = getattr(PartRequestService, "__filter_part_offer_by_request_id")
    # Buyer (group_id == creatorGroup), no commissioner -> CC Pending_Approval hidden; Created visible
    filtered = filter_fn([cc_pending, approved], buyer_req, STORE_OWN)
    assert [o.id for o in filtered] == [approved.id]

    # Buyer, WITH commissioner -> Pending_Approval visible read-only
    comm_filtered = filter_fn([cc_pending, approved], comm_req, STORE_OWN)
    assert len(comm_filtered) == 2


# ---------------------------------------------------------------------------
# 4. Review fix regressions (edit_offer bypass, private list isolation, NaN price)
# ---------------------------------------------------------------------------


def test_edit_offer_preserves_callcenter_attribution_and_coerces_on_http_request():
    req_mock = MagicMock()
    req_mock.state = MagicMock()
    req_mock.state.user = {"uid": "cc-agent-1"}
    req_mock.state._state = {"user": {"uid": "cc-agent-1"}}
    req_mock.headers = {"groupSelected": CC_ID}

    # Attacker tries to null out call_center_that_posted_offer and send status=Created
    payload = Offer(
        request_id=REQ_ID,
        user_uid="cc-agent",
        group_id=STORE_OWN,
        brand="Brembo",
        guarantee="6 meses",
        price=850.0,
        unit_of_measure="Pieza",
        internalComments="",
        publicComments="",
        status=OfferStatus.created,
        call_center_that_posted_offer=None,
    )
    existing_doc = {
        "_id": ObjectId(OFFER_ID),
        "request_id": REQ_ID,
        "group_id": STORE_OWN,
        "status": "Pending_Approval",
        "call_center_that_posted_offer": {"_id": CC_ID, "name": "CC Central"},
    }
    captured = {}

    def _capture_edit(oid, data):
        captured["data"] = data
        return existing_doc

    with (
        patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=existing_doc),
        patch.object(
            OfferService.partRequestRepository,
            "find_one_by_id",
            return_value={
                "_id": ObjectId(REQ_ID),
                "creatorGroup": STORE_FOREIGN,
                "creatorUser": "buyer-1",
                "commissioner_group": None,
                "vehicleInformation": {},
                "part": {},
                "subscribedSellers": [STORE_OWN],
                "status": "Created",
            },
        ),
        patch.object(group_auth, "user_belongs_to_group", return_value=True),
        patch.object(associate_auth, "assert_callcenter_manages_store", return_value=True),
        patch.object(OfferService.offerRepository, "edit_offer_from", side_effect=_capture_edit),
        patch.object(OfferService, "_notify_if_draft_was_sent"),
        patch.object(OfferService.brandService, "insert"),
        patch.object(OfferService.guaranteeService, "insert"),
    ):
        OfferService.edit_offer(OFFER_ID, payload, request=req_mock)

    assert captured["data"]["status"] == OfferStatus.pending_approval.value
    assert captured["data"]["call_center_that_posted_offer"]["_id"] == CC_ID


def test_callcenter_management_list_blocks_cross_agent_private_list_access(monkeypatch):
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    client, _ = _build_client("agent-b", {CC_ID})

    with (
        patch.object(group_auth, "user_belongs_to_group", return_value=True),
        patch.object(group_auth, "is_group_owner", return_value=False),
    ):
        # Agent B cannot query Agent A's private lists via ?user_uid=agent-a
        r_list = client.get(f"/callCenterManagementList?callcenter_id={CC_ID}&user_uid=agent-a")
        assert r_list.status_code == 403

        # Agent B cannot fetch Agent A's private list by id
        with patch(
            "app.services.CallCenterManagementListService.find_by_id",
            return_value={"_id": LIST_ID, "callcenter_id": CC_ID, "user_uid": "agent-a", "active": True},
        ):
            r_get = client.get(f"/callCenterManagementList/{LIST_ID}")
            assert r_get.status_code == 403

        # Soft-deleted list returns 404
        with patch(
            "app.services.CallCenterManagementListService.find_by_id",
            return_value={"_id": LIST_ID, "callcenter_id": CC_ID, "user_uid": None, "active": False},
        ):
            r_deleted = client.get(f"/callCenterManagementList/{LIST_ID}")
            assert r_deleted.status_code == 404


def test_commissioner_accept_offer_rejects_nan_and_non_positive_price(monkeypatch):
    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
    client, _ = _build_client("comm-user", {COMM_OWN})

    with patch.object(group_auth, "user_belongs_to_group", return_value=True):
        r_nan = client.post(
            "/commissioner/accept-offer",
            headers={"groupSelected": COMM_OWN},
            json={"offer_id": OFFER_ID, "new_price": "NaN"},
        )
        assert r_nan.status_code == 400
        r_zero = client.post(
            "/commissioner/accept-offer",
            headers={"groupSelected": COMM_OWN},
            json={"offer_id": OFFER_ID, "new_price": 0},
        )
        assert r_zero.status_code == 400


def test_part_request_find_by_id_authz_and_callcenter_access(monkeypatch):
    from app.routers import PartRequestRouter

    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")

    def _build_pr_client(user_uid: str | None):
        app = FastAPI()

        @app.middleware("http")
        async def inject_user(request, call_next):
            if user_uid is not None:
                request.state.user = {"uid": user_uid, "email": f"{user_uid}@eassymo.test"}
            return await call_next(request)

        app.include_router(PartRequestRouter.partRequestRouter)
        return AsgiClient(app)

    fake_doc = {
        "_id": REQ_ID,
        "creatorGroup": STORE_FOREIGN,
        "creatorUser": "buyer-owner",
        "commissioner_group": None,
        "subscribedSellers": [STORE_OWN],
        "subscribedFollowers": [],
        "createdAt": "2026-12-13T14:10:01Z",
        "updatedAt": "2026-12-13T14:10:01Z",
    }

    with (
        patch.object(PartRequestService, "find_by_id", return_value=fake_doc),
        patch.object(associate_auth, "linked_callcenter_ids_for_groups", return_value=[CC_ID]),
    ):
        # 400 on malformed ObjectId
        assert _build_pr_client("seller-user").get("/partRequest/not-an-oid").status_code == 400

        # 401 when unauthenticated
        assert _build_pr_client(None).get(f"/partRequest/{REQ_ID}").status_code == 401

        # 403 for foreign tenant
        with patch.object(group_auth, "user_belongs_to_group", return_value=False):
            assert _build_pr_client("stranger").get(f"/partRequest/{REQ_ID}").status_code == 403

        # 200 for subscribed seller
        with patch.object(
            group_auth,
            "user_belongs_to_group",
            side_effect=lambda uid, gid: uid == "seller-user" and gid == STORE_OWN,
        ):
            r_seller = _build_pr_client("seller-user").get(f"/partRequest/{REQ_ID}")
            assert r_seller.status_code == 200
            assert r_seller.json()["body"]["_id"] == REQ_ID

        # 200 for linked call center
        with patch.object(
            group_auth,
            "user_belongs_to_group",
            side_effect=lambda uid, gid: uid == "cc-agent" and gid == CC_ID,
        ):
            r_cc = _build_pr_client("cc-agent").get(f"/partRequest/{REQ_ID}")
            assert r_cc.status_code == 200
            assert r_cc.json()["body"]["_id"] == REQ_ID


def test_part_request_find_by_id_real_service_allows_linked_callcenter_after_store_view(monkeypatch):
    """Real PartRequestService.find_by_id strips subscribedSellers via __store_view; router authz must still allow linked call centers."""
    from app.routers import PartRequestRouter

    monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "enforce")
    monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")

    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request, call_next):
        request.state.user = {"uid": "cc-agent", "email": "cc@eassymo.test"}
        return await call_next(request)

    app.include_router(PartRequestRouter.partRequestRouter)
    client = AsgiClient(app)

    raw_doc = {
        "_id": ObjectId(REQ_ID),
        "creatorGroup": STORE_FOREIGN,
        "creatorUser": "buyer-owner",
        "commissioner_group": None,
        "vehicleId": "veh-1",
        "subscribedSellers": [STORE_OWN],
        "subscribedFollowers": [],
        "createdAt": "2026-12-13T14:10:01Z",
        "updatedAt": "2026-12-13T14:10:01Z",
        "vehicleInformation": {
            "year": "2023",
            "maker": "Nissan",
            "model": "Versa",
            "group": STORE_FOREIGN,
            "user": "buyer-owner",
            "subModel": "Sense",
        },
        "group_info": {"name": "Buyer Shop"},
        "part": {"tipoParteDescripcion": "Faro"},
        "status": "Created",
    }

    with (
        patch.object(PartRequestService.partRequestRepository, "find_by_id", return_value=[raw_doc]),
        patch.object(PartRequestService.offerRepository, "find", return_value=[]),
        patch.object(PartRequestService.offerArchiveRepository, "find", return_value=[]),
        patch.object(PartRequestService.listService, "get_followers_not_in_my_lists", return_value=[]),
        patch.object(PartRequestService, "_user_in_group", side_effect=lambda uid, gid: uid == "cc-agent" and gid == CC_ID),
        patch.object(associate_auth, "linked_callcenter_ids_for_groups", return_value=[CC_ID]),
        patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "cc-agent" and gid == CC_ID),
    ):
        r = client.get(f"/partRequest/{REQ_ID}", headers={"GroupSelected": CC_ID})

    assert r.status_code == 200, r.text
    body = r.json()["body"]
    assert body["_id"] == REQ_ID
    # __store_view still hides other stores' subscribedSellers from the response payload
    assert body["subscribedSellers"] == []
