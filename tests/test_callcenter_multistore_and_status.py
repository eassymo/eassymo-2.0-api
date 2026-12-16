"""Tests for Wave 1 Slice 1B: multi-store subscribed_groups, isolated CallCenterService.find,
and PartRequestService call-center offer scoping & buyer redaction."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from bson import ObjectId
from fastapi import FastAPI, Request

from app.dependencies import associate_auth, group_auth
from app.routers import PartRequestRouter
from app.schemas.CallCenterConnection import CallCenterConnection
from app.services import CallCenterService, PartRequestService
from tests.asgi_client import AsgiClient

CC_A = "64b7f0f0f0f0f0f0f0f00101"
CC_B = "64b7f0f0f0f0f0f0f0f00102"
STORE_A = "64b7f0f0f0f0f0f0f0f00201"
STORE_B = "64b7f0f0f0f0f0f0f0f00202"
STORE_C = "64b7f0f0f0f0f0f0f0f00203"
BUYER_1 = "64b7f0f0f0f0f0f0f0f00301"
REQ_1 = "64b7f0f0f0f0f0f0f0f00401"
STATUS_1 = "64b7f0f0f0f0f0f0f0f00501"
CONN_A = "64b7f0f0f0f0f0f0f0f00601"
CONN_B = "64b7f0f0f0f0f0f0f0f00602"
VEHICLE_1 = "64b7f0f0f0f0f0f0f0f00701"


def _group_doc(gid, name, is_callcenter=False, owner="owner-1", users=None):
    return {
        "_id": ObjectId(gid),
        "name": name,
        "type": 1,
        "state": "CDMX",
        "city": "CDMX",
        "group_store_type": 1,
        "owner": owner,
        "users": list(users if users is not None else [owner]),
        "is_callcenter": is_callcenter,
    }


def _part_request_doc(req_id=REQ_1, sellers=(STORE_A, STORE_B, STORE_C), creator=BUYER_1):
    return {
        "_id": ObjectId(req_id),
        "creatorUser": "buyer-u1",
        "creatorGroup": creator,
        "vehicleId": VEHICLE_1,
        "parent_request_uid": "parent-1",
        "specific_order_uid": "so-1",
        "subscribedSellers": list(sellers),
        "subscribedFollowers": [],
        "status": "Created",
        "createdAt": datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc),
        "updatedAt": datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc),
        "last_change": {
            "by": "buyer-u1",
            "at": datetime(2026, 12, 15, 10, 5, tzinfo=timezone.utc),
            "fields": [],
        },
        "part": {
            "tipoParteDescripcion": "Balata delantera",
            "position": "Delantera",
            "unitOfMeasure": "Juego",
            "amount": 1,
        },
        "vehicleInformation": {
            "_id": ObjectId(VEHICLE_1),
            "group": creator,
            "user": "buyer-u1",
            "maker": "Nissan",
            "model": "Versa",
            "subModel": "Advance",
            "year": "2020",
            "engine": "1.6L",
            "createdAt": datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc),
        },
        "group_info": {
            "_id": ObjectId(creator),
            "name": "Taller Lupita",
            "type": 2,
            "state": "CDMX",
            "city": "CDMX",
            "group_store_type": 1,
            "owner": "buyer-u1",
            "users": ["buyer-u1"],
        },
    }


def _offer_doc(
    request_id,
    group_id,
    brand,
    price,
    status="Pending_Approval",
    cc_doc=None,
    cc_user=None,
    created_at=None,
    updated_at=None,
):
    ts_created = created_at or datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)
    ts_updated = updated_at or ts_created
    doc = {
        "_id": ObjectId(),
        "request_id": str(request_id),
        "user_uid": cc_user or "seller-u1",
        "group_id": str(group_id),
        "brand": brand,
        "guarantee": "6 meses",
        "price": float(price),
        "unit_of_measure": "Juego",
        "code": "BRK-1",
        "internalComments": "",
        "publicComments": "",
        "status": status,
        "type": "PartOffer",
        "createdAt": ts_created,
        "updatedAt": ts_updated,
        "call_center_that_posted_offer": cc_doc,
        "call_center_user_that_posted_offer": cc_user,
    }
    return doc


def _build_pr_client(user_state=None, group_selected=None):
    app = FastAPI()

    @app.middleware("http")
    async def inject_state(request: Request, call_next):
        if user_state is not None:
            request.state.user = user_state
        if group_selected is not None:
            request.state.groupSelected = group_selected
        return await call_next(request)

    app.include_router(PartRequestRouter.partRequestRouter)
    return AsgiClient(app)


def _match_mongo_filter(doc, flt):
    for key, expected in (flt or {}).items():
        if "." in key:
            parts = key.split(".")
            cur = doc
            for p in parts:
                cur = cur.get(p) if isinstance(cur, dict) else None
            val = cur
        else:
            val = doc.get(key)

        if isinstance(expected, dict):
            if "$in" in expected:
                if str(val) not in {str(x) for x in expected["$in"]} and val not in expected["$in"]:
                    return False
            if "$nin" in expected:
                if str(val) in {str(x) for x in expected["$nin"]} or val in expected["$nin"]:
                    return False
        else:
            if str(val) != str(expected) and val != expected:
                return False
    return True


# ---------------------------------------------------------------------------
# 1. CallCenterService.find isolation, multi-store subscribed_groups & status
# ---------------------------------------------------------------------------


def test_callcenter_find_hides_seller_direct_and_rival_cc_offers():
    active_conns = [
        CallCenterConnection(_id=CONN_A, callcenter_id=CC_A, group_id=STORE_A),
        CallCenterConnection(_id=CONN_B, callcenter_id=CC_A, group_id=STORE_B),
    ]
    req_doc = _part_request_doc(REQ_1, sellers=[STORE_A, STORE_B, STORE_C])

    cc_a_group = _group_doc(CC_A, "CC Norte", is_callcenter=True, owner="cc-a-owner")
    cc_b_group = _group_doc(CC_B, "CC Express", is_callcenter=True, owner="cc-b-owner")

    all_db_offers = [
        # Seller direct offer on STORE_A (must NEVER be visible to CC_A)
        _offer_doc(REQ_1, STORE_A, "Fritec", 720.0, status="Created", cc_doc=None),
        # Rival CC_B offer on STORE_A (must NEVER be visible to CC_A)
        _offer_doc(REQ_1, STORE_A, "Brembo", 1180.0, status="Pending_Approval", cc_doc=cc_b_group, cc_user="cc-b-u1"),
        # Own CC_A offer on STORE_B (MUST be visible to CC_A)
        _offer_doc(REQ_1, STORE_B, "Brembo", 1250.0, status="Pending_Approval", cc_doc=cc_a_group, cc_user="cc-a-u1"),
    ]

    captured_offer_query = {}

    def _fake_offer_find(flt, projection=None):
        captured_offer_query.update(flt)
        # Intentionally return ALL db offers (ignoring filter) to also verify in-memory defense-in-depth!
        return list(all_db_offers)

    with (
        patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
        patch.object(CallCenterService.PartRequestRepository, "find_for_call_center", return_value=[req_doc]),
        patch.object(CallCenterService.PartRequestRepository, "distinct", return_value=[]),
        patch.object(CallCenterService.OfferRepository, "find", side_effect=_fake_offer_find),
        patch.object(CallCenterService.CallCenterRequestStatusRepository, "find_many", return_value=[]),
        patch.object(
            CallCenterService.GroupRepository,
            "find",
            return_value=[
                _group_doc(STORE_A, "Refaccionaria Norte"),
                _group_doc(STORE_B, "Autopartes Centro"),
            ],
        ),
    ):
        result = CallCenterService.find(CC_A, {})

    # Query must strictly scope to CC_A (no broad $or matching group_id without callcenter)
    assert "$or" not in captured_offer_query
    assert captured_offer_query.get("call_center_that_posted_offer._id") == CC_A
    assert set(captured_offer_query.get("group_id", {}).get("$in", [])) == {STORE_A, STORE_B}

    rows = result["part_requests"]
    assert len(rows) == 2

    row_a = next(r for r in rows if r["subscribed_group"]["group_id"] == STORE_A)
    row_b = next(r for r in rows if r["subscribed_group"]["group_id"] == STORE_B)

    # STORE_A has 0 offers for CC_A (both seller-direct $720 and rival CC_B $1,180 hidden!)
    assert row_a["subscribed_group"]["offers_count"] == 0
    assert row_a["subscribed_group"]["offer_summary"]["count"] == 0
    assert row_a["subscribed_group"]["offer_summary"]["latest_status"] is None
    assert row_a["subscribed_group"]["offer_summary"]["latest_price"] is None

    # STORE_B has CC_A's own $1,250 offer
    assert row_b["subscribed_group"]["offers_count"] == 1
    assert row_b["subscribed_group"]["offer_summary"]["count"] == 1
    assert row_b["subscribed_group"]["offer_summary"]["latest_brand"] == "Brembo"
    assert row_b["subscribed_group"]["offer_summary"]["latest_price"] == 1250.0
    assert row_b["subscribed_group"]["offer_summary"]["latest_status"] == "Pending_Approval"

    # Both emitted rows carry the full linked `subscribed_groups` list (excluding unlinked STORE_C)
    for row in rows:
        sg_ids = [g["group_id"] for g in row["subscribed_groups"]]
        assert sg_ids == [STORE_A, STORE_B]
        assert STORE_C not in sg_ids


def test_callcenter_find_attaches_isolated_callcenter_status():
    active_conns = [
        CallCenterConnection(_id=CONN_A, callcenter_id=CC_A, group_id=STORE_A),
        CallCenterConnection(_id=CONN_B, callcenter_id=CC_A, group_id=STORE_B),
    ]
    req_doc = _part_request_doc(REQ_1, sellers=[STORE_A, STORE_B])
    cc_status_docs = [
        {
            "_id": ObjectId(STATUS_1),
            "callcenter_id": CC_A,
            "group_id": STORE_A,
            "request_id": REQ_1,
            "status": "No_Inventory",
        }
    ]

    with (
        patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
        patch.object(CallCenterService.PartRequestRepository, "find_for_call_center", return_value=[req_doc]),
        patch.object(CallCenterService.PartRequestRepository, "distinct", return_value=[]),
        patch.object(CallCenterService.OfferRepository, "find", return_value=[]),
        patch.object(
            CallCenterService.CallCenterRequestStatusRepository,
            "find_many",
            return_value=cc_status_docs,
        ) as status_find,
        patch.object(
            CallCenterService.GroupRepository,
            "find",
            return_value=[
                _group_doc(STORE_A, "Refaccionaria Norte"),
                _group_doc(STORE_B, "Autopartes Centro"),
            ],
        ),
    ):
        result = CallCenterService.find(CC_A, {})

    assert status_find.call_count == 1
    rows = result["part_requests"]
    row_a = next(r for r in rows if r["subscribed_group"]["group_id"] == STORE_A)
    row_b = next(r for r in rows if r["subscribed_group"]["group_id"] == STORE_B)

    assert row_a["subscribed_group"]["callcenter_status"] == "No_Inventory"
    assert row_a["subscribed_group"]["callcenter_status_id"] == STATUS_1
    assert row_b["subscribed_group"]["callcenter_status"] is None
    assert row_b["subscribed_group"]["callcenter_status_id"] is None

    # Same status fields appear on subscribed_groups
    by_gid = {g["group_id"]: g for g in row_a["subscribed_groups"]}
    assert by_gid[STORE_A]["callcenter_status"] == "No_Inventory"
    assert by_gid[STORE_A]["callcenter_status_id"] == STATUS_1
    assert by_gid[STORE_B]["callcenter_status"] is None
    assert by_gid[STORE_B]["callcenter_status_id"] is None


def test_callcenter_find_offer_summary_prioritizes_active_and_surfaces_rejected():
    active_conns = [
        CallCenterConnection(_id=CONN_A, callcenter_id=CC_A, group_id=STORE_A),
        CallCenterConnection(_id=CONN_B, callcenter_id=CC_A, group_id=STORE_B),
    ]
    req_doc = _part_request_doc(REQ_1, sellers=[STORE_A, STORE_B])
    cc_a_group = _group_doc(CC_A, "CC Norte", is_callcenter=True)

    offers = [
        # STORE_A has ONLY a rejected offer from CC_A
        _offer_doc(
            REQ_1,
            STORE_A,
            "Brembo",
            1250.0,
            status="Rejected",
            cc_doc=cc_a_group,
            created_at=datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc),
        ),
        # STORE_B has an active Pending_Approval offer AND a newer Rejected offer
        _offer_doc(
            REQ_1,
            STORE_B,
            "Wagner",
            940.0,
            status="Pending_Approval",
            cc_doc=cc_a_group,
            created_at=datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc),
        ),
        _offer_doc(
            REQ_1,
            STORE_B,
            "Brembo",
            1250.0,
            status="Rejected",
            cc_doc=cc_a_group,
            created_at=datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
        ),
    ]

    with (
        patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
        patch.object(CallCenterService.PartRequestRepository, "find_for_call_center", return_value=[req_doc]),
        patch.object(CallCenterService.PartRequestRepository, "distinct", return_value=[]),
        patch.object(CallCenterService.OfferRepository, "find", return_value=offers),
        patch.object(CallCenterService.CallCenterRequestStatusRepository, "find_many", return_value=[]),
        patch.object(
            CallCenterService.GroupRepository,
            "find",
            return_value=[
                _group_doc(STORE_A, "Refaccionaria Norte"),
                _group_doc(STORE_B, "Autopartes Centro"),
            ],
        ),
    ):
        result = CallCenterService.find(CC_A, {})

    rows = result["part_requests"]
    row_a = next(r for r in rows if r["subscribed_group"]["group_id"] == STORE_A)
    row_b = next(r for r in rows if r["subscribed_group"]["group_id"] == STORE_B)

    assert row_a["subscribed_group"]["offers_count"] == 0
    assert row_a["subscribed_group"]["offer_summary"]["count"] == 0
    assert row_a["subscribed_group"]["offer_summary"]["rejected_count"] == 1
    assert row_a["subscribed_group"]["offer_summary"]["latest_status"] == "Rejected"

    assert row_b["subscribed_group"]["offers_count"] == 1
    assert row_b["subscribed_group"]["offer_summary"]["count"] == 1
    assert row_b["subscribed_group"]["offer_summary"]["rejected_count"] == 1
    assert row_b["subscribed_group"]["offer_summary"]["latest_status"] == "Pending_Approval"
    assert row_b["subscribed_group"]["offer_summary"]["latest_brand"] == "Wagner"
    assert row_b["subscribed_group"]["offer_summary"]["latest_price"] == 940.0


# ---------------------------------------------------------------------------
# 2. PartRequestService: find_by_id, siblings & vehicle endpoints for CC & Buyer
# ---------------------------------------------------------------------------


def test_part_request_find_by_id_for_cc_attaches_linked_subscribed_groups_and_isolates_offers():
    cc_a_group = _group_doc(CC_A, "CC Norte", is_callcenter=True, owner="cc-a-u1")
    cc_b_group = _group_doc(CC_B, "CC Express", is_callcenter=True, owner="cc-b-u1")
    store_a_group = _group_doc(STORE_A, "Refaccionaria Norte", owner="sa-u1")
    store_b_group = _group_doc(STORE_B, "Autopartes Centro", owner="sb-u1")
    store_c_group = _group_doc(STORE_C, "Refaccionaria Sur", owner="sc-u1")

    groups_map = {
        CC_A: cc_a_group,
        CC_B: cc_b_group,
        STORE_A: store_a_group,
        STORE_B: store_b_group,
        STORE_C: store_c_group,
    }
    req_doc = _part_request_doc(REQ_1, sellers=[STORE_A, STORE_B, STORE_C])
    all_offers = [
        _offer_doc(REQ_1, STORE_A, "Fritec", 720.0, status="Created", cc_doc=None),
        _offer_doc(REQ_1, STORE_A, "TRW", 1180.0, status="Pending_Approval", cc_doc=cc_b_group, cc_user="cc-b-u1"),
        _offer_doc(REQ_1, STORE_A, "Brembo", 1250.0, status="Pending_Approval", cc_doc=cc_a_group, cc_user="cc-a-u1"),
        _offer_doc(REQ_1, STORE_B, "Wagner", 940.0, status="Created", cc_doc=cc_a_group, cc_user="cc-a-u1"),
    ]
    active_conns = [
        CallCenterConnection(_id=CONN_A, callcenter_id=CC_A, group_id=STORE_A),
        CallCenterConnection(_id=CONN_B, callcenter_id=CC_A, group_id=STORE_B),
    ]
    cc_statuses = [
        {
            "_id": ObjectId(STATUS_1),
            "callcenter_id": CC_A,
            "group_id": STORE_B,
            "request_id": REQ_1,
            "status": "Rejected",
        }
    ]

    client = _build_pr_client(user_state={"uid": "cc-a-u1"}, group_selected=CC_A)

    with (
        patch.object(PartRequestService.partRequestRepository, "find_by_id", return_value=[req_doc]),
        patch.object(PartRequestService.partRequestRepository, "find_sister_part_requests", return_value=[]),
        patch.object(
            PartRequestService.offerRepository,
            "find",
            side_effect=lambda flt, projection=None: [o for o in all_offers if _match_mongo_filter(o, flt)],
        ),
        patch.object(
            PartRequestService.groupRepository,
            "find_many_by_string_ids",
            side_effect=lambda ids, projection=None: [groups_map[str(i)] for i in ids if str(i) in groups_map],
        ),
        patch.object(PartRequestService.callCenterConnectionRepository, "find_many", return_value=active_conns),
        patch.object(PartRequestService.callCenterRequestStatusRepository, "find_many", return_value=cc_statuses),
        patch.object(PartRequestService.listService, "get_followers_not_in_my_lists", return_value=[]),
        patch.object(PartRequestService, "__check_if_group_is_favorite", return_value=False),
        patch.object(PartRequestService, "__check_if_group_is_in_non_favorite_list", return_value=False),
        patch.object(PartRequestService, "_user_in_group", side_effect=lambda uid, gid: gid == CC_A),
        patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: gid == CC_A),
        patch.object(associate_auth, "linked_callcenter_ids_for_groups", return_value=[CC_A]),
    ):
        resp = client.get(f"/partRequest/{REQ_1}", headers={"GroupSelected": CC_A})

    assert resp.status_code == 200, resp.text
    body = resp.json()["body"]

    # Only CC_A's offers (Brembo $1,250 for STORE_A and Wagner $940 for STORE_B)
    returned_brands = sorted(o["brand"] for o in body["offers"])
    assert returned_brands == ["Brembo", "Wagner"]
    assert all(
        (o.get("call_center_that_posted_offer") or {}).get("_id") == CC_A
        for o in body["offers"]
    )

    # subscribed_groups contains ONLY CC_A's linked stores (STORE_A, STORE_B), never STORE_C
    sg_list = body["subscribed_groups"]
    assert [g["group_id"] for g in sg_list] == [STORE_A, STORE_B]
    by_gid = {g["group_id"]: g for g in sg_list}
    assert by_gid[STORE_A]["group_name"] == "Refaccionaria Norte"
    assert by_gid[STORE_A]["offers_count"] == 1
    assert by_gid[STORE_A]["offer_summary"]["latest_brand"] == "Brembo"
    assert by_gid[STORE_A]["callcenter_status"] is None
    assert by_gid[STORE_B]["group_name"] == "Autopartes Centro"
    assert by_gid[STORE_B]["offers_count"] == 1
    assert by_gid[STORE_B]["callcenter_status"] == "Rejected"
    assert by_gid[STORE_B]["callcenter_status_id"] == STATUS_1

    # __store_view still strips buyer uid and unlinked subscribedSellers
    assert "by" not in (body.get("last_change") or {})
    assert STORE_C not in (body.get("subscribedSellers") or [])


def test_part_request_siblings_and_vehicle_for_cc_scopes_offers_and_rejects_unlinked_403():
    cc_a_group = _group_doc(CC_A, "CC Norte", is_callcenter=True, owner="cc-a-u1")
    cc_b_group = _group_doc(CC_B, "CC Express", is_callcenter=True, owner="cc-b-u1")
    store_a_group = _group_doc(STORE_A, "Refaccionaria Norte", owner="sa-u1")
    store_b_group = _group_doc(STORE_B, "Autopartes Centro", owner="sb-u1")
    store_c_group = _group_doc(STORE_C, "Refaccionaria Sur", owner="sc-u1")

    groups_map = {
        CC_A: cc_a_group,
        CC_B: cc_b_group,
        STORE_A: store_a_group,
        STORE_B: store_b_group,
        STORE_C: store_c_group,
    }
    req_doc = _part_request_doc(REQ_1, sellers=[STORE_A, STORE_B, STORE_C])
    all_offers = [
        _offer_doc(REQ_1, STORE_A, "Fritec", 720.0, status="Created", cc_doc=None),
        _offer_doc(REQ_1, STORE_A, "TRW", 1180.0, status="Pending_Approval", cc_doc=cc_b_group, cc_user="cc-b-u1"),
        _offer_doc(REQ_1, STORE_A, "Brembo", 1250.0, status="Pending_Approval", cc_doc=cc_a_group, cc_user="cc-a-u1"),
        _offer_doc(REQ_1, STORE_B, "Wagner", 940.0, status="Created", cc_doc=cc_a_group, cc_user="cc-a-u1"),
    ]
    active_conns = [
        CallCenterConnection(_id=CONN_A, callcenter_id=CC_A, group_id=STORE_A),
        CallCenterConnection(_id=CONN_B, callcenter_id=CC_A, group_id=STORE_B),
    ]

    collection = MagicMock()
    collection.aggregate.side_effect = lambda pipeline: [
        {**req_doc, "createdAtDate": datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)}
    ]
    collection.find.return_value.sort.return_value.limit.return_value = [req_doc]

    client = _build_pr_client(user_state={"uid": "cc-a-u1"}, group_selected=CC_A)

    with (
        patch("app.config.database.db", {"PartRequests": collection}),
        patch.object(
            PartRequestService.offerRepository,
            "find",
            side_effect=lambda flt, projection=None: [o for o in all_offers if _match_mongo_filter(o, flt)],
        ),
        patch.object(
            PartRequestService.groupRepository,
            "find_many_by_string_ids",
            side_effect=lambda ids, projection=None: [groups_map[str(i)] for i in ids if str(i) in groups_map],
        ),
        patch.object(PartRequestService.callCenterConnectionRepository, "find_many", return_value=active_conns),
        patch.object(PartRequestService.callCenterRequestStatusRepository, "find_many", return_value=[]),
        patch.object(PartRequestService.listService, "get_followers_not_in_my_lists", return_value=[]),
        patch.object(PartRequestService, "__check_if_group_is_favorite", return_value=False),
        patch.object(PartRequestService, "__check_if_group_is_in_non_favorite_list", return_value=False),
        patch.object(PartRequestService, "_user_in_group", side_effect=lambda uid, gid: gid == CC_A),
    ):
        # Linked STORE_A -> 200 with ONLY CC_A's offer for STORE_A + subscribed_groups [STORE_A, STORE_B]
        res_ok = client.get(
            f"/partRequest/sibling-requests-with-offers/parent-1?offer_owner_group={STORE_A}",
            headers={"GroupSelected": CC_A},
        )
        assert res_ok.status_code == 200, res_ok.text
        parts = res_ok.json()["body"]
        assert len(parts) == 1
        assert [o["brand"] for o in parts[0]["offers"]] == ["Brembo"]
        assert [g["group_id"] for g in parts[0]["subscribed_groups"]] == [STORE_A, STORE_B]
        assert STORE_C not in [g["group_id"] for g in parts[0]["subscribed_groups"]]

        # Unlinked STORE_C -> 403 on sibling endpoint
        res_forbidden_sib = client.get(
            f"/partRequest/sibling-requests-with-offers/parent-1?offer_owner_group={STORE_C}",
            headers={"GroupSelected": CC_A},
        )
        assert res_forbidden_sib.status_code == 403

        # Unlinked STORE_C -> 403 on vehicle endpoint
        res_forbidden_veh = client.get(
            f"/partRequest/vehicle-requests-with-offers/{VEHICLE_1}?creator_group_id={BUYER_1}&offer_owner_group={STORE_C}",
            headers={"GroupSelected": CC_A},
        )
        assert res_forbidden_veh.status_code == 403


def test_part_request_buyer_view_strips_callcenter_fields_and_hides_rejected_cc_proposals():
    cc_a_group = _group_doc(CC_A, "CC Norte", is_callcenter=True, owner="cc-a-u1")
    cc_b_group = _group_doc(CC_B, "CC Express", is_callcenter=True, owner="cc-b-u1")
    store_a_group = _group_doc(STORE_A, "Refaccionaria Norte", owner="sa-u1")
    buyer_group = _group_doc(BUYER_1, "Taller Lupita", owner="buyer-u1")

    groups_map = {
        CC_A: cc_a_group,
        CC_B: cc_b_group,
        STORE_A: store_a_group,
        BUYER_1: buyer_group,
    }
    req_doc = _part_request_doc(REQ_1, sellers=[STORE_A])
    all_offers = [
        # Approved CC_A offer -> visible to buyer, but CC metadata MUST be stripped
        _offer_doc(REQ_1, STORE_A, "Brembo", 1250.0, status="Created", cc_doc=cc_a_group, cc_user="cc-a-u1"),
        # Seller-discarded CC_B offer -> MUST be hidden from buyer
        _offer_doc(REQ_1, STORE_A, "TRW", 1180.0, status="Rejected", cc_doc=cc_b_group, cc_user="cc-b-u1"),
        # Pending approval CC_A offer -> MUST be hidden from buyer (no commissioner)
        _offer_doc(REQ_1, STORE_A, "Wagner", 940.0, status="Pending_Approval", cc_doc=cc_a_group, cc_user="cc-a-u1"),
        # Direct seller offer -> visible to buyer
        _offer_doc(REQ_1, STORE_A, "Fritec", 720.0, status="Created", cc_doc=None, cc_user=None),
    ]

    collection = MagicMock()
    collection.aggregate.side_effect = lambda pipeline: [
        {**req_doc, "createdAtDate": datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)}
    ]

    buyer_client = _build_pr_client(user_state={"uid": "buyer-u1"}, group_selected=BUYER_1)

    with (
        patch("app.config.database.db", {"PartRequests": collection}),
        patch.object(PartRequestService.partRequestRepository, "find_by_id", return_value=[req_doc]),
        patch.object(PartRequestService.partRequestRepository, "find_sister_part_requests", return_value=[]),
        patch.object(
            PartRequestService.offerRepository,
            "find",
            side_effect=lambda flt, projection=None: [o for o in all_offers if _match_mongo_filter(o, flt)],
        ),
        patch.object(
            PartRequestService.groupRepository,
            "find_many_by_string_ids",
            side_effect=lambda ids, projection=None: [groups_map[str(i)] for i in ids if str(i) in groups_map],
        ),
        patch.object(PartRequestService.listService, "get_followers_not_in_my_lists", return_value=[]),
        patch.object(PartRequestService, "__check_if_group_is_favorite", return_value=False),
        patch.object(PartRequestService, "__check_if_group_is_in_non_favorite_list", return_value=False),
        patch.object(PartRequestService, "_user_in_group", side_effect=lambda uid, gid: gid == BUYER_1),
        patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: gid == BUYER_1),
        patch.object(associate_auth, "linked_callcenter_ids_for_groups", return_value=[]),
    ):
        res_id = buyer_client.get(f"/partRequest/{REQ_1}", headers={"GroupSelected": BUYER_1})
        res_sib = buyer_client.get(
            "/partRequest/sibling-requests-with-offers/parent-1",
            headers={"GroupSelected": BUYER_1},
        )
        # Even if buyer filters by offer_owner_group=STORE_A, CC metadata must stay stripped & rejected CC hidden
        res_sib_filtered = buyer_client.get(
            f"/partRequest/sibling-requests-with-offers/parent-1?offer_owner_group={STORE_A}",
            headers={"GroupSelected": BUYER_1},
        )

    assert res_id.status_code == 200, res_id.text
    assert res_sib.status_code == 200, res_sib.text
    assert res_sib_filtered.status_code == 200, res_sib_filtered.text

    for offers_list in (
        res_id.json()["body"]["offers"],
        res_sib.json()["body"][0]["offers"],
        res_sib_filtered.json()["body"][0]["offers"],
    ):
        assert sorted(o["brand"] for o in offers_list) == ["Brembo", "Fritec"]
        for offer in offers_list:
            assert "call_center_that_posted_offer" not in offer
            assert "call_center_user_that_posted_offer" not in offer


def test_part_request_seller_view_keeps_callcenter_attribution_and_rejected_proposals():
    cc_a_group = _group_doc(CC_A, "CC Norte", is_callcenter=True, owner="cc-a-u1")
    cc_b_group = _group_doc(CC_B, "CC Express", is_callcenter=True, owner="cc-b-u1")
    store_a_group = _group_doc(STORE_A, "Refaccionaria Norte", owner="sa-u1")

    groups_map = {
        CC_A: cc_a_group,
        CC_B: cc_b_group,
        STORE_A: store_a_group,
    }
    req_doc = _part_request_doc(REQ_1, sellers=[STORE_A])
    all_offers = [
        _offer_doc(REQ_1, STORE_A, "Fritec", 720.0, status="Created", cc_doc=None),
        _offer_doc(REQ_1, STORE_A, "Brembo", 1250.0, status="Pending_Approval", cc_doc=cc_a_group, cc_user="cc-a-u1"),
        _offer_doc(REQ_1, STORE_A, "TRW", 1180.0, status="Rejected", cc_doc=cc_b_group, cc_user="cc-b-u1"),
    ]

    collection = MagicMock()
    collection.aggregate.side_effect = lambda pipeline: [
        {**req_doc, "createdAtDate": datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)}
    ]

    seller_client = _build_pr_client(user_state={"uid": "sa-u1"}, group_selected=STORE_A)

    with (
        patch("app.config.database.db", {"PartRequests": collection}),
        patch.object(
            PartRequestService.offerRepository,
            "find",
            side_effect=lambda flt, projection=None: [o for o in all_offers if _match_mongo_filter(o, flt)],
        ),
        patch.object(
            PartRequestService.groupRepository,
            "find_many_by_string_ids",
            side_effect=lambda ids, projection=None: [groups_map[str(i)] for i in ids if str(i) in groups_map],
        ),
        patch.object(PartRequestService.listService, "get_followers_not_in_my_lists", return_value=[]),
        patch.object(PartRequestService, "__check_if_group_is_favorite", return_value=False),
        patch.object(PartRequestService, "__check_if_group_is_in_non_favorite_list", return_value=False),
        patch.object(PartRequestService, "_user_in_group", side_effect=lambda uid, gid: gid == STORE_A),
    ):
        resp = seller_client.get(
            f"/partRequest/sibling-requests-with-offers/parent-1?offer_owner_group={STORE_A}",
            headers={"GroupSelected": STORE_A},
        )

    assert resp.status_code == 200, resp.text
    offers = resp.json()["body"][0]["offers"]
    by_brand = {o["brand"]: o for o in offers}
    assert set(by_brand.keys()) == {"Fritec", "Brembo", "TRW"}
    assert by_brand["Brembo"]["call_center_that_posted_offer"]["_id"] == CC_A
    assert by_brand["TRW"]["call_center_that_posted_offer"]["_id"] == CC_B
    assert by_brand["TRW"]["status"] == "Rejected"


def test_p1_8_callcenter_find_fails_closed_when_all_offers_lack_cc_field():
    active_conns = [
        CallCenterConnection(_id=CONN_A, callcenter_id=CC_A, group_id=STORE_A),
    ]
    req_doc = _part_request_doc(REQ_1, sellers=[STORE_A])
    # Seller-direct offers with NO call_center_that_posted_offer key at all
    unattributed_offers = [
        {
            "_id": ObjectId(),
            "request_id": REQ_1,
            "group_id": STORE_A,
            "status": "Created",
            "brand": "Fritec",
            "price": 720.0,
            "createdAt": datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc),
        }
    ]

    with (
        patch.object(CallCenterService.CallCenterConnectionRepository, "find_many", return_value=active_conns),
        patch.object(CallCenterService.PartRequestRepository, "find_for_call_center", return_value=[req_doc]),
        patch.object(CallCenterService.PartRequestRepository, "distinct", return_value=[]),
        patch.object(CallCenterService.OfferRepository, "find", return_value=unattributed_offers),
        patch.object(CallCenterService.CallCenterRequestStatusRepository, "find_many", return_value=[]),
        patch.object(
            CallCenterService.GroupRepository,
            "find",
            return_value=[_group_doc(STORE_A, "Refaccionaria Norte")],
        ),
    ):
        result = CallCenterService.find(CC_A, {})

    rows = result["part_requests"]
    assert len(rows) == 1
    assert rows[0]["subscribed_group"]["offers_count"] == 0
    assert rows[0]["subscribed_group"]["offer_summary"]["count"] == 0
    assert rows[0]["subscribed_group"]["offer_summary"]["latest_price"] is None
