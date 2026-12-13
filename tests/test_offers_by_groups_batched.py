"""/offer/offers-by-groups reads in a fixed number of queries and answers exactly as the per-store version did."""
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from bson.errors import InvalidId

from app.schemas.Offer import OfferStatus
from app.schemas.RequestStatusByGroup import RequestStatusByGroup
from app.services import OfferService as svc
from app.services import PartRequestService as part_service
from scripts.perf_parity_legacy import find_request_offers_by_groups_legacy
from tests.test_change_offer_status import _part_request_doc

STORES = [str(ObjectId()) for _ in range(9)]
OFFERED, WITHDRAWN, NO_INV, REJECTED, MISSING, ORDERED, FOLLOWER, PLAIN, ALSO = STORES


def _offer(group_id, price, status="Created", offer_id=None, day=1):
    return {"_id": offer_id or ObjectId(), "group_id": group_id, "price": price, "status": status,
            "createdAt": datetime(2026, 11, day, 10)}


def _status(group_id, status):
    return RequestStatusByGroup(group_id=group_id, request_id="req-1", status=status)


FIXTURE_OFFERS = [
    _offer(OFFERED, 300.0, day=2), _offer(OFFERED, 120.0, day=3), _offer(OFFERED, None, day=4),
    _offer(WITHDRAWN, 90.0, status="No_Inventory"),
    _offer(ORDERED, 200.0, status="Selected"),
    _offer(FOLLOWER, 50.0),
]
FIXTURE_STATUSES = [_status(NO_INV, OfferStatus.no_inventory), _status(REJECTED, OfferStatus.rejected)]


def _part_request(sellers, followers):
    return {**_part_request_doc("req-1"), "subscribedSellers": sellers, "subscribedFollowers": followers}


def _patches(part_request, offers, statuses, missing=(), order=None):
    docs = {g: {"_id": ObjectId(g), "name": f"Tienda {g[-4:]}"} for g in STORES if g not in missing}

    def offers_for(request_id, group_ids):
        return [o for o in offers if o["group_id"] in group_ids]

    def status_for(request_id, group_ids):
        return [s for s in statuses if s.group_id in group_ids]

    return [
        patch.object(svc.partRequestRepository, "find_one_by_id", return_value=part_request),
        patch.object(svc, "_find_existing_order_for_selection", return_value=order),
        patch.object(svc.offerRepository, "find_by_request_id_and_group", side_effect=offers_for),
        patch.object(svc.requestStatusByGroupRepository, "find_by_group_and_request_id",
                     side_effect=lambda gid, rid: next((s for s in statuses if s.group_id == gid), None),
                     create=True),
        patch.object(svc.requestStatusByGroupRepository, "find_by_request_id_and_groups",
                     side_effect=status_for, create=True),
        patch.object(svc.groupRepository, "find_by_id",
                     side_effect=lambda gid: (ObjectId(gid), docs.get(gid))[1]),  # like the real one: raises on a malformed id
        patch.object(svc.groupRepository, "find_many_by_string_ids",
                     side_effect=lambda ids, projection=None: [docs[i] for i in ids if i in docs]),
    ]


def _run(fn, part_request, offers, statuses, **kw):
    from contextlib import ExitStack
    with ExitStack() as stack:
        mocks = [stack.enter_context(p) for p in _patches(part_request, offers, statuses, **kw)]
        return fn("req-1"), mocks


def test_fifty_sellers_three_lookups():
    ids = [str(ObjectId()) for _ in range(50)]
    pr = _part_request(ids, [])
    with patch.object(svc.partRequestRepository, "find_one_by_id", return_value=pr), \
         patch.object(svc, "_find_existing_order_for_selection", return_value=None), \
         patch.object(svc.offerRepository, "find_by_request_id_and_group", return_value=[]) as offers, \
         patch.object(svc.requestStatusByGroupRepository, "find_by_request_id_and_groups",
                      return_value=[], create=True) as statuses, \
         patch.object(svc.groupRepository, "find_many_by_string_ids", return_value=[]) as groups:
        svc.find_request_offers_by_groups("req-1")
    offers.assert_called_once()
    statuses.assert_called_once()
    groups.assert_called_once()
    assert offers.call_args.args[1] == ids


def test_matches_legacy_output():
    order = {"_id": ObjectId(), "offer": {"group_id": ORDERED}}
    pr = _part_request([OFFERED, WITHDRAWN, NO_INV, REJECTED, MISSING, ORDERED, PLAIN, FOLLOWER],
                       [FOLLOWER, ALSO])
    new, _ = _run(svc.find_request_offers_by_groups, pr, FIXTURE_OFFERS, FIXTURE_STATUSES, missing=(MISSING,),
                  order=order)
    old, _ = _run(find_request_offers_by_groups_legacy, pr, FIXTURE_OFFERS, FIXTURE_STATUSES, missing=(MISSING,),
                  order=order)
    assert new == old
    assert [g["_id"] for g in new["have_offered"]] == [OFFERED, ORDERED, FOLLOWER]
    assert [g["_id"] for g in new["no_stock"]] == [WITHDRAWN, NO_INV]
    assert [g["_id"] for g in new["rejected"]] == [REJECTED]
    assert [g["_id"] for g in new["have_not_offered"]] == [PLAIN, ALSO]
    ordered = new["have_offered"][1]["offer_summary"]
    assert ordered["ordered"] is True and ordered["order_id"] == str(order["_id"])
    assert new["have_offered"][0]["offer_summary"]["price"] == 120.0


def test_no_stores_queries_nothing():
    pr = _part_request([], [])
    result, mocks = _run(svc.find_request_offers_by_groups, pr, [], [])
    assert result == {"have_offered": [], "have_not_offered": [], "no_stock": [], "rejected": []}
    offers, statuses, groups = mocks[2], mocks[4], mocks[6]
    offers.assert_not_called()
    statuses.assert_not_called()
    groups.assert_not_called()


def test_attach_offers_fetches_groups_once():
    groups = [str(ObjectId()) for _ in range(3)]
    part = {"_id": ObjectId(), "creatorGroup": str(ObjectId()), "creatorUser": "b1", "vehicleId": "v",
            "subscribedSellers": groups, "status": "Created", "part": {"tipoParteDescripcion": "Faro"}, "createdAt": "2026-11-27T09:00:00Z"}
    rid = str(part["_id"])
    offers = [{"_id": ObjectId(), "request_id": rid, "group_id": groups[i % 3], "brand": "B", "price": 10 + i,
               "status": "Created", "code": "", "guarantee": "", "unit_of_measure": "Pieza",
               "to_be_delivered_time": None, "user_uid": "u", "internalComments": "", "publicComments": ""}
              for i in range(5)]
    docs = {g: {"_id": ObjectId(g), "name": f"Tienda {i}", "type": 2} for i, g in enumerate(groups)}
    with patch.object(part_service.offerRepository, "find", return_value=offers), \
         patch.object(part_service.listService, "get_followers_not_in_my_lists", return_value=[]), \
         patch.object(part_service.groupRepository, "find_by_id", side_effect=AssertionError("per-offer lookup")), \
         patch.object(part_service.groupRepository, "find_many_by_string_ids",
                      return_value=list(docs.values())) as many, \
         patch.object(part_service, "__check_if_group_is_favorite", return_value=False), \
         patch.object(part_service, "__check_if_group_is_in_non_favorite_list", return_value=False):
        result = part_service.__attach_offers_to_part_requests([part], part["creatorGroup"], "uid", [], None, None)
    many.assert_called_once()
    names = [o["group_info"]["name"] for o in result[0]["offers"]]
    assert names == ["Tienda 0", "Tienda 1", "Tienda 2", "Tienda 0", "Tienda 1"]


@pytest.mark.parametrize("fn", [svc.find_request_offers_by_groups, find_request_offers_by_groups_legacy])
def test_malformed_seller_id_raises_invalid_id(fn):
    pr = _part_request([OFFERED, "s0"], [])
    with pytest.raises(InvalidId):
        _run(fn, pr, FIXTURE_OFFERS, FIXTURE_STATUSES)
