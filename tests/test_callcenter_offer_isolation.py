"""Call-center offer read isolation, buyer metadata redaction, and seller approve/discard/restore transitions."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from bson import ObjectId
from fastapi import FastAPI, Request

from app.dependencies import associate_auth, group_auth
from app.repositories import OfferRepository
from app.routers import OfferRouter
from app.schemas.Offer import Offer, OfferStatus
from app.schemas.PartRequest import PartRequest, PartRequestStatus
from app.services import OfferService
from tests.asgi_client import AsgiClient

CC_A = "64b8f0f0f0f0f0f0f0f00001"
CC_B = "64b8f0f0f0f0f0f0f0f00002"
STORE_1 = "64b8f0f0f0f0f0f0f0f00011"
STORE_2 = "64b8f0f0f0f0f0f0f0f00012"
UNLINKED_STORE = "64b8f0f0f0f0f0f0f0f00013"
FOREIGN_STORE = "64b8f0f0f0f0f0f0f0f00014"
BUYER_1 = "64b8f0f0f0f0f0f0f0f00021"
REQ_1 = "64b8f0f0f0f0f0f0f0f00051"
OFFER_SELLER = "64b8f0f0f0f0f0f0f0f00101"
OFFER_CC_A = "64b8f0f0f0f0f0f0f0f00102"
OFFER_CC_B = "64b8f0f0f0f0f0f0f0f00103"
OFFER_CC_A_REJECTED = "64b8f0f0f0f0f0f0f0f00104"
OFFER_CC_A_APPROVED = "64b8f0f0f0f0f0f0f0f00105"
OFFER_CC_A_STORE2 = "64b8f0f0f0f0f0f0f0f00106"


def _build_client(user_state=None, group_selected=None) -> AsgiClient:
    app = FastAPI()

    @app.middleware("http")
    async def inject_state(request: Request, call_next):
        if user_state is not None:
            request.state.user = user_state
        if group_selected is not None:
            request.state.groupSelected = group_selected
        return await call_next(request)

    app.include_router(OfferRouter.offerRouter)
    return AsgiClient(app)


def _group_doc(gid: str, name: str, *, is_callcenter: bool = False, owner: str = "owner-1", users=None) -> dict:
    return {
        "_id": ObjectId(gid),
        "name": name,
        "type": 1,
        "state": "CDMX",
        "city": "CDMX",
        "group_store_type": 1,
        "owner": owner,
        "users": list(users) if users is not None else [owner],
        "is_callcenter": is_callcenter,
    }


def _part_request_doc(
    req_id: str = REQ_1,
    creator_group: str = BUYER_1,
    sellers=None,
    status: str = PartRequestStatus.CREATED.value,
    commissioner_group=None,
) -> dict:
    return {
        "_id": ObjectId(req_id),
        "creatorUser": "buyer-u1",
        "creatorGroup": creator_group,
        "commissioner_group": commissioner_group,
        "vehicleId": "veh-1",
        "subscribedSellers": list(sellers if sellers is not None else [STORE_1]),
        "subscribedFollowers": [],
        "status": status,
        "part": {
            "tipoParteDescripcion": "Balata delantera",
            "position": "Delantera",
            "unitOfMeasure": "Juego",
            "amount": 1,
        },
        "vehicleInformation": {
            "group": creator_group,
            "user": "buyer-u1",
            "maker": "Nissan",
            "model": "Versa",
            "subModel": "Advance",
            "year": "2020",
            "engine": "1.6L",
        },
        "createdAt": datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc),
        "updatedAt": datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc),
    }


def _offer_doc(
    offer_id: str,
    group_id: str = STORE_1,
    *,
    brand: str = "Brembo",
    price: float = 1200.0,
    status: str = OfferStatus.created.value,
    cc_id: str | None = None,
    cc_name: str | None = None,
    cc_user: str | None = None,
    request_id: str = REQ_1,
) -> dict:
    doc = {
        "_id": ObjectId(offer_id),
        "request_id": request_id,
        "user_uid": cc_user or "seller-u1",
        "group_id": group_id,
        "brand": brand,
        "guarantee": "6 meses",
        "price": price,
        "unit_of_measure": "Juego",
        "to_be_delivered_time": None,
        "code": "BR-01",
        "location": None,
        "photos": [],
        "internalComments": "",
        "publicComments": "",
        "status": status,
        "type": "PartOffer",
        "group_info": _group_doc(group_id, f"Tienda {group_id[-2:]}"),
        "createdAt": datetime(2026, 12, 16, 10, 5, tzinfo=timezone.utc),
        "updatedAt": datetime(2026, 12, 16, 10, 5, tzinfo=timezone.utc),
        "call_center_that_posted_offer": (
            _group_doc(cc_id, cc_name or "CC", is_callcenter=True) if cc_id else None
        ),
        "call_center_user_that_posted_offer": cc_user,
    }
    return doc


def _get_dotted(doc: dict, path: str):
    cur = doc
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _matches_mongo(doc: dict, filt: dict) -> bool:
    for key, expected in filt.items():
        if key == "$or":
            if not any(_matches_mongo(doc, clause) for clause in expected):
                return False
            continue
        actual = _get_dotted(doc, key)
        if isinstance(actual, ObjectId):
            actual = str(actual)
        if isinstance(expected, dict):
            if "$in" in expected and actual not in [str(v) if isinstance(v, ObjectId) else v for v in expected["$in"]]:
                return False
            if "$nin" in expected and actual in expected["$nin"]:
                return False
            if "$ne" in expected and actual == expected["$ne"]:
                return False
        else:
            if actual != expected:
                return False
    return True


def _fake_aggregate_over(docs: list[dict]):
    def _aggregate(pipeline):
        match_stage = next((s["$match"] for s in pipeline if "$match" in s), {})
        return [dict(d) for d in docs if _matches_mongo(d, match_stage)]

    return _aggregate


# ---------------------------------------------------------------------------
# 1. OfferRepository.find_by_request_id_and_group filters
# ---------------------------------------------------------------------------


class TestOfferRepositoryCallCenterIsolation:
    def test_repo_callcenter_id_with_store_group_filters_both_cc_and_store(self):
        captured = {}

        def _capture(pipeline):
            captured["match"] = pipeline[0]["$match"]
            return []

        fake_coll = MagicMock()
        fake_coll.aggregate.side_effect = _capture
        with patch.object(OfferRepository.database, "db", {"Offers": fake_coll}):
            OfferRepository.find_by_request_id_and_group(
                REQ_1, [STORE_1], is_callcenter=True, callcenter_id=CC_A
            )

        assert captured["match"] == {
            "request_id": REQ_1,
            "call_center_that_posted_offer._id": CC_A,
            "group_id": {"$in": [STORE_1]},
        }

    def test_repo_callcenter_id_with_cc_group_filters_only_cc(self):
        captured = {}

        def _capture(pipeline):
            captured["match"] = pipeline[0]["$match"]
            return []

        fake_coll = MagicMock()
        fake_coll.aggregate.side_effect = _capture
        with patch.object(OfferRepository.database, "db", {"Offers": fake_coll}):
            OfferRepository.find_by_request_id_and_group(
                REQ_1, [CC_A], is_callcenter=True, callcenter_id=CC_A
            )

        assert captured["match"] == {
            "request_id": REQ_1,
            "call_center_that_posted_offer._id": CC_A,
        }

    def test_repo_legacy_is_callcenter_without_callcenter_id_never_leaks_other_store_direct_offers(self):
        docs = [
            _offer_doc(OFFER_SELLER, STORE_1, brand="Fritec", status="Created", cc_id=None),
            _offer_doc(OFFER_CC_A, STORE_1, brand="Brembo", status="Pending_Approval", cc_id=CC_A, cc_name="CC Norte"),
            _offer_doc(OFFER_CC_B, STORE_1, brand="TRW", status="Created", cc_id=CC_B, cc_name="CC Express"),
        ]
        fake_coll = MagicMock()
        fake_coll.aggregate.side_effect = _fake_aggregate_over(docs)
        with patch.object(OfferRepository.database, "db", {"Offers": fake_coll}):
            res = OfferRepository.find_by_request_id_and_group(REQ_1, [CC_A, STORE_1], is_callcenter=True)

        assert [str(o["_id"]) for o in res] == [OFFER_CC_A]


# ---------------------------------------------------------------------------
# 2. GET /offer/find_by_request_id_and_group — CC isolation, 403 unlinked, seller full view
# ---------------------------------------------------------------------------


class TestOfferReadIsolationAndRedaction:
    def _groups_map(self):
        return {
            CC_A: _group_doc(CC_A, "CC Norte", is_callcenter=True, owner="cc-a-owner", users=["cc-a-owner", "cc-a-agent"]),
            CC_B: _group_doc(CC_B, "CC Express", is_callcenter=True, owner="cc-b-owner", users=["cc-b-owner", "cc-b-agent"]),
            STORE_1: _group_doc(STORE_1, "Refaccionaria Uno", is_callcenter=False, owner="seller-1"),
            STORE_2: _group_doc(STORE_2, "Refaccionaria Dos", is_callcenter=False, owner="seller-2"),
            UNLINKED_STORE: _group_doc(UNLINKED_STORE, "Tienda Ajena", is_callcenter=False, owner="seller-x"),
            BUYER_1: _group_doc(BUYER_1, "Taller Comprador", is_callcenter=False, owner="buyer-u1"),
        }

    def _seed_offers(self):
        return [
            _offer_doc(OFFER_SELLER, STORE_1, brand="Fritec", price=720.0, status="Created", cc_id=None),
            _offer_doc(
                OFFER_CC_A,
                STORE_1,
                brand="Brembo",
                price=1250.0,
                status="Pending_Approval",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            ),
            _offer_doc(
                OFFER_CC_B,
                STORE_1,
                brand="Brembo",
                price=1180.0,
                status="Created",
                cc_id=CC_B,
                cc_name="CC Express",
                cc_user="cc-b-agent",
            ),
            _offer_doc(
                OFFER_CC_A_STORE2,
                STORE_2,
                brand="Wagner",
                price=940.0,
                status="Pending_Approval",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            ),
        ]

    def test_cc_cannot_see_seller_direct_offers_or_rival_cc_offers_on_find_by_request_id_and_group(self):
        groups = self._groups_map()
        offers = self._seed_offers()
        fake_coll = MagicMock()
        fake_coll.aggregate.side_effect = _fake_aggregate_over(offers)

        client_cc_a = _build_client(
            user_state={"uid": "cc-a-agent", "super_admin": False},
            group_selected=CC_A,
        )

        with (
            patch.object(OfferRepository.database, "db", {"Offers": fake_coll}),
            patch.object(OfferService.partRequestRepository, "find_by_id", return_value=[_part_request_doc(sellers=[STORE_1, STORE_2])]),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.listService, "get_followers_list", return_value=[]),
            patch.object(OfferService.listsRepository, "find", return_value=[]),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
            patch.object(
                associate_auth,
                "assert_callcenter_manages_store",
                side_effect=lambda cc, sg: cc == CC_A and sg in (STORE_1, STORE_2),
            ),
        ):
            # 1) CC_A viewing linked STORE_1 sees ONLY CC_A's offer for STORE_1
            res_store1 = client_cc_a.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={STORE_1}"
            )
            assert res_store1.status_code == 200, res_store1.text
            body_store1 = res_store1.json()["body"]
            assert [o["_id"] for o in body_store1] == [OFFER_CC_A]
            assert body_store1[0]["call_center_that_posted_offer"]["_id"] == CC_A

            # 2) CC_A viewing group_id=CC_A sees ONLY CC_A's offers (STORE_1 + STORE_2), never seller direct or CC_B
            res_cc = client_cc_a.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={CC_A}"
            )
            assert res_cc.status_code == 200, res_cc.text
            body_cc = res_cc.json()["body"]
            assert {o["_id"] for o in body_cc} == {OFFER_CC_A, OFFER_CC_A_STORE2}

            # 3) CC_A requesting UNLINKED_STORE gets 403 (not 500)
            res_unlinked = client_cc_a.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={UNLINKED_STORE}"
            )
            assert res_unlinked.status_code == 403, res_unlinked.text

    def test_seller_store_sees_all_offers_for_store_with_callcenter_metadata_intact(self):
        groups = self._groups_map()
        offers = [
            *self._seed_offers(),
            _offer_doc(
                OFFER_CC_A_REJECTED,
                STORE_1,
                brand="Monroe",
                price=890.0,
                status="Rejected",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            ),
        ]
        fake_coll = MagicMock()
        fake_coll.aggregate.side_effect = _fake_aggregate_over(offers)

        client_seller = _build_client(
            user_state={"uid": "seller-1", "super_admin": False},
            group_selected=STORE_1,
        )

        with (
            patch.object(OfferRepository.database, "db", {"Offers": fake_coll}),
            patch.object(OfferService.partRequestRepository, "find_by_id", return_value=[_part_request_doc(sellers=[STORE_1, STORE_2])]),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.listService, "get_followers_list", return_value=[]),
            patch.object(OfferService.listsRepository, "find", return_value=[]),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
        ):
            res = client_seller.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={STORE_1}"
            )

        assert res.status_code == 200, res.text
        body = res.json()["body"]
        by_id = {o["_id"]: o for o in body}
        # Seller sees own + CC_A pending + CC_B approved + CC_A discarded (4 offers for STORE_1; not STORE_2)
        assert set(by_id.keys()) == {OFFER_SELLER, OFFER_CC_A, OFFER_CC_B, OFFER_CC_A_REJECTED}
        assert by_id[OFFER_SELLER]["call_center_that_posted_offer"] is None
        assert by_id[OFFER_CC_A]["call_center_that_posted_offer"]["_id"] == CC_A
        assert by_id[OFFER_CC_B]["call_center_that_posted_offer"]["_id"] == CC_B
        assert by_id[OFFER_CC_A_REJECTED]["call_center_that_posted_offer"]["_id"] == CC_A
        assert by_id[OFFER_CC_A_REJECTED]["status"] == "Rejected"

    def test_buyer_never_sees_callcenter_metadata_pending_approval_or_rejected_cc_offers(self):
        groups = self._groups_map()
        offers = [
            _offer_doc(OFFER_SELLER, STORE_1, brand="Fritec", price=720.0, status="Created", cc_id=None),
            _offer_doc(
                OFFER_CC_A,
                STORE_1,
                brand="Brembo",
                price=1250.0,
                status="Pending_Approval",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            ),
            _offer_doc(
                OFFER_CC_A_REJECTED,
                STORE_1,
                brand="Monroe",
                price=890.0,
                status="Rejected",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            ),
            _offer_doc(
                OFFER_CC_A_APPROVED,
                STORE_1,
                brand="TRW",
                price=1100.0,
                status="Created",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            ),
        ]
        fake_coll = MagicMock()
        fake_coll.aggregate.side_effect = _fake_aggregate_over(offers)

        client_buyer = _build_client(
            user_state={"uid": "buyer-u1", "super_admin": False},
            group_selected=BUYER_1,
        )

        with (
            patch.object(OfferRepository.database, "db", {"Offers": fake_coll}),
            patch.object(OfferService.partRequestRepository, "find_by_id", return_value=[_part_request_doc(sellers=[STORE_1])]),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.listService, "get_followers_list", return_value=[]),
            patch.object(OfferService.listsRepository, "find", return_value=[]),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
        ):
            res = client_buyer.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={BUYER_1}"
            )

        assert res.status_code == 200, res.text
        body = res.json()["body"]
        assert {o["_id"] for o in body} == {OFFER_SELLER, OFFER_CC_A_APPROVED}
        for offer_item in body:
            assert "call_center_that_posted_offer" not in offer_item
            assert "call_center_user_that_posted_offer" not in offer_item
            assert offer_item["group_id"] == STORE_1

    def test_buyer_find_request_offers_by_groups_hides_rejected_and_pending_cc_and_strips_metadata(self):
        pr_doc = _part_request_doc(sellers=[STORE_1, STORE_2, UNLINKED_STORE])
        store1_approved_cc = _offer_doc(
            OFFER_CC_A_APPROVED,
            STORE_1,
            brand="TRW",
            price=1100.0,
            status="Created",
            cc_id=CC_A,
            cc_name="CC Norte",
            cc_user="cc-a-agent",
        )
        store2_rejected_cc = _offer_doc(
            OFFER_CC_A_REJECTED,
            STORE_2,
            brand="Monroe",
            price=890.0,
            status="Rejected",
            cc_id=CC_A,
            cc_name="CC Norte",
            cc_user="cc-a-agent",
        )
        unlinked_pending_cc = _offer_doc(
            OFFER_CC_A,
            UNLINKED_STORE,
            brand="Brembo",
            price=1250.0,
            status="Pending_Approval",
            cc_id=CC_A,
            cc_name="CC Norte",
            cc_user="cc-a-agent",
        )

        group_docs = [
            _group_doc(STORE_1, "Refac Uno"),
            _group_doc(STORE_2, "Refac Dos"),
            _group_doc(UNLINKED_STORE, "Refac Tres"),
        ]

        with (
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=pr_doc),
            patch.object(OfferService, "_find_existing_order_for_selection", return_value=None),
            patch.object(
                OfferService.offerRepository,
                "find_by_request_id_and_group",
                return_value=[store1_approved_cc, store2_rejected_cc, unlinked_pending_cc],
            ),
            patch.object(
                OfferService.requestStatusByGroupRepository,
                "find_by_request_id_and_groups",
                return_value=[],
                create=True,
            ),
            patch.object(OfferService.groupRepository, "find_many_by_string_ids", return_value=group_docs),
        ):
            result = OfferService.find_request_offers_by_groups(REQ_1)

        assert [g["_id"] for g in result["have_offered"]] == [STORE_1]
        assert result["have_offered"][0]["offer_summary"]["offer_id"] == OFFER_CC_A_APPROVED
        assert result["have_offered"][0]["offer_summary"]["price"] == 1100.0
        # STORE_2 (only discarded CC offer) and UNLINKED_STORE (only unapproved CC offer) are NOT offered and NOT no_stock
        assert set(g["_id"] for g in result["have_not_offered"]) == {STORE_2, UNLINKED_STORE}
        assert result["no_stock"] == []
        assert result["rejected"] == []

        # Direct helper check
        redacted = OfferService.redact_buyer_callcenter_fields(dict(store1_approved_cc))
        assert "call_center_that_posted_offer" not in redacted
        assert "call_center_user_that_posted_offer" not in redacted


# ---------------------------------------------------------------------------
# 3. POST /offer/change-offer-status — Seller approve / discard / restore authz & transitions
# ---------------------------------------------------------------------------


class TestSellerApproveDiscardRestoreTransitions:
    def _pending_cc_offer(self) -> Offer:
        return Offer(
            **_offer_doc(
                OFFER_CC_A,
                STORE_1,
                brand="Brembo",
                price=1250.0,
                status="Pending_Approval",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            )
        )

    def _rejected_cc_offer(self) -> Offer:
        return Offer(
            **_offer_doc(
                OFFER_CC_A,
                STORE_1,
                brand="Brembo",
                price=1250.0,
                status="Rejected",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            )
        )

    def _direct_seller_offer(self, status_val: str = "Created") -> Offer:
        return Offer(
            **_offer_doc(
                OFFER_SELLER,
                STORE_1,
                brand="Fritec",
                price=720.0,
                status=status_val,
                cc_id=None,
            )
        )

    def test_cc_and_foreign_store_and_unauth_blocked_from_approve_discard_restore(self):
        pr = PartRequest(**_part_request_doc())

        # 1) Unauthenticated -> 401
        unauth = _build_client(user_state=None, group_selected=STORE_1)
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._pending_cc_offer()),
        ):
            assert unauth.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Created"},
            ).status_code == 401
            assert unauth.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Rejected"},
            ).status_code == 401

        # 2) Call Center (GroupSelected=CC_A) -> 403 on approve, discard, restore, and seller-direct discard
        cc_client = _build_client(
            user_state={"uid": "cc-agent", "super_admin": False},
            group_selected=CC_A,
        )
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._pending_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
        ):
            assert cc_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Created"},
            ).status_code == 403
            assert cc_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Rejected"},
            ).status_code == 403

        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._rejected_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
        ):
            assert cc_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Pending_Approval"},
            ).status_code == 403

        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._direct_seller_offer()),
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
        ):
            assert cc_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_SELLER, "status": "Rejected"},
            ).status_code == 403

        # 3) Foreign store -> 403
        foreign_client = _build_client(
            user_state={"uid": "foreign-u", "super_admin": False},
            group_selected=FOREIGN_STORE,
        )
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._pending_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == FOREIGN_STORE),
        ):
            assert foreign_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Rejected"},
            ).status_code == 403

        # 4) Spoofed GroupSelected=STORE_1 by non-member -> 403
        spoof_client = _build_client(
            user_state={"uid": "cc-agent", "super_admin": False},
            group_selected=STORE_1,
        )
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._pending_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", return_value=False),
        ):
            assert spoof_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Created"},
            ).status_code == 403

    def test_seller_approves_discards_and_restores_cc_offer_and_handles_409_on_offer_selected(self):
        pr_open = PartRequest(**_part_request_doc(status=PartRequestStatus.CREATED.value))
        pr_closed = PartRequest(**_part_request_doc(status=PartRequestStatus.OFFER_SELECTED.value))
        seller_client = _build_client(
            user_state={"uid": "seller-1", "super_admin": False},
            group_selected=STORE_1,
        )

        # 1) Seller approves: Pending_Approval -> Created
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr_open),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._pending_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_offer,
            patch.object(OfferService, "_resolve_decisions_quietly") as resolve_decisions,
            patch.object(OfferService.groupRepository, "find_by_id", return_value=_group_doc(STORE_1, "Refac Uno")),
            patch("app.services.notification_fanout.fanout_callcenter_offer_approved") as fanout_approved,
        ):
            res = seller_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Created"},
            )
            assert res.status_code == 200, res.text
            assert res.json()["body"]["status"] == "Created"
            edit_offer.assert_called_once()
            resolve_decisions.assert_called_once_with(f"offer:{OFFER_CC_A}:approve")
            fanout_approved.assert_called_once()

        # 2) Seller discards: Pending_Approval -> Rejected (resolves approve decision, NO approval/buyer fanout)
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr_open),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._pending_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_offer,
            patch.object(OfferService, "_resolve_decisions_quietly") as resolve_decisions,
            patch("app.services.notification_fanout.fanout_callcenter_offer_approved") as fanout_approved,
            patch("app.services.notification_fanout.fanout_offer_selected") as fanout_selected,
        ):
            res = seller_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Rejected"},
            )
            assert res.status_code == 200, res.text
            assert res.json()["body"]["status"] == "Rejected"
            edit_offer.assert_called_once()
            resolve_decisions.assert_called_once_with(f"offer:{OFFER_CC_A}:approve")
            fanout_approved.assert_not_called()
            fanout_selected.assert_not_called()

        # 3) Seller restores: Rejected -> Pending_Approval on open request
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr_open),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._rejected_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_offer,
        ):
            res = seller_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Pending_Approval"},
            )
            assert res.status_code == 200, res.text
            assert res.json()["body"]["status"] == "Pending_Approval"
            edit_offer.assert_called_once()

        # 4) Seller restore blocked with 409 when part_request is OFFER_SELECTED
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr_closed),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._rejected_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_offer,
        ):
            res = seller_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Pending_Approval"},
            )
            assert res.status_code == 409, res.text
            edit_offer.assert_not_called()

        # 5) Seller restore blocked with 409 when offer is NOT a call-center proposal
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr_open),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._direct_seller_offer("Rejected")),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_offer,
        ):
            res = seller_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_SELLER, "status": "Pending_Approval"},
            )
            assert res.status_code == 409, res.text
            edit_offer.assert_not_called()

        # 6) Seller cannot discard an already Selected offer (409)
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr_closed),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._direct_seller_offer("Selected")),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda u, g: g == STORE_1),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_offer,
        ):
            res = seller_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_SELLER, "status": "Rejected"},
            )
            assert res.status_code == 409, res.text
            edit_offer.assert_not_called()

        # 7) super_admin can discard and restore even with different GroupSelected
        admin_client = _build_client(
            user_state={"uid": "admin-1", "super_admin": True},
            group_selected=CC_A,
        )
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr_open),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._pending_cc_offer()),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_offer,
            patch.object(OfferService, "_resolve_decisions_quietly"),
        ):
            res_admin = admin_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Rejected"},
            )
            assert res_admin.status_code == 200, res_admin.text
            assert res_admin.json()["body"]["status"] == "Rejected"
            edit_offer.assert_called_once()

    def test_header_groupselected_enforces_isolation_and_400_missing_part_request_not_500(self):
        # No request.state.groupSelected injected — relies on HTTP GroupSelected header
        client_hdr = _build_client(
            user_state={"uid": "cc-a-agent", "super_admin": False},
            group_selected=None,
        )
        groups = {
            CC_A: _group_doc(CC_A, "CC Norte", is_callcenter=True, owner="cc-a-owner", users=["cc-a-owner", "cc-a-agent"]),
            STORE_1: _group_doc(STORE_1, "Refac Uno", is_callcenter=False, owner="seller-1"),
        }

        # Missing PartRequest returns 400 (not wrapped into 500!)
        with (
            patch.object(OfferService.partRequestRepository, "find_by_id", return_value=[]),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "cc-a-agent" and gid == CC_A),
        ):
            res_400 = client_hdr.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={STORE_1}",
                headers={"GroupSelected": CC_A},
            )
            assert res_400.status_code == 400, res_400.text

        # Unlinked store via GroupSelected header returns 403
        with (
            patch.object(OfferService.partRequestRepository, "find_by_id", return_value=[_part_request_doc()]),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "cc-a-agent" and gid == CC_A),
            patch.object(associate_auth, "assert_callcenter_manages_store", return_value=False),
        ):
            res_403 = client_hdr.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={UNLINKED_STORE}",
                headers={"GroupSelected": CC_A},
            )
            assert res_403.status_code == 403, res_403.text

        # CC header trying to approve its own offer gets 403
        pr = PartRequest(**_part_request_doc())
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: self._pending_cc_offer()),
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
        ):
            res_status_403 = client_hdr.post(
                "/offer/change-offer-status",
                headers={"GroupSelected": CC_A},
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Created"},
            )
            assert res_status_403.status_code == 403, res_status_403.text


# ---------------------------------------------------------------------------
# 4. Regression tests for P0 #1 (seller edit CC offer), P0 #2 (change_offer_status Created),
#    P0 #3 (find_by_request_id_and_group auth & OID validation), P1 #5 (find_by_group status leaks)
# ---------------------------------------------------------------------------


class TestBranchReviewHardeningRegressions:
    def _groups(self):
        return {
            CC_A: _group_doc(CC_A, "CC Norte", is_callcenter=True, owner="cc-a-owner", users=["cc-a-owner", "cc-a-agent"]),
            CC_B: _group_doc(CC_B, "CC Express", is_callcenter=True, owner="cc-b-owner", users=["cc-b-owner", "cc-b-agent"]),
            STORE_1: _group_doc(STORE_1, "Refaccionaria Uno", is_callcenter=False, owner="seller-1", users=["seller-1"]),
            BUYER_1: _group_doc(BUYER_1, "Taller Comprador", is_callcenter=False, owner="buyer-u1", users=["buyer-u1"]),
        }

    def test_p0_1_seller_editing_cc_offer_preserves_attribution_and_keeps_created_status(self):
        groups = self._groups()
        existing_pending = _offer_doc(
            OFFER_CC_A,
            STORE_1,
            brand="Brembo",
            price=1250.0,
            status="Pending_Approval",
            cc_id=CC_A,
            cc_name="CC Norte",
            cc_user="cc-a-agent",
        )
        existing_approved = _offer_doc(
            OFFER_CC_A_APPROVED,
            STORE_1,
            brand="TRW",
            price=1100.0,
            status="Created",
            cc_id=CC_A,
            cc_name="CC Norte",
            cc_user="cc-a-agent",
        )
        seller_client = _build_client(
            user_state={"uid": "seller-1", "super_admin": False},
            group_selected=STORE_1,
        )

        captured_updates = []

        def _fake_edit_from(oid, data):
            captured_updates.append((oid, dict(data)))
            base = existing_pending if oid == OFFER_CC_A else existing_approved
            out = {**base, "_id": ObjectId(oid)}
            if isinstance(out.get("group_info"), dict):
                out["group_info"] = {**out["group_info"], "_id": str(out["group_info"]["_id"])}
            if isinstance(out.get("call_center_that_posted_offer"), dict):
                out["call_center_that_posted_offer"] = {
                    **out["call_center_that_posted_offer"],
                    "_id": str(out["call_center_that_posted_offer"]["_id"]),
                }
            return out

        # 1) Seller edits Pending_Approval CC offer price (omitting CC fields in payload) -> 200 & attribution preserved
        with (
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=existing_pending),
            patch.object(OfferService.offerRepository, "edit_offer_from", side_effect=_fake_edit_from),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "seller-1" and gid == STORE_1),
            patch.object(OfferService.brandService, "insert"),
            patch.object(OfferService.guaranteeService, "insert"),
            patch.object(OfferService, "_notify_if_draft_was_sent"),
        ):
            payload = {
                "request_id": REQ_1,
                "user_uid": "seller-1",
                "group_id": STORE_1,
                "brand": "Brembo",
                "guarantee": "6 meses",
                "price": 1190.0,
                "unit_of_measure": "Juego",
                "code": "BR-01",
                "internalComments": "",
                "publicComments": "",
                "status": "Pending_Approval",
                "type": "PartOffer",
            }
            res = seller_client.request("PUT", f"/offer/edit-offer/{OFFER_CC_A}", json=payload)

        assert res.status_code == 200, res.text
        body = res.json()["body"]
        assert body["price"] == 1190.0
        assert body["call_center_that_posted_offer"]["_id"] == CC_A
        assert body["call_center_user_that_posted_offer"] == "cc-a-agent"
        assert captured_updates[-1][1]["call_center_that_posted_offer"]["_id"] == CC_A
        assert captured_updates[-1][1]["call_center_user_that_posted_offer"] == "cc-a-agent"

        # 2) Seller edits already-approved (Created) CC offer -> stays Created (never demoted to Pending_Approval) & attribution preserved
        with (
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=existing_approved),
            patch.object(OfferService.offerRepository, "edit_offer_from", side_effect=_fake_edit_from),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=_part_request_doc()),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "seller-1" and gid == STORE_1),
            patch.object(OfferService.brandService, "insert"),
            patch.object(OfferService.guaranteeService, "insert"),
            patch.object(OfferService, "_notify_if_draft_was_sent"),
        ):
            payload_created = {
                "request_id": REQ_1,
                "user_uid": "seller-1",
                "group_id": STORE_1,
                "brand": "TRW",
                "guarantee": "6 meses",
                "price": 1050.0,
                "unit_of_measure": "Juego",
                "code": "BR-01",
                "internalComments": "",
                "publicComments": "",
                "status": "Created",
                "type": "PartOffer",
            }
            res_approved = seller_client.request("PUT", f"/offer/edit-offer/{OFFER_CC_A_APPROVED}", json=payload_created)

        assert res_approved.status_code == 200, res_approved.text
        body_approved = res_approved.json()["body"]
        assert body_approved["status"] == "Created"
        assert body_approved["price"] == 1050.0
        assert body_approved["call_center_that_posted_offer"]["_id"] == CC_A
        assert body_approved["call_center_user_that_posted_offer"] == "cc-a-agent"

        # 3) Rival CC_B editing CC_A's offer is still rejected with 403
        rival_cc_client = _build_client(
            user_state={"uid": "cc-b-agent", "super_admin": False},
            group_selected=CC_B,
        )
        with (
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=existing_pending),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=_part_request_doc()),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "cc-b-agent" and gid == CC_B),
            patch.object(associate_auth, "assert_callcenter_manages_store", return_value=True),
        ):
            res_rival = rival_cc_client.request("PUT", f"/offer/edit-offer/{OFFER_CC_A}", json=payload_created)
        assert res_rival.status_code == 403, res_rival.text

        # 4) Dual-hat user belonging to BOTH STORE_1 and CC_A acting with GroupSelected=CC_A
        #    is treated as CC: Created is demoted back to Pending_Approval!
        dual_client = _build_client(
            user_state={"uid": "dual-u1", "super_admin": False},
            group_selected=CC_A,
        )
        with (
            patch.object(OfferService.offerRepository, "find_offer_by_id", return_value=existing_pending),
            patch.object(OfferService.offerRepository, "edit_offer_from", side_effect=_fake_edit_from),
            patch.object(OfferService.partRequestRepository, "find_one_by_id", return_value=_part_request_doc()),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "dual-u1" and gid in (STORE_1, CC_A)),
            patch.object(associate_auth, "assert_callcenter_manages_store", return_value=True),
            patch.object(OfferService.brandService, "insert"),
            patch.object(OfferService.guaranteeService, "insert"),
            patch.object(OfferService, "_notify_if_draft_was_sent"),
        ):
            res_dual = dual_client.request("PUT", f"/offer/edit-offer/{OFFER_CC_A}", json=payload_created)
        assert res_dual.status_code == 200, res_dual.text
        assert res_dual.json()["body"]["status"] == "Pending_Approval"

    def test_p0_2_change_offer_status_created_blocks_cc_promotion_and_invalid_transitions(self):
        pr = PartRequest(**_part_request_doc())
        cc_draft = Offer(
            **_offer_doc(
                OFFER_CC_A,
                STORE_1,
                brand="Brembo",
                price=1250.0,
                status="Pending_Changes",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            )
        )
        cc_rejected = Offer(
            **_offer_doc(
                OFFER_CC_A_REJECTED,
                STORE_1,
                brand="Monroe",
                price=890.0,
                status="Rejected",
                cc_id=CC_A,
                cc_name="CC Norte",
                cc_user="cc-a-agent",
            )
        )
        selected_offer = Offer(
            **_offer_doc(
                OFFER_SELLER,
                STORE_1,
                brand="Fritec",
                price=720.0,
                status="Selected",
                cc_id=None,
            )
        )

        # 1) CC calling change_offer_status(Created) on Pending_Changes or Rejected returns 403
        cc_client = _build_client(
            user_state={"uid": "cc-a-agent", "super_admin": False},
            group_selected=CC_A,
        )
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: cc_draft),
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_mock,
        ):
            res_draft = cc_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A, "status": "Created"},
            )
            assert res_draft.status_code == 403, res_draft.text
            edit_mock.assert_not_called()

        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: cc_rejected),
            patch.object(group_auth, "user_belongs_to_group", return_value=True),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_mock,
        ):
            res_rej_cc = cc_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A_REJECTED, "status": "Created"},
            )
            assert res_rej_cc.status_code == 403, res_rej_cc.text
            edit_mock.assert_not_called()

        # 2) Owning seller cannot jump Selected -> Created (409) or Rejected -> Created directly (409)
        seller_client = _build_client(
            user_state={"uid": "seller-1", "super_admin": False},
            group_selected=STORE_1,
        )
        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: selected_offer),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "seller-1" and gid == STORE_1),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_mock,
        ):
            res_sel = seller_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_SELLER, "status": "Created"},
            )
            assert res_sel.status_code == 409, res_sel.text
            assert "seleccionada" in res_sel.text.lower()
            edit_mock.assert_not_called()

        with (
            patch.object(OfferService, "_get_part_request_data", return_value=pr),
            patch.object(OfferService, "_get_offer_data", side_effect=lambda _: cc_rejected),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "seller-1" and gid == STORE_1),
            patch.object(OfferService.offerRepository, "edit_offer") as edit_mock,
        ):
            res_rej_seller = seller_client.post(
                "/offer/change-offer-status",
                json={"request_id": REQ_1, "offer_id": OFFER_CC_A_REJECTED, "status": "Created"},
            )
            assert res_rej_seller.status_code == 409, res_rej_seller.text
            edit_mock.assert_not_called()

    def test_p0_3_find_by_request_id_and_group_blocks_missing_or_spoofed_groupselected_and_invalid_oids(self):
        groups = self._groups()

        # 1) Unauthenticated -> 401
        anon_client = _build_client(user_state=None, group_selected=None)
        res_unauth = anon_client.get(
            f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={STORE_1}"
        )
        assert res_unauth.status_code == 401, res_unauth.text

        # 2) Invalid ObjectIds -> 400 (never 500)
        cc_no_hdr = _build_client(
            user_state={"uid": "cc-a-agent", "super_admin": False},
            group_selected=None,
        )
        assert cc_no_hdr.get(
            f"/offer/find_by_request_id_and_group?part_request_id=not-an-oid&group_id={STORE_1}"
        ).status_code == 400
        assert cc_no_hdr.get(
            f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id=bad-gid"
        ).status_code == 400
        assert cc_no_hdr.get(
            f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={STORE_1}",
            headers={"GroupSelected": "bad-header"},
        ).status_code == 400

        # 3) CC user omitting GroupSelected cannot read STORE_1's direct offers -> 403
        with (
            patch.object(OfferService.partRequestRepository, "find_by_id", return_value=[_part_request_doc()]),
            patch.object(OfferService.groupRepository, "find_by_id", side_effect=lambda gid: groups.get(str(gid))),
            patch.object(OfferService.callCenterConnectionRepository, "find", return_value=[]),
            patch.object(group_auth, "user_belongs_to_group", side_effect=lambda uid, gid: uid == "cc-a-agent" and gid == CC_A),
        ):
            res_omitted = cc_no_hdr.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={STORE_1}"
            )
            assert res_omitted.status_code == 403, res_omitted.text

            # 4) CC user spoofing GroupSelected=STORE_1 -> 403
            res_spoofed = cc_no_hdr.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={STORE_1}",
                headers={"GroupSelected": STORE_1},
            )
            assert res_spoofed.status_code == 403, res_spoofed.text

            # 5) CC user omitting GroupSelected and trying buyer view (group_id=BUYER_1 or omitted) -> 403
            res_buyer_bypass = cc_no_hdr.get(
                f"/offer/find_by_request_id_and_group?part_request_id={REQ_1}&group_id={BUYER_1}"
            )
            assert res_buyer_bypass.status_code == 403, res_buyer_bypass.text

    def test_p1_5_buyer_find_by_group_never_leaks_rejected_or_unapproved_cc_when_status_passed(self):
        rejected_cc = _offer_doc(
            OFFER_CC_A_REJECTED,
            STORE_1,
            brand="Monroe",
            price=890.0,
            status="Rejected",
            cc_id=CC_A,
            cc_name="CC Norte",
            cc_user="cc-a-agent",
        )
        pending_cc = _offer_doc(
            OFFER_CC_A,
            STORE_1,
            brand="Brembo",
            price=1250.0,
            status="Pending_Approval",
            cc_id=CC_A,
            cc_name="CC Norte",
            cc_user="cc-a-agent",
        )

        # ?role=buyer&status=Rejected must NOT return discarded CC offer
        with (
            patch.object(OfferService.offerRepository, "find", side_effect=[[], [rejected_cc]]),
            patch.object(OfferService.partRequestRepository, "find", return_value=[{"_id": ObjectId(REQ_1)}]),
            patch.object(OfferService.offerRepository, "find_by_ids_enriched", return_value=[]),
        ):
            res_rej = OfferService.find_by_group(BUYER_1, role="buyer", status="Rejected")
        assert res_rej["items"] == []
        assert res_rej["total"] == 0

        # ?role=buyer&status=Pending_Approval must NOT return unapproved non-commissioner CC offer
        with (
            patch.object(OfferService.offerRepository, "find", side_effect=[[], [pending_cc]]),
            patch.object(OfferService.partRequestRepository, "find", return_value=[{"_id": ObjectId(REQ_1)}]),
            patch.object(OfferService.offerRepository, "find_by_ids_enriched", return_value=[]),
        ):
            res_pend = OfferService.find_by_group(BUYER_1, role="buyer", status="Pending_Approval")
        assert res_pend["items"] == []
        assert res_pend["total"] == 0
