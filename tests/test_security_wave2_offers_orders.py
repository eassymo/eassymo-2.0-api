"""Wave 2 Slice 2A security tests: OfferRouter/OfferService & OrderRouter/OrderService tenant isolation."""

import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException, Request

if "app.config.database" not in sys.modules:
    _db_stub = MagicMock()
    sys.modules["app.config.database"] = _db_stub
    import app.config
    app.config.database = _db_stub

from app.dependencies import associate_auth, group_auth, group_scope
from app.routers import OfferRouter, OrderRouter
from app.schemas.Offer import Offer, OfferStatus
from app.schemas.Order import Order, OrderStatus
from app.schemas.PartRequest import PartRequestStatus
from app.services import OfferService, OrderService
from tests.asgi_client import AsgiClient

BUYER_G = str(ObjectId())
SELLER_G = str(ObjectId())
OTHER_G = str(ObjectId())
COMM_G = str(ObjectId())
CC_G = str(ObjectId())
REQ_ID = str(ObjectId())
OTHER_REQ_ID = str(ObjectId())
OFFER_ID = str(ObjectId())
ORDER_ID = str(ObjectId())
GUEST_TOKEN = "secret-guest-token-123"

MEMBERS = {
    BUYER_G: {"buyer-u"},
    SELLER_G: {"seller-u"},
    OTHER_G: {"other-u"},
    COMM_G: {"comm-u"},
    CC_G: {"cc-u"},
}


def _belongs(uid: str, gid: str) -> bool:
    return uid in MEMBERS.get(str(gid), set())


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


def _part_request_doc(commissioner_group=None, creator_group=BUYER_G, request_id=REQ_ID):
    return {
        "_id": ObjectId(request_id),
        "creatorGroup": creator_group,
        "creatorUser": "buyer-u",
        "commissioner_group": commissioner_group,
        "vehicleId": "veh-1",
        "isActive": True,
        "partList": [],
        "status": PartRequestStatus.CREATED.value,
        "part": {"tipoParteDescripcion": "Balata"},
        "subscribedSellers": [SELLER_G],
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc),
    }


def _offer_doc(
    group_id=SELLER_G,
    request_id=REQ_ID,
    status=OfferStatus.created.value,
    cc_id=None,
    commissioner_price=None,
):
    doc = {
        "_id": ObjectId(OFFER_ID),
        "request_id": request_id,
        "user_uid": "seller-u",
        "group_id": group_id,
        "unit_of_measure": "Pieza",
        "status": status,
        "brand": "FRITEC",
        "code": "455",
        "price": 500.0,
        "guarantee": "6 meses",
        "internalComments": "",
        "publicComments": "",
        "commissioner_price": commissioner_price,
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc),
    }
    if cc_id:
        doc["call_center_that_posted_offer"] = {"_id": cc_id, "name": "CC Central"}
    return doc


def _offer_payload_json(
    group_id=SELLER_G,
    request_id=REQ_ID,
    user_uid="victim-uid",
    status="Created",
    call_center_id=None,
):
    body = {
        "request_id": request_id,
        "user_uid": user_uid,
        "group_id": group_id,
        "unit_of_measure": "Pieza",
        "status": status,
        "brand": "FRITEC",
        "code": "455",
        "price": 500.0,
        "guarantee": "6 meses",
        "internalComments": "",
        "publicComments": "",
    }
    if call_center_id:
        body["call_center_that_posted_offer"] = {"_id": call_center_id, "name": "CC Central"}
    return body


def _order_doc(status="DISPATCHED", rider_uid="rider-u", guest_token=GUEST_TOKEN, cc_id=None):
    offer = _offer_doc(cc_id=cc_id)
    offer["_id"] = OFFER_ID
    pr = _part_request_doc()
    pr["_id"] = REQ_ID
    return {
        "_id": ObjectId(ORDER_ID),
        "order_id": "26-12-26-ab12",
        "creator_user": "buyer-u",
        "group": BUYER_G,
        "status": status,
        "offer": offer,
        "part_request": pr,
        "offer_group": {"_id": ObjectId(SELLER_G), "name": "Seller Store"},
        "request_group": {"_id": ObjectId(BUYER_G), "name": "Buyer Store"},
        "delivery_assignment": {
            "type": "guest" if guest_token else "group_member",
            "user_id": rider_uid,
            "guest_token": guest_token,
            "guest_name": "Repartidor" if guest_token else None,
            "assigned_at": datetime.now(timezone.utc),
        },
        "status_history": [],
        "updated_at": datetime.now(timezone.utc),
        "created_at": datetime.now(timezone.utc),
    }


def _mock_insert_deps(pr_doc, captured=None):
    def fake_insert(doc):
        if captured is not None:
            captured["doc"] = doc
        return MagicMock(inserted_id=ObjectId(OFFER_ID))

    return [
        patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
        patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
        patch.object(OfferService.brandService, "insert"),
        patch.object(OfferService.guaranteeService, "insert"),
        patch.object(OfferService.groupRepository, "find_by_id", return_value=None),
        patch.object(OfferService.offerRepository, "insert", side_effect=fake_insert),
        patch.object(OfferService, "_resolve_decisions_quietly"),
        patch.object(OfferService, "__send_workshop_notification_for_approval"),
        patch("app.services.notification_fanout.fanout_offer_after_insert"),
    ]


class TestOfferInsertAuthz:
    def test_insert_unauthenticated_returns_401(self):
        app = _build_app(OfferRouter.offerRouter, user_state=None)
        res = AsgiClient(app).post("/offer", json=_offer_payload_json())
        assert res.status_code == 401

    def test_insert_foreign_store_returns_403(self):
        app = _build_app(OfferRouter.offerRouter, user_state={"uid": "other-u", "super_admin": False})
        patches = _mock_insert_deps(_part_request_doc())
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8]:
            res = AsgiClient(app).post("/offer", json=_offer_payload_json(group_id=SELLER_G))
        assert res.status_code == 403

    def test_insert_seller_allowed_and_overrides_spoofed_user_uid(self):
        captured = {}
        app = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        patches = _mock_insert_deps(_part_request_doc(), captured=captured)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8]:
            res = AsgiClient(app).post("/offer", json=_offer_payload_json(group_id=SELLER_G, user_uid="victim-uid"))
        assert res.status_code == 200
        assert captured["doc"]["user_uid"] == "seller-u"

    def test_insert_linked_callcenter_allowed_and_unlinked_denied(self):
        captured = {}
        app = _build_app(
            OfferRouter.offerRouter,
            user_state={"uid": "cc-u", "super_admin": False},
            group_selected=CC_G,
        )
        patches = _mock_insert_deps(_part_request_doc(), captured=captured)
        with (
            patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8],
            patch.object(associate_auth, "assert_callcenter_manages_store", return_value=True),
        ):
            ok = AsgiClient(app).post("/offer", json=_offer_payload_json(group_id=SELLER_G, call_center_id=CC_G))
        assert ok.status_code == 200
        assert captured["doc"]["user_uid"] == "cc-u"

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=_part_request_doc()),
            patch.object(associate_auth, "assert_callcenter_manages_store", return_value=False),
        ):
            denied = AsgiClient(app).post("/offer", json=_offer_payload_json(group_id=SELLER_G, call_center_id=CC_G))
        assert denied.status_code == 403

    def test_insert_commissioner_allowed_and_overrides_uid(self):
        captured = {}
        app = _build_app(
            OfferRouter.offerRouter,
            user_state={"uid": "comm-u", "super_admin": False},
            group_selected=COMM_G,
        )
        patches = _mock_insert_deps(_part_request_doc(commissioner_group=COMM_G), captured=captured)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8]:
            res = AsgiClient(app).post("/offer", json=_offer_payload_json(group_id=SELLER_G, user_uid="spoofed"))
        assert res.status_code == 200
        assert captured["doc"]["user_uid"] == "comm-u"


class TestOfferEditAuthz:
    def test_edit_malformed_offer_uid_returns_400(self):
        app = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        res = AsgiClient(app).request("PUT", "/offer/edit-offer/not-an-oid", json=_offer_payload_json())
        assert res.status_code == 400

    def test_edit_missing_offer_returns_404(self):
        app = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        with patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=None):
            res = AsgiClient(app).request("PUT", f"/offer/edit-offer/{OFFER_ID}", json=_offer_payload_json())
        assert res.status_code == 404

    def test_edit_foreign_store_returns_403(self):
        app = _build_app(OfferRouter.offerRouter, user_state={"uid": "other-u", "super_admin": False})
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=_offer_doc()),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=_part_request_doc()),
            patch.object(OfferService.offerRepository, "edit_offer_from") as edit_mock,
        ):
            res = AsgiClient(app).request("PUT", f"/offer/edit-offer/{OFFER_ID}", json=_offer_payload_json())
        assert res.status_code == 403
        edit_mock.assert_not_called()

    def test_edit_blocks_mutating_group_id_or_request_id(self):
        app = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=_offer_doc()),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=_part_request_doc()),
            patch.object(OfferService.offerRepository, "edit_offer_from") as edit_mock,
        ):
            r_group = AsgiClient(app).request(
                "PUT", f"/offer/edit-offer/{OFFER_ID}", json=_offer_payload_json(group_id=OTHER_G)
            )
            r_req = AsgiClient(app).request(
                "PUT", f"/offer/edit-offer/{OFFER_ID}", json=_offer_payload_json(request_id=OTHER_REQ_ID)
            )
        assert r_group.status_code == 403
        assert r_req.status_code == 403
        edit_mock.assert_not_called()

    def test_edit_allows_seller_linked_cc_and_commissioner(self):
        existing = _offer_doc()

        def _fake_edit(oid, data):
            return {**existing, **data}

        for uid, sel_gid, pr_comm, cc_linked in [
            ("seller-u", SELLER_G, None, False),
            ("cc-u", CC_G, None, True),
            ("comm-u", COMM_G, COMM_G, False),
        ]:
            app = _build_app(
                OfferRouter.offerRouter,
                user_state={"uid": uid, "super_admin": False},
                group_selected=sel_gid,
            )
            with (
                patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
                patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=dict(existing)),
                patch.object(
                    OfferService.partRequestRepository,
                    "find_one_by_id",
                    return_value=_part_request_doc(commissioner_group=pr_comm),
                ),
                patch.object(associate_auth, "assert_callcenter_manages_store", return_value=cc_linked),
                patch.object(OfferService.groupRepository, "find_by_id", return_value={"_id": ObjectId(CC_G), "name": "CC Central", "is_callcenter": True} if cc_linked else None),
                patch.object(OfferService.offerRepository, "edit_offer_from", side_effect=_fake_edit),
                patch.object(OfferService, "_notify_if_draft_was_sent"),
                patch.object(OfferService.brandService, "insert"),
                patch.object(OfferService.guaranteeService, "insert"),
            ):
                res = AsgiClient(app).request("PUT", f"/offer/edit-offer/{OFFER_ID}", json=_offer_payload_json())
            assert res.status_code == 200, f"failed for {uid}: {res.text}"


class TestOfferChangeStatusAuthz:
    def test_seller_and_outsider_cannot_accept_offer_buyer_can(self):
        pr_doc = _part_request_doc()
        off_doc = _offer_doc(status=OfferStatus.created.value)

        for attacker in ("seller-u", "other-u"):
            app = _build_app(OfferRouter.offerRouter, user_state={"uid": attacker, "super_admin": False})
            with (
                patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
                patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
                patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_doc),
            ):
                res = AsgiClient(app).post(
                    "/offer/change-offer-status",
                    json={"request_id": REQ_ID, "offer_id": OFFER_ID, "status": "selected"},
                )
            assert res.status_code == 403

        # Buyer accepts (idempotent path with existing order for same offer keeps mock light)
        app_buyer = _build_app(OfferRouter.offerRouter, user_state={"uid": "buyer-u", "super_admin": False})
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_doc),
            patch.object(OfferService.orderRepository, "find_one", return_value={"_id": ObjectId(ORDER_ID), "offer": {"_id": OFFER_ID}}),
        ):
            res = AsgiClient(app_buyer).post(
                "/offer/change-offer-status",
                json={"request_id": REQ_ID, "offer_id": OFFER_ID, "status": "selected"},
            )
        assert res.status_code == 200

    def test_workshop_approval_to_pending_approval_only_buyer_or_commissioner(self):
        pr_doc = _part_request_doc(commissioner_group=COMM_G)
        off_doc = _offer_doc(status=OfferStatus.workshop_approval_pending.value)

        for attacker in ("seller-u", "other-u"):
            app = _build_app(OfferRouter.offerRouter, user_state={"uid": attacker, "super_admin": False})
            with (
                patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
                patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
                patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_doc),
                patch.object(OfferService.offerRepository, "edit_offer") as edit_mock,
            ):
                res = AsgiClient(app).post(
                    "/offer/change-offer-status",
                    json={"request_id": REQ_ID, "offer_id": OFFER_ID, "status": "pending_approval"},
                )
            assert res.status_code == 403
            edit_mock.assert_not_called()

        for allowed_uid in ("buyer-u", "comm-u"):
            app = _build_app(OfferRouter.offerRouter, user_state={"uid": allowed_uid, "super_admin": False})
            with (
                patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
                patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
                patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_doc),
                patch.object(OfferService.offerRepository, "edit_offer"),
                patch.object(OfferService, "__create_workshop_approved_for_commissioner_notification"),
                patch.object(OfferService, "_resolve_decisions_quietly"),
            ):
                res = AsgiClient(app).post(
                    "/offer/change-offer-status",
                    json={"request_id": REQ_ID, "offer_id": OFFER_ID, "status": "pending_approval"},
                )
            assert res.status_code == 200


class TestOfferRouterReadsAuthz:
    def test_by_group_validates_oid_and_enforces_group_or_linked_cc(self):
        app_unauth = _build_app(OfferRouter.offerRouter, user_state=None)
        assert AsgiClient(app_unauth).get(f"/offer/by-group/{SELLER_G}").status_code == 401

        app_seller = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        assert AsgiClient(app_seller).get("/offer/by-group/bad-oid").status_code == 400

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService, "find_by_group", return_value={"items": []}),
        ):
            assert AsgiClient(app_seller).get(f"/offer/by-group/{SELLER_G}").status_code == 200

            app_other = _build_app(OfferRouter.offerRouter, user_state={"uid": "other-u", "super_admin": False})
            assert AsgiClient(app_other).get(f"/offer/by-group/{SELLER_G}").status_code == 403

            app_cc = _build_app(
                OfferRouter.offerRouter,
                user_state={"uid": "cc-u", "super_admin": False},
                group_selected=CC_G,
            )
            with patch.object(associate_auth, "assert_callcenter_manages_store", return_value=True):
                assert AsgiClient(app_cc).get(f"/offer/by-group/{SELLER_G}").status_code == 200
            with patch.object(associate_auth, "assert_callcenter_manages_store", return_value=False):
                assert AsgiClient(app_cc).get(f"/offer/by-group/{SELLER_G}").status_code == 403

    def test_get_offer_by_id_checks_offer_cc_buyer_and_commissioner(self):
        app_unauth = _build_app(OfferRouter.offerRouter, user_state=None)
        assert AsgiClient(app_unauth).get(f"/offer/{OFFER_ID}").status_code == 401

        app_other = _build_app(OfferRouter.offerRouter, user_state={"uid": "other-u", "super_admin": False})
        assert AsgiClient(app_other).get("/offer/not-an-oid").status_code == 400

        with patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=None):
            assert AsgiClient(app_other).get(f"/offer/{OFFER_ID}").status_code == 404

        off_doc = _offer_doc(cc_id=CC_G)
        pr_doc = _part_request_doc(commissioner_group=COMM_G)
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_doc),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
        ):
            assert AsgiClient(app_other).get(f"/offer/{OFFER_ID}").status_code == 403
            for uid in ("seller-u", "buyer-u", "comm-u", "cc-u"):
                app = _build_app(OfferRouter.offerRouter, user_state={"uid": uid, "super_admin": False})
                assert AsgiClient(app).get(f"/offer/{OFFER_ID}").status_code == 200

    def test_ranked_offers_enforces_scope_by_default(self, monkeypatch):
        monkeypatch.delenv("GROUP_SCOPE_MODE", raising=False)
        monkeypatch.delenv("AUTHZ_READ_SCOPE_MODE", raising=False)

        app_unauth = _build_app(OfferRouter.offerRouter, user_state=None)
        assert AsgiClient(app_unauth).post("/offer/ranked-offers", json={"request_id": REQ_ID}).status_code == 401

        app_other = _build_app(
            OfferRouter.offerRouter,
            user_state={"uid": "other-u", "super_admin": False},
            group_selected=OTHER_G,
        )
        assert AsgiClient(app_other).post("/offer/ranked-offers", json={"request_id": "bad"}).status_code == 400

        with (
            patch.object(group_scope, "user_belongs_to_group", side_effect=_belongs),
            patch.object(group_scope.partRequestRepository, "find_one_by_id", return_value=_part_request_doc()),
            patch.object(OfferService, "get_ranked_offers", return_value={OFFER_ID: 1}),
        ):
            assert AsgiClient(app_other).post("/offer/ranked-offers", json={"request_id": REQ_ID}).status_code == 403

            app_buyer = _build_app(
                OfferRouter.offerRouter,
                user_state={"uid": "buyer-u", "super_admin": False},
                group_selected=BUYER_G,
            )
            assert AsgiClient(app_buyer).post("/offer/ranked-offers", json={"request_id": REQ_ID}).status_code == 200

    def test_get_offer_list_requires_group_ids_and_checks_each_group(self):
        app_unauth = _build_app(OfferRouter.offerRouter, user_state=None)
        assert AsgiClient(app_unauth).get(f"/offer?group_ids={SELLER_G}").status_code == 401

        app_seller = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        assert AsgiClient(app_seller).get("/offer").status_code == 400
        assert AsgiClient(app_seller).get("/offer?group_ids=bad-oid").status_code == 400

        captured = {}

        def _fake_find(filters):
            captured["filters"] = filters
            return []

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.offerRepository, "find", side_effect=_fake_find),
        ):
            # Mixed [own, foreign] must be 403
            assert AsgiClient(app_seller).get(f"/offer?group_ids={SELLER_G},{OTHER_G}").status_code == 403
            # Own group succeeds and queries actual requested group_id
            assert AsgiClient(app_seller).get(f"/offer?group_ids={SELLER_G}").status_code == 200
            assert captured["filters"]["group_id"] == {"$in": [SELLER_G]}


class TestOrderStatusTransitionAndDeliveryTime:
    @pytest.mark.parametrize("target", ["CONFIRMED", "READY_TO_BE_DISPATCHED", "DISPATCHED"])
    def test_seller_only_statuses_enforce_even_in_log_only(self, monkeypatch, target):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
        monkeypatch.setenv("GROUP_SCOPE_MODE", "log_only")
        order = Order(**_order_doc(status="WAITING_FOR_CONFIRMATION"))

        with patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs):
            for bad_uid in (None, "buyer-u", "other-u", "rider-u"):
                with pytest.raises(HTTPException) as exc:
                    OrderService._assert_order_status_transition(order, target, bad_uid)
                assert exc.value.status_code == 403

            OrderService._assert_order_status_transition(order, target, "seller-u")
            OrderService._assert_order_status_transition(order, target, None, is_super_admin=True)

    def test_received_from_dispatched_allows_buyer_seller_rider_guest_super_admin_blocks_outsider(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
        order = Order(**_order_doc(status="DISPATCHED", rider_uid="rider-u"))

        with patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs):
            for bad_uid in (None, "other-u"):
                with pytest.raises(HTTPException) as exc:
                    OrderService._assert_order_status_transition(order, "RECIEVED", bad_uid)
                assert exc.value.status_code == 403

            for good_uid in ("buyer-u", "seller-u", "rider-u"):
                OrderService._assert_order_status_transition(order, "RECIEVED", good_uid)

            OrderService._assert_order_status_transition(order, "RECIEVED", None, is_guest_verified=True)
            OrderService._assert_order_status_transition(order, "RECIEVED", None, is_super_admin=True)

    def test_change_delivery_time_always_enforces_even_in_log_only(self, monkeypatch):
        monkeypatch.setenv("AUTHZ_READ_SCOPE_MODE", "log_only")
        monkeypatch.setenv("GROUP_SCOPE_MODE", "log_only")
        doc = _order_doc(status="DISPATCHED", rider_uid="rider-u")

        app_unauth = _build_app(OrderRouter.orderRouter, user_state=None)
        assert AsgiClient(app_unauth).post(
            "/order/change-delivery-time",
            json={"order_id": ORDER_ID, "new_delivery_time": "2026-12-27T18:00:00Z", "is_delayed": True},
        ).status_code == 401

        app_seller = _build_app(OrderRouter.orderRouter, user_state={"uid": "seller-u", "super_admin": False})
        assert AsgiClient(app_seller).post(
            "/order/change-delivery-time",
            json={"order_id": "bad-oid", "new_delivery_time": "2026-12-27T18:00:00Z", "is_delayed": True},
        ).status_code == 400

        with patch.object(OrderService.orderRepository, "find_by_id", return_value=[]):
            assert AsgiClient(app_seller).post(
                "/order/change-delivery-time",
                json={"order_id": ORDER_ID, "new_delivery_time": "2026-12-27T18:00:00Z", "is_delayed": True},
            ).status_code == 404

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OrderService.orderRepository, "find_by_id", return_value=[doc]),
            patch.object(OrderService, "change_delivery_time", return_value={"_id": ORDER_ID}) as mut,
        ):
            for denied_uid in ("other-u", "buyer-u"):
                app = _build_app(OrderRouter.orderRouter, user_state={"uid": denied_uid, "super_admin": False})
                res = AsgiClient(app).post(
                    "/order/change-delivery-time",
                    json={"order_id": ORDER_ID, "new_delivery_time": "2026-12-27T18:00:00Z", "is_delayed": True},
                )
                assert res.status_code == 403
            mut.assert_not_called()

            for allowed_uid, is_admin in [("seller-u", False), ("rider-u", False)]:
                app = _build_app(OrderRouter.orderRouter, user_state={"uid": allowed_uid, "super_admin": is_admin})
                res = AsgiClient(app).post(
                    "/order/change-delivery-time",
                    json={"order_id": ORDER_ID, "new_delivery_time": "2026-12-27T18:00:00Z", "is_delayed": True},
                )
                assert res.status_code == 200

            app_admin = _build_app(OrderRouter.orderRouter, user_state={"uid": "admin-u", "super_admin": True})
            res_admin = AsgiClient(app_admin).post(
                "/order/change-delivery-time",
                json={"order_id": ORDER_ID, "new_delivery_time": "2026-12-27T18:00:00Z", "is_delayed": True},
            )
            assert res_admin.status_code == 403


class TestOrderGuestTokenRedaction:
    def test_find_by_id_redacts_guest_token_for_non_seller_keeps_for_seller_and_super_admin(self):
        doc = _order_doc(guest_token=GUEST_TOKEN)
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OrderService.orderRepository, "find_by_id", return_value=[doc]),
            patch("app.services.PickupCodeService.get_code_for_store", return_value=None),
        ):
            seller_res = OrderService.find_by_id(ORDER_ID, requesting_user_uid="seller-u")
            assert seller_res["delivery_assignment"]["guest_token"] == GUEST_TOKEN

            admin_res = OrderService.find_by_id(ORDER_ID, requesting_user_uid="admin-u", is_super_admin=True)
            assert admin_res["delivery_assignment"]["guest_token"] == GUEST_TOKEN

            buyer_res = OrderService.find_by_id(ORDER_ID, requesting_user_uid="buyer-u")
            assert not buyer_res["delivery_assignment"].get("guest_token")

            anon_res = OrderService.find_by_id(ORDER_ID, requesting_user_uid=None)
            assert not anon_res["delivery_assignment"].get("guest_token")

            # Via ASGI router
            app_seller = _build_app(OrderRouter.orderRouter, user_state={"uid": "seller-u", "super_admin": False})
            http_seller = AsgiClient(app_seller).get(f"/order/{ORDER_ID}")
            assert http_seller.status_code == 200
            assert http_seller.json()["body"]["delivery_assignment"]["guest_token"] == GUEST_TOKEN

            app_buyer = _build_app(OrderRouter.orderRouter, user_state={"uid": "buyer-u", "super_admin": False})
            http_buyer = AsgiClient(app_buyer).get(f"/order/{ORDER_ID}")
            assert http_buyer.status_code == 200
            assert not http_buyer.json()["body"]["delivery_assignment"].get("guest_token")

            app_admin = _build_app(OrderRouter.orderRouter, user_state={"uid": "admin-u", "super_admin": True})
            http_admin = AsgiClient(app_admin).get(f"/order/{ORDER_ID}")
            assert http_admin.status_code == 403

    def test_find_list_redacts_guest_token_for_buyer_keeps_for_seller_and_super_admin(self):
        doc = _order_doc(guest_token=GUEST_TOKEN)
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OrderService.orderRepository, "find", return_value=[doc]),
            patch("app.services.PickupCodeService.get_code_for_store", return_value=None),
        ):
            app_seller = _build_app(OrderRouter.orderRouter, user_state={"uid": "seller-u", "super_admin": False})
            r_seller = AsgiClient(app_seller).get(f"/order?group_id={SELLER_G}&current_role=2")
            assert r_seller.status_code == 200
            assert r_seller.json()["body"]["sales"][0]["delivery_assignment"]["guest_token"] == GUEST_TOKEN

            app_buyer = _build_app(OrderRouter.orderRouter, user_state={"uid": "buyer-u", "super_admin": False})
            r_buyer = AsgiClient(app_buyer).get(f"/order?group_id={BUYER_G}&current_role=1")
            assert r_buyer.status_code == 200
            assert not r_buyer.json()["body"]["orders"][0]["delivery_assignment"].get("guest_token")

            app_admin = _build_app(OrderRouter.orderRouter, user_state={"uid": "admin-u", "super_admin": True})
            r_admin = AsgiClient(app_admin).get(f"/order?group_id={BUYER_G}&current_role=1")
            assert r_admin.status_code == 403


class TestWave2FixWaveARegressions:
    # --- P0 #1 & P2: Order status transition default-deny & super_admin/user_belongs_to_group ---
    @pytest.mark.parametrize("target", ["WAITING_FOR_CONFIRMATION", "IN_PERSON_PENDING"])
    def test_unhandled_order_statuses_default_deny_400(self, target):
        order = Order(**_order_doc(status="CONFIRMED"))
        with patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs):
            for uid, is_admin in [("seller-u", False), ("buyer-u", False), ("admin-u", True)]:
                with pytest.raises(HTTPException) as exc:
                    OrderService._assert_order_status_transition(
                        order, target, uid, is_super_admin=is_admin
                    )
                assert exc.value.status_code == 400
                assert "Transición de estado no permitida" in exc.value.detail

    def test_pickup_and_in_person_transitions_honor_super_admin_and_group_membership(self):
        # Pickup flow
        pickup_doc = _order_doc(status="READY_TO_BE_DISPATCHED")
        pickup_doc["part_request"]["fulfillment_type"] = "pickup"
        pickup_order = Order(**pickup_doc)

        with (
            patch.object(OrderService, "_user_uid_in_group", return_value=False),
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
        ):
            # Denied for buyer / outsider
            for bad in ("buyer-u", "other-u", None):
                with pytest.raises(HTTPException) as exc:
                    OrderService._assert_order_status_transition(
                        pickup_order, "WAITING_FOR_CUSTOMER_PICKUP", bad
                    )
                assert exc.value.status_code == 403
            # Allowed via user_belongs_to_group for seller & super_admin
            OrderService._assert_order_status_transition(
                pickup_order, "WAITING_FOR_CUSTOMER_PICKUP", "seller-u"
            )
            OrderService._assert_order_status_transition(
                pickup_order, "WAITING_FOR_CUSTOMER_PICKUP", "admin-u", is_super_admin=True
            )

            # RECIEVED from WAITING_FOR_CUSTOMER_PICKUP
            waiting_doc = _order_doc(status="WAITING_FOR_CUSTOMER_PICKUP")
            waiting_order = Order(**waiting_doc)
            with pytest.raises(HTTPException) as exc:
                OrderService._assert_order_status_transition(waiting_order, "RECIEVED", "seller-u")
            assert exc.value.status_code == 403
            OrderService._assert_order_status_transition(waiting_order, "RECIEVED", "buyer-u")
            OrderService._assert_order_status_transition(
                waiting_order, "RECIEVED", "admin-u", is_super_admin=True
            )

            # IN_PERSON transitions
            ip_pending = Order(**_order_doc(status="IN_PERSON_PENDING"))
            ip_ready = Order(**_order_doc(status="IN_PERSON_READY_FOR_PICKUP"))

            with pytest.raises(HTTPException) as exc:
                OrderService._assert_order_status_transition(
                    ip_pending, "IN_PERSON_READY_FOR_PICKUP", "buyer-u"
                )
            assert exc.value.status_code == 403
            OrderService._assert_order_status_transition(
                ip_pending, "IN_PERSON_READY_FOR_PICKUP", "seller-u"
            )
            OrderService._assert_order_status_transition(
                ip_pending, "IN_PERSON_READY_FOR_PICKUP", "admin-u", is_super_admin=True
            )

            with pytest.raises(HTTPException) as exc:
                OrderService._assert_order_status_transition(
                    ip_ready, "IN_PERSON_COMPLETED", "other-u"
                )
            assert exc.value.status_code == 403
            OrderService._assert_order_status_transition(ip_ready, "IN_PERSON_COMPLETED", "buyer-u")
            OrderService._assert_order_status_transition(
                ip_ready, "IN_PERSON_COMPLETED", "admin-u", is_super_admin=True
            )

            with pytest.raises(HTTPException) as exc:
                OrderService._assert_order_status_transition(
                    ip_pending, "IN_PERSON_COMPLETED", "buyer-u"
                )
            assert exc.value.status_code == 403
            OrderService._assert_order_status_transition(
                ip_pending, "IN_PERSON_COMPLETED", "seller-u"
            )
            OrderService._assert_order_status_transition(
                ip_pending, "IN_PERSON_COMPLETED", "admin-u", is_super_admin=True
            )

            with pytest.raises(HTTPException) as exc:
                OrderService._assert_order_status_transition(
                    ip_pending, "IN_PERSON_CANCELED", "buyer-u"
                )
            assert exc.value.status_code == 403
            OrderService._assert_order_status_transition(
                ip_pending, "IN_PERSON_CANCELED", "seller-u"
            )
            OrderService._assert_order_status_transition(
                ip_pending, "IN_PERSON_CANCELED", "admin-u", is_super_admin=True
            )

    # --- P0 #5: Redact guest_token in change_order_status & change_delivery_time responses ---
    def test_change_order_status_redacts_guest_token_for_buyer_keeps_for_seller_guest_and_admin(self):
        doc = _order_doc(status="DISPATCHED", rider_uid="rider-u", guest_token=GUEST_TOKEN)

        def _fake_edit(oid, data, unless_canceled=False):
            merged = {**doc, **data, "_id": oid}
            merged["offer_group"] = doc["offer_group"]
            merged["request_group"] = doc["request_group"]
            return merged

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OrderService.orderRepository, "find_by_id", return_value=[doc]),
            patch.object(OrderService.orderRepository, "edit", side_effect=_fake_edit),
            patch("app.services.notification_fanout.fanout_order_status_change"),
        ):
            buyer_res = OrderService.change_order_status(
                ORDER_ID, "RECIEVED", None, None, None, requesting_user_uid="buyer-u"
            )
            assert not buyer_res["delivery_assignment"].get("guest_token")

            rider_res = OrderService.change_order_status(
                ORDER_ID, "RECIEVED", None, None, None, requesting_user_uid="rider-u"
            )
            assert not rider_res["delivery_assignment"].get("guest_token")

            seller_res = OrderService.change_order_status(
                ORDER_ID, "RECIEVED", None, None, None, requesting_user_uid="seller-u"
            )
            assert seller_res["delivery_assignment"]["guest_token"] == GUEST_TOKEN

            admin_res = OrderService.change_order_status(
                ORDER_ID, "RECIEVED", None, None, None, requesting_user_uid="admin-u", is_super_admin=True
            )
            assert admin_res["delivery_assignment"]["guest_token"] == GUEST_TOKEN

            guest_res = OrderService.change_order_status(
                ORDER_ID, "RECIEVED", None, None, None, requesting_user_uid=None, is_guest_verified=True
            )
            assert guest_res["delivery_assignment"]["guest_token"] == GUEST_TOKEN

    def test_change_delivery_time_redacts_guest_token_for_non_seller(self):
        doc = _order_doc(status="DISPATCHED", rider_uid="rider-u", guest_token=GUEST_TOKEN)

        def _fake_edit(oid, data, unless_canceled=False):
            merged = {**doc, **data, "_id": oid}
            merged["offer_group"] = doc["offer_group"]
            merged["request_group"] = doc["request_group"]
            return merged

        new_time = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OrderService.orderRepository, "find_by_id", return_value=[doc]),
            patch.object(OrderService.orderRepository, "edit", side_effect=_fake_edit),
            patch("app.services.notification_fanout.fanout_order_delayed"),
            patch.object(OrderService, "_send_delivery_alert"),
        ):
            rider_res = OrderService.change_delivery_time(
                ORDER_ID, new_time, True, requesting_user_uid="rider-u"
            )
            assert not rider_res["delivery_assignment"].get("guest_token")

            seller_res = OrderService.change_delivery_time(
                ORDER_ID, new_time, True, requesting_user_uid="seller-u"
            )
            assert seller_res["delivery_assignment"]["guest_token"] == GUEST_TOKEN

            admin_res = OrderService.change_delivery_time(
                ORDER_ID, new_time, True, requesting_user_uid="admin-u", is_super_admin=True
            )
            assert admin_res["delivery_assignment"]["guest_token"] == GUEST_TOKEN

            # Via ASGI router for rider
            app_rider = _build_app(OrderRouter.orderRouter, user_state={"uid": "rider-u", "super_admin": False})
            http_res = AsgiClient(app_rider).post(
                "/order/change-delivery-time",
                json={"order_id": ORDER_ID, "new_delivery_time": "2026-12-27T18:00:00Z", "is_delayed": True},
            )
            assert http_res.status_code == 200
            assert not http_res.json()["body"]["delivery_assignment"].get("guest_token")

    # --- P1 #9: Unauthenticated change-status & assign-delivery return 401 (not 500) ---
    def test_order_mutations_unauthenticated_return_401(self):
        app = _build_app(OrderRouter.orderRouter, user_state=None)
        res_status = AsgiClient(app).post(
            "/order/change-status",
            json={"order_id": ORDER_ID, "new_status": "CONFIRMED"},
        )
        assert res_status.status_code == 401

        res_assign = AsgiClient(app).post(
            "/order/assign-delivery",
            json={"order_id": ORDER_ID, "assignment_type": "group_member", "user_id": "rider-u"},
        )
        assert res_assign.status_code == 401

    def test_change_status_guest_token_still_works_without_firebase_user(self):
        app = _build_app(OrderRouter.orderRouter, user_state=None)
        doc = _order_doc(status="DISPATCHED", guest_token=GUEST_TOKEN)
        with (
            patch.object(OrderRouter.DeliveryService, "validate_guest_token", return_value={"guest_name": "G"}),
            patch("app.repositories.OrderRepository.find_one", return_value=doc),
            patch.object(OrderService, "change_order_status", return_value={"_id": ORDER_ID}) as svc,
        ):
            res = AsgiClient(app).request(
                "POST",
                "/order/change-status",
                json={"order_id": ORDER_ID, "new_status": "RECIEVED"},
                headers={"X-Guest-Token": GUEST_TOKEN},
            )
        assert res.status_code == 200
        assert svc.call_args.kwargs.get("is_guest_verified") is True

    # --- P0 #4: Call-center insert backfill + request_id validation + commissioner restriction ---
    def test_insert_callcenter_omitting_cc_field_backfills_and_forces_pending_approval(self):
        captured = {}
        app = _build_app(
            OfferRouter.offerRouter,
            user_state={"uid": "cc-u", "super_admin": False},
            group_selected=CC_G,
        )
        cc_doc = {"_id": ObjectId(CC_G), "name": "CC Central", "is_callcenter": True}

        def fake_find_group(gid):
            if str(gid) == CC_G:
                return cc_doc
            return None

        def fake_insert(doc):
            captured["doc"] = doc
            return MagicMock(inserted_id=ObjectId(OFFER_ID))

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(associate_auth, "assert_callcenter_manages_store", return_value=True),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=_part_request_doc()),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=fake_find_group),
            patch.object(OfferService.brandService, "insert"),
            patch.object(OfferService.guaranteeService, "insert"),
            patch.object(OfferService.offerRepository, "insert", side_effect=fake_insert),
            patch.object(OfferService, "_resolve_decisions_quietly"),
            patch.object(OfferService, "__send_workshop_notification_for_approval"),
            patch("app.services.notification_fanout.fanout_offer_after_insert"),
        ):
            res = AsgiClient(app).post(
                "/offer",
                json=_offer_payload_json(group_id=SELLER_G, status="Created", call_center_id=None),
            )
        assert res.status_code == 200
        assert captured["doc"]["status"] == OfferStatus.pending_approval.value
        assert captured["doc"]["call_center_that_posted_offer"]["_id"] == CC_G

    def test_insert_invalid_request_id_returns_400(self):
        app = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        res = AsgiClient(app).post("/offer", json=_offer_payload_json(request_id="not-an-oid"))
        assert res.status_code == 400

    def test_insert_commissioner_restricted_to_request_sellers(self):
        app = _build_app(
            OfferRouter.offerRouter,
            user_state={"uid": "comm-u", "super_admin": False},
            group_selected=COMM_G,
        )
        pr_doc = _part_request_doc(commissioner_group=COMM_G)
        pr_doc["subscribedFollowers"] = []
        pr_doc["commissioner_added_sellers"] = []

        # Foreign store OTHER_G is not in subscribedSellers/subscribedFollowers/commissioner_added_sellers -> 403
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(associate_auth, "assert_callcenter_manages_store", return_value=False),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(OfferService.offerRepository, "insert") as ins_mock,
        ):
            denied = AsgiClient(app).post("/offer", json=_offer_payload_json(group_id=OTHER_G))
        assert denied.status_code == 403
        ins_mock.assert_not_called()

        # Store in commissioner_added_sellers -> 200
        pr_doc["commissioner_added_sellers"] = [OTHER_G]
        patches = _mock_insert_deps(pr_doc)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8]:
            ok = AsgiClient(app).post("/offer", json=_offer_payload_json(group_id=OTHER_G))
        assert ok.status_code == 200

    # --- P1 #3: GET /offer/{id} buyer redaction & hidden statuses ---
    @pytest.mark.parametrize(
        "status_val,cc_id,comm_group",
        [
            (OfferStatus.pending_changes.value, None, None),
            (OfferStatus.no_inventory.value, None, None),
            (OfferStatus.pending_approval.value, CC_G, None),
            (OfferStatus.rejected.value, CC_G, None),
        ],
    )
    def test_get_offer_by_id_hides_drafts_and_internal_states_from_buyer(
        self, status_val, cc_id, comm_group
    ):
        off_doc = _offer_doc(status=status_val, cc_id=cc_id)
        pr_doc = _part_request_doc(commissioner_group=comm_group)
        app_buyer = _build_app(OfferRouter.offerRouter, user_state={"uid": "buyer-u", "super_admin": False})
        app_seller = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_doc),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
        ):
            assert AsgiClient(app_buyer).get(f"/offer/{OFFER_ID}").status_code == 403
            assert AsgiClient(app_seller).get(f"/offer/{OFFER_ID}").status_code == 200

    def test_get_offer_by_id_redacts_cc_and_commissioner_price_for_buyer_only(self):
        pr_doc = _part_request_doc(commissioner_group=COMM_G)
        off_unselected = _offer_doc(status=OfferStatus.created.value, cc_id=CC_G, commissioner_price=750.0)
        off_selected = _offer_doc(status=OfferStatus.selected.value, cc_id=CC_G, commissioner_price=750.0)

        app_buyer = _build_app(OfferRouter.offerRouter, user_state={"uid": "buyer-u", "super_admin": False})
        app_seller = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        app_comm = _build_app(OfferRouter.offerRouter, user_state={"uid": "comm-u", "super_admin": False})

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_unselected),
        ):
            buyer_body = AsgiClient(app_buyer).get(f"/offer/{OFFER_ID}").json()["body"]
            assert "call_center_that_posted_offer" not in buyer_body
            assert "call_center_user_that_posted_offer" not in buyer_body
            assert buyer_body["price"] is None
            assert buyer_body["commissioner_price"] is None

            seller_body = AsgiClient(app_seller).get(f"/offer/{OFFER_ID}").json()["body"]
            assert seller_body["price"] == 500.0
            assert seller_body["call_center_that_posted_offer"]["_id"] == CC_G

            comm_body = AsgiClient(app_comm).get(f"/offer/{OFFER_ID}").json()["body"]
            assert comm_body["price"] == 500.0
            assert comm_body["commissioner_price"] == 750.0

        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_selected),
        ):
            buyer_sel = AsgiClient(app_buyer).get(f"/offer/{OFFER_ID}").json()["body"]
            assert "call_center_that_posted_offer" not in buyer_sel
            assert buyer_sel["price"] == 750.0

    # --- P1 #11: change-offer-status validation & cannot revert selected -> pending_approval ---
    def test_change_offer_status_validates_payload_and_oids(self):
        app = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        assert AsgiClient(app).post("/offer/change-offer-status", json=["bad"]).status_code == 400
        assert AsgiClient(app).post("/offer/change-offer-status", json={"request_id": REQ_ID}).status_code == 400
        assert AsgiClient(app).post(
            "/offer/change-offer-status",
            json={"request_id": "bad", "offer_id": OFFER_ID, "status": "created"},
        ).status_code == 400
        assert AsgiClient(app).post(
            "/offer/change-offer-status",
            json={"request_id": REQ_ID, "offer_id": "bad", "status": "created"},
        ).status_code == 400
        assert AsgiClient(app).post(
            "/offer/change-offer-status",
            json={"request_id": REQ_ID, "offer_id": OFFER_ID, "status": 123},
        ).status_code == 400

    def test_change_offer_status_pending_approval_cannot_revert_selected(self):
        pr_doc = _part_request_doc()
        off_doc = _offer_doc(status=OfferStatus.selected.value)
        app_seller = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        app_other = _build_app(OfferRouter.offerRouter, user_state={"uid": "other-u", "super_admin": False})
        with (
            patch.object(group_auth, "user_belongs_to_group", side_effect=_belongs),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=off_doc),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_mock,
        ):
            assert AsgiClient(app_other).post(
                "/offer/change-offer-status",
                json={"request_id": REQ_ID, "offer_id": OFFER_ID, "status": "pending_approval"},
            ).status_code == 403
            res = AsgiClient(app_seller).post(
                "/offer/change-offer-status",
                json={"request_id": REQ_ID, "offer_id": OFFER_ID, "status": "pending_approval"},
            )
            assert res.status_code == 409
            edit_mock.assert_not_called()

    # --- P2: GET /offer/build-filters ---
    def test_build_filters_requires_super_admin_and_allowlisted_prop(self):
        app_unauth = _build_app(OfferRouter.offerRouter, user_state=None)
        assert AsgiClient(app_unauth).get("/offer/build-filters?prop_name=group").status_code == 401

        app_seller = _build_app(OfferRouter.offerRouter, user_state={"uid": "seller-u", "super_admin": False})
        assert AsgiClient(app_seller).get("/offer/build-filters?prop_name=group").status_code == 403

        # Zero ambient bypass on public OfferRouter even with super_admin claim
        app_admin = _build_app(OfferRouter.offerRouter, user_state={"uid": "admin-u", "super_admin": True})
        assert AsgiClient(app_admin).get("/offer/build-filters?prop_name=secret").status_code == 403
        assert AsgiClient(app_admin).get("/offer/build-filters?prop_name=group").status_code == 403

    # --- P1 #7: group_scope no longer exempts super_admin on tenant routes ---
    def test_group_scope_allows_super_admin(self, monkeypatch):
        from fastapi import HTTPException

        monkeypatch.setenv("GROUP_SCOPE_MODE", "enforce")
        req = MagicMock()
        req.state = MagicMock()
        req.state.user = {"uid": "admin-u", "super_admin": True}
        req.state.groupSelected = None
        req.headers = {}

        with (
            patch.object(group_scope, "user_belongs_to_group", return_value=False),
            patch.object(group_scope.partRequestRepository, "find_one_by_id", return_value={"creatorGroup": OTHER_G}),
        ):
            with pytest.raises(HTTPException) as exc1:
                group_scope.check_group_scope(req, OTHER_G)
            assert exc1.value.status_code == 403
            with pytest.raises(HTTPException) as exc2:
                group_scope.check_request_offers_scope(req, REQ_ID)
            assert exc2.value.status_code == 403
