"""Tests for isolated CallCenterRequestStatus endpoints and RequestStatusByGroup call-center guard."""

from datetime import datetime, timezone
from unittest.mock import patch

from bson import ObjectId
from fastapi import FastAPI, Request

from app.dependencies import associate_auth, group_auth
from app.routers import CallCenterRouter, RequestStatusByGroupRoutes
from app.schemas.Offer import OfferStatus
from app.schemas.RequestStatusByGroup import RequestStatusByGroup
from tests.asgi_client import AsgiClient

CC_1 = "64b7f0f0f0f0f0f0f0f00001"
CC_2 = "64b7f0f0f0f0f0f0f0f00002"
STORE_A = "64b7f0f0f0f0f0f0f0f00011"
STORE_B = "64b7f0f0f0f0f0f0f0f00012"
STORE_UNLINKED = "64b7f0f0f0f0f0f0f0f00013"
REQ_1 = "64b7f0f0f0f0f0f0f0f00051"
STATUS_1 = "64b7f0f0f0f0f0f0f0f00091"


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


def _client(router, user_state=None, group_selected=None):
    return AsgiClient(_build_app(router, user_state=user_state, group_selected=group_selected))


def _group_doc(gid, is_callcenter=False, users=("u1",)):
    return {
        "_id": ObjectId(gid),
        "name": f"Group {gid[-2:]}",
        "is_callcenter": is_callcenter,
        "owner": users[0],
        "users": list(users),
    }


# ---------------------------------------------------------------------------
# 1. RequestStatusByGroupRoutes call-center block & authz
# ---------------------------------------------------------------------------


def test_unauthenticated_request_status_by_group_returns_401():
    c = _client(RequestStatusByGroupRoutes.requestStatusByGroupRouter)
    with patch.object(
        RequestStatusByGroupRoutes.RequestStatusByGroupService,
        "insert",
        side_effect=AssertionError("Should reject before insert"),
    ):
        resp = c.post(
            "/requestStatusByGroup",
            json={"group_id": STORE_A, "request_id": REQ_1, "status": "No_Inventory"},
        )
    assert resp.status_code == 401


def test_cc_cannot_write_seller_request_status_by_group_returns_403():
    c = _client(
        RequestStatusByGroupRoutes.requestStatusByGroupRouter,
        user_state={"uid": "cc-agent"},
        group_selected=CC_1,
    )
    with patch.object(
        RequestStatusByGroupRoutes.GroupRepository,
        "find_by_id",
        side_effect=lambda gid: _group_doc(CC_1, is_callcenter=True, users=("cc-agent",))
        if gid == CC_1
        else _group_doc(STORE_A, is_callcenter=False, users=("seller-1",)),
    ), patch.object(group_auth, "user_belongs_to_group", return_value=True):
        resp = c.post(
            "/requestStatusByGroup",
            json={"group_id": STORE_A, "request_id": REQ_1, "status": "No_Inventory"},
        )
        assert resp.status_code == 403
        assert "call center" in str(resp.json()).lower()


def test_cc_cannot_update_or_delete_seller_request_status_by_group_returns_403():
    c = _client(
        RequestStatusByGroupRoutes.requestStatusByGroupRouter,
        user_state={"uid": "cc-agent"},
        group_selected=CC_1,
    )
    existing = RequestStatusByGroup(
        _id=STATUS_1,
        group_id=STORE_A,
        request_id=REQ_1,
        status=OfferStatus.no_inventory,
    )
    with patch.object(
        RequestStatusByGroupRoutes.GroupRepository,
        "find_by_id",
        return_value=_group_doc(CC_1, is_callcenter=True, users=("cc-agent",)),
    ), patch.object(
        RequestStatusByGroupRoutes.RequestStatusByGroupRepository,
        "find_by_id",
        return_value=existing,
    ), patch.object(group_auth, "user_belongs_to_group", return_value=True):
        put_resp = c.request(
            "PUT",
            f"/requestStatusByGroup/{STATUS_1}",
            json={"group_id": STORE_A, "request_id": REQ_1, "status": "Rejected"},
        )
        del_resp = c.request("DELETE", f"/requestStatusByGroup/{STATUS_1}")
        assert put_resp.status_code == 403
        assert del_resp.status_code == 403


def test_foreign_seller_cannot_write_request_status_by_group_returns_403():
    c = _client(
        RequestStatusByGroupRoutes.requestStatusByGroupRouter,
        user_state={"uid": "seller-b"},
        group_selected=STORE_B,
    )
    with patch.object(
        RequestStatusByGroupRoutes.GroupRepository,
        "find_by_id",
        return_value=_group_doc(STORE_B, is_callcenter=False, users=("seller-b",)),
    ), patch.object(
        RequestStatusByGroupRoutes.CallCenterConnectionRepository,
        "find_one",
        return_value=None,
    ), patch.object(
        group_auth,
        "user_belongs_to_group",
        side_effect=lambda uid, gid: gid == STORE_B,
    ):
        resp = c.post(
            "/requestStatusByGroup",
            json={"group_id": STORE_A, "request_id": REQ_1, "status": "No_Inventory"},
        )
        assert resp.status_code == 403


def test_seller_can_write_and_delete_own_request_status_by_group_returns_200():
    c = _client(
        RequestStatusByGroupRoutes.requestStatusByGroupRouter,
        user_state={"uid": "seller-a"},
        group_selected=STORE_A,
    )
    saved = RequestStatusByGroup(
        _id=STATUS_1,
        group_id=STORE_A,
        request_id=REQ_1,
        status=OfferStatus.no_inventory,
    )
    with patch.object(
        RequestStatusByGroupRoutes.GroupRepository,
        "find_by_id",
        return_value=_group_doc(STORE_A, is_callcenter=False, users=("seller-a",)),
    ), patch.object(
        RequestStatusByGroupRoutes.CallCenterConnectionRepository,
        "find_one",
        return_value=None,
    ), patch.object(
        group_auth,
        "user_belongs_to_group",
        side_effect=lambda uid, gid: gid == STORE_A,
    ), patch.object(
        RequestStatusByGroupRoutes.RequestStatusByGroupService,
        "insert",
        return_value=saved,
    ), patch.object(
        RequestStatusByGroupRoutes.RequestStatusByGroupRepository,
        "find_by_id",
        return_value=saved,
    ), patch.object(
        RequestStatusByGroupRoutes.RequestStatusByGroupService,
        "delete",
        return_value=True,
    ):
        post_resp = c.post(
            "/requestStatusByGroup",
            json={"group_id": STORE_A, "request_id": REQ_1, "status": "No_Inventory"},
        )
        del_resp = c.request("DELETE", f"/requestStatusByGroup/{STATUS_1}")
        assert post_resp.status_code == 200
        assert post_resp.json()["group_id"] == STORE_A
        assert del_resp.status_code == 200


def test_p1_6_request_status_by_group_rejects_cross_tenant_put_reassign_and_malformed_ids_and_legacy_cc():
    c_seller = _client(
        RequestStatusByGroupRoutes.requestStatusByGroupRouter,
        user_state={"uid": "seller-a"},
        group_selected=STORE_A,
    )
    existing = RequestStatusByGroup(
        _id=STATUS_1,
        group_id=STORE_A,
        request_id=REQ_1,
        status=OfferStatus.no_inventory,
    )

    # 1) Malformed path id on PUT / DELETE returns 400 (never 500)
    assert c_seller.request(
        "PUT",
        "/requestStatusByGroup/not-an-oid",
        json={"group_id": STORE_A, "request_id": REQ_1, "status": "Rejected"},
    ).status_code == 400
    assert c_seller.request("DELETE", "/requestStatusByGroup/not-an-oid").status_code == 400

    # 2) Malformed group_id on POST returns 400
    with patch.object(
        RequestStatusByGroupRoutes.GroupRepository,
        "find_by_id",
        return_value=_group_doc(STORE_A, is_callcenter=False, users=("seller-a",)),
    ), patch.object(
        RequestStatusByGroupRoutes.CallCenterConnectionRepository,
        "find_one",
        return_value=None,
    ):
        bad_post = c_seller.post(
            "/requestStatusByGroup",
            json={"group_id": "bad-gid", "request_id": REQ_1, "status": "No_Inventory"},
        )
        assert bad_post.status_code == 400

    # 3) Cross-tenant PUT trying to overwrite existing.group_id=STORE_A with STORE_B returns 403
    with patch.object(
        RequestStatusByGroupRoutes.GroupRepository,
        "find_by_id",
        return_value=_group_doc(STORE_A, is_callcenter=False, users=("seller-a",)),
    ), patch.object(
        RequestStatusByGroupRoutes.CallCenterConnectionRepository,
        "find_one",
        return_value=None,
    ), patch.object(
        RequestStatusByGroupRoutes.RequestStatusByGroupRepository,
        "find_by_id",
        return_value=existing,
    ), patch.object(
        group_auth,
        "user_belongs_to_group",
        side_effect=lambda uid, gid: gid == STORE_A,
    ), patch.object(
        RequestStatusByGroupRoutes.RequestStatusByGroupService,
        "update",
        side_effect=AssertionError("Should reject cross-tenant group_id reassignment before update"),
    ):
        reassign_resp = c_seller.request(
            "PUT",
            f"/requestStatusByGroup/{STATUS_1}",
            json={"group_id": STORE_B, "request_id": REQ_1, "status": "No_Inventory"},
        )
        assert reassign_resp.status_code == 403
        assert "reasignar" in str(reassign_resp.json()).lower()

    # 4) Legacy CC (is_callcenter=False on group doc, but has CallCenterConnection as callcenter_id) blocked with 403
    c_legacy_cc = _client(
        RequestStatusByGroupRoutes.requestStatusByGroupRouter,
        user_state={"uid": "cc-legacy"},
        group_selected=CC_1,
    )
    with patch.object(
        RequestStatusByGroupRoutes.GroupRepository,
        "find_by_id",
        return_value=_group_doc(CC_1, is_callcenter=False, users=("cc-legacy",)),
    ), patch.object(
        RequestStatusByGroupRoutes.CallCenterConnectionRepository,
        "find_one",
        return_value={"_id": ObjectId(), "callcenter_id": CC_1, "group_id": STORE_A},
    ), patch.object(group_auth, "user_belongs_to_group", return_value=True):
        legacy_cc_resp = c_legacy_cc.post(
            "/requestStatusByGroup",
            json={"group_id": STORE_A, "request_id": REQ_1, "status": "No_Inventory"},
        )
        assert legacy_cc_resp.status_code == 403


# ---------------------------------------------------------------------------
# 2. Isolated /callCenter/request-status endpoints
# ---------------------------------------------------------------------------


def test_cc_request_status_auth_and_validation_errors():
    # 401 unauthenticated
    c_anon = _client(CallCenterRouter.callCenterRouter)
    assert (
        c_anon.post(
            "/callCenter/request-status",
            json={"group_id": STORE_A, "request_id": REQ_1, "status": "No_Inventory"},
        ).status_code
        == 401
    )

    # 400 malformed ObjectId
    c_cc = _client(
        CallCenterRouter.callCenterRouter,
        user_state={"uid": "cc-agent"},
        group_selected=CC_1,
    )
    with patch.object(group_auth, "user_belongs_to_group", return_value=True), patch.object(
        CallCenterRouter.GroupRepository,
        "find_by_id",
        return_value=_group_doc(CC_1, is_callcenter=True, users=("cc-agent",)),
    ):
        bad_resp = c_cc.post(
            "/callCenter/request-status",
            json={"group_id": "not-an-oid", "request_id": REQ_1, "status": "No_Inventory"},
        )
        assert bad_resp.status_code == 400

    # 403 unlinked store
    from app.repositories import CallCenterConnectionRepository
    from app.services import CallCenterRequestStatusService
    with patch.object(group_auth, "user_belongs_to_group", return_value=True), patch.object(
        CallCenterRouter.GroupRepository,
        "find_by_id",
        return_value=_group_doc(CC_1, is_callcenter=True, users=("cc-agent",)),
    ), patch.object(
        CallCenterConnectionRepository,
        "find_one",
        return_value=None,
    ), patch.object(
        CallCenterRequestStatusService.CallCenterRequestStatusRepository,
        "upsert",
        side_effect=AssertionError("Should reject unlinked store before upsert"),
    ):
        unlinked_resp = c_cc.post(
            "/callCenter/request-status",
            json={"group_id": STORE_UNLINKED, "request_id": REQ_1, "status": "No_Inventory"},
        )
        assert unlinked_resp.status_code == 403


def test_cc_request_status_upsert_read_delete_isolated_from_seller_and_other_store():
    from app.services import CallCenterRequestStatusService

    store = {}

    def fake_upsert(callcenter_id, group_id, request_id, status_value, user_uid=None):
        key = (callcenter_id, group_id, request_id)
        doc = store.get(key) or {
            "_id": ObjectId(STATUS_1) if group_id == STORE_A else ObjectId(),
            "callcenter_id": callcenter_id,
            "group_id": group_id,
            "request_id": request_id,
            "createdAt": datetime.now(timezone.utc),
        }
        doc["status"] = status_value
        doc["user_uid"] = user_uid
        doc["updatedAt"] = datetime.now(timezone.utc)
        store[key] = doc
        return doc

    def fake_find_many(flt):
        out = []
        for doc in store.values():
            if all(doc.get(k) == v for k, v in flt.items()):
                out.append(doc)
        return out

    def fake_find_by_id(sid):
        for doc in store.values():
            if str(doc["_id"]) == str(sid):
                return doc
        return None

    def fake_delete_by_id(sid):
        for k, doc in list(store.items()):
            if str(doc["_id"]) == str(sid):
                del store[k]
                return True
        return False

    c_cc1 = _client(
        CallCenterRouter.callCenterRouter,
        user_state={"uid": "cc-agent"},
        group_selected=CC_1,
    )
    c_cc2 = _client(
        CallCenterRouter.callCenterRouter,
        user_state={"uid": "cc2-agent"},
        group_selected=CC_2,
    )

    with patch.object(group_auth, "user_belongs_to_group", return_value=True), patch.object(
        CallCenterRouter.GroupRepository,
        "find_by_id",
        side_effect=lambda gid: _group_doc(gid, is_callcenter=True, users=("cc-agent", "cc2-agent")),
    ), patch.object(
        associate_auth,
        "assert_callcenter_manages_store",
        side_effect=lambda cc, gid: gid in (STORE_A, STORE_B),
    ), patch.object(
        CallCenterRequestStatusService.CallCenterRequestStatusRepository,
        "upsert",
        side_effect=fake_upsert,
    ), patch.object(
        CallCenterRequestStatusService.CallCenterRequestStatusRepository,
        "find_many",
        side_effect=fake_find_many,
    ), patch.object(
        CallCenterRequestStatusService.CallCenterRequestStatusRepository,
        "find_by_id",
        side_effect=fake_find_by_id,
    ), patch.object(
        CallCenterRequestStatusService.CallCenterRequestStatusRepository,
        "delete_by_id",
        side_effect=fake_delete_by_id,
    ), patch.object(
        RequestStatusByGroupRoutes.RequestStatusByGroupService,
        "insert",
        side_effect=AssertionError("Seller RequestStatusByGroup must NEVER be touched"),
    ):
        # Mark No_Inventory for (CC_1, STORE_A, REQ_1)
        resp = c_cc1.post(
            "/callCenter/request-status",
            json={"group_id": STORE_A, "request_id": REQ_1, "status": "No_Inventory"},
        )
        assert resp.status_code == 200
        body = resp.json()["body"]
        assert body["callcenter_id"] == CC_1
        assert body["group_id"] == STORE_A
        assert body["request_id"] == REQ_1
        assert body["status"] == "No_Inventory"

        # STORE_B is unaffected
        get_b = c_cc1.get(f"/callCenter/request-status?group_id={STORE_B}&request_id={REQ_1}")
        assert get_b.status_code == 200
        assert get_b.json()["body"] == []

        # STORE_A returns the isolated status
        get_a = c_cc1.get(f"/callCenter/request-status?group_id={STORE_A}&request_id={REQ_1}")
        assert get_a.status_code == 200
        assert len(get_a.json()["body"]) == 1

        # Rival CC_2 cannot delete CC_1's status
        del_rival = c_cc2.request("DELETE", f"/callCenter/request-status/{STATUS_1}")
        assert del_rival.status_code == 403

        # CC_1 can restore (delete) its own status
        del_own = c_cc1.request("DELETE", f"/callCenter/request-status/{STATUS_1}")
        assert del_own.status_code == 200
        assert del_own.json()["body"] is True
        assert store == {}
