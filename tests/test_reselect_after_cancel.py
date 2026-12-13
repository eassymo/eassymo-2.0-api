"""A canceled order no longer blocks choosing another offer; the monitor ignores canceled offers."""
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.schemas.Offer import Offer
from app.schemas.PartRequest import PartRequest
from app.services import OfferService as svc
from app.services import NotificationService, OrderService
from tests.test_change_offer_status import _offer_doc as _base_offer, _part_request_doc


def _offer_doc(offer_id):
    return {**_base_offer(offer_id), "internalComments": "", "publicComments": "", "type": "PartOffer"}

LAST = {"order_id": "o1", "store_group_id": "seller-1", "store_name": "Autopartes Alex", "reason": "sold",
        "note": None, "at": datetime.utcnow()}


def _pr(**extra):
    return PartRequest(**{**_part_request_doc(), "subscribedSellers": ["seller-1"], **extra})


@pytest.fixture
def sel():
    pr_repo, offers, orders = MagicMock(), MagicMock(), MagicMock()
    orders.find_one.return_value = None
    orders.insert.return_value.inserted_id = "order-new"
    holder = {"pr": _pr(last_cancellation=LAST), "offer": Offer(**_offer_doc("offer-b"))}
    with patch.object(svc, "partRequestRepository", pr_repo), patch.object(svc, "offerRepository", offers), \
         patch.object(svc, "orderRepository", orders), \
         patch.object(svc, "_get_part_request_data", side_effect=lambda rid: holder["pr"]), \
         patch.object(svc, "_get_offer_data", side_effect=lambda oid: holder["offer"]), \
         patch.object(svc.groupRepository, "find_by_id", return_value={"name": "Taller"}), \
         patch("app.services.notification_fanout.fanout_offer_selected"), \
         patch.object(NotificationService, "resolve_decisions") as resolve:
        yield holder, pr_repo, orders, resolve


def test_canceled_order_does_not_block_reselection(sel):
    _, _, orders, _ = sel
    svc.change_offer_status("req-1", "offer-b", "selected", "tok")
    queries = [c.args[0] for c in orders.find_one.call_args_list]
    assert all(q.get("status") == {"$nin": ["CANCELED", "IN_PERSON_CANCELED"]} for q in queries)
    orders.insert.assert_called_once()


def test_live_order_still_blocks(sel):
    _, _, orders, _ = sel
    orders.find_one.return_value = {"_id": "o9", "offer": {"_id": "offer-a"}}
    with pytest.raises(HTTPException) as exc:
        svc.change_offer_status("req-1", "offer-b", "selected", "tok")
    assert exc.value.status_code == 409


def test_selecting_clears_last_cancellation_and_resolves_the_decision(sel):
    _, pr_repo, _, resolve = sel
    svc.change_offer_status("req-1", "offer-b", "selected", "tok")
    saved = pr_repo.edit_part_request.call_args.args[1]
    assert saved["last_cancellation"] is None
    resolve.assert_called_once_with("request:req-1:choose")


def test_canceled_twice_then_third_offer_selectable(sel):
    holder, pr_repo, orders, _ = sel
    svc.change_offer_status("req-1", "offer-b", "selected", "tok")  # A was canceled earlier
    # B's seller cancels: request reopens and names store B
    holder["pr"] = _pr(last_cancellation={**LAST, "order_id": "o2", "store_name": "Taller Hernández"})
    holder["offer"] = Offer(**_offer_doc("offer-c"))
    svc.change_offer_status("req-1", "offer-c", "selected", "tok")
    assert orders.insert.call_count == 2
    assert pr_repo.edit_part_request.call_args.args[1]["last_cancellation"] is None


def test_generic_change_status_to_canceled_is_400():
    order = MagicMock(status="CONFIRMED")
    with pytest.raises(HTTPException) as exc:
        OrderService._assert_order_status_transition(order, "CANCELED", "u1")
    assert exc.value.status_code == 400
    assert exc.value.detail == "Para cancelar usa No puedo surtir esta orden."


def test_monitor_groups_ignore_canceled_offers_and_expose_summary():
    pr = _part_request_doc()
    pr["subscribedSellers"] = ["aaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbb", "cccccccccccccccccccccccc"]
    offers = {
        "aaaaaaaaaaaaaaaaaaaaaaaa": [{"status": "Created", "price": 140.0, "createdAt": datetime(2026, 11, 23, 10)},
               {"status": "Created", "price": 105.0, "createdAt": datetime(2026, 11, 23, 11)}],
        "bbbbbbbbbbbbbbbbbbbbbbbb": [{"status": "No_Inventory", "price": 90.0, "createdAt": datetime(2026, 11, 23, 9)}],
        "cccccccccccccccccccccccc": [{"status": "Rejected", "price": 80.0, "createdAt": datetime(2026, 11, 23, 8)}],
    }
    with patch.object(svc.partRequestRepository, "find_one_by_id", return_value=pr), \
         patch.object(svc.offerRepository, "find_by_request_id_and_group", side_effect=lambda rid, gids: [{**o, "group_id": g} for g in gids for o in offers.get(g, [])]), \
         patch.object(svc.requestStatusByGroupRepository, "find_by_request_id_and_groups", return_value=[]), \
         patch.object(svc.groupRepository, "find_many_by_string_ids",
                      side_effect=lambda ids, projection=None: [{"_id": g, "name": f"Tienda {g}"} for g in ids]):
        result = svc.find_request_offers_by_groups("req-1")
    # a Rejected offer still counts as offered (buyer-side rejection, e.g. commissioner flow); only No_Inventory leaves
    assert [g["_id"] for g in result["have_offered"]] == ["aaaaaaaaaaaaaaaaaaaaaaaa", "cccccccccccccccccccccccc"]
    summary = result["have_offered"][0]["offer_summary"]

    assert summary["price"] == 105.0 and summary["created_at"].startswith("2026-11-23")
    assert [g["_id"] for g in result["no_stock"]] == ["bbbbbbbbbbbbbbbbbbbbbbbb"]
    assert result["rejected"] == []
    assert result["have_not_offered"] == []


def test_offer_summary_carries_the_best_offer_id():
    pr = _part_request_doc()
    pr["subscribedSellers"] = ["aaaaaaaaaaaaaaaaaaaaaaaa"]
    offers = {
        "aaaaaaaaaaaaaaaaaaaaaaaa": [{"_id": "o-120", "status": "Created", "price": 120.0, "createdAt": datetime(2026, 11, 23, 10)},
               {"_id": "o-105", "status": "Created", "price": 105.0, "createdAt": datetime(2026, 11, 23, 11)}],
    }
    with patch.object(svc.partRequestRepository, "find_one_by_id", return_value=pr), \
         patch.object(svc.offerRepository, "find_by_request_id_and_group", side_effect=lambda rid, gids: [{**o, "group_id": g} for g in gids for o in offers.get(g, [])]), \
         patch.object(svc.requestStatusByGroupRepository, "find_by_request_id_and_groups", return_value=[]), \
         patch.object(svc.groupRepository, "find_many_by_string_ids",
                      side_effect=lambda ids, projection=None: [{"_id": g, "name": f"Tienda {g}"} for g in ids]):
        result = svc.find_request_offers_by_groups("req-1")
    assert result["have_offered"][0]["offer_summary"]["offer_id"] == "o-105"


def test_selecting_clears_the_cancel_snapshot_on_every_order_of_the_request(sel):
    _, _, orders, _ = sel
    svc.change_offer_status("req-1", "offer-b", "selected", "tok")
    orders.clear_request_cancellation.assert_called_once_with("req-1")


def test_monitor_group_that_got_the_order_says_so():
    pr = _part_request_doc()
    pr["subscribedSellers"] = ["aaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbb"]
    offers = {
        "aaaaaaaaaaaaaaaaaaaaaaaa": [{"status": "Selected", "price": 105.0, "createdAt": datetime(2026, 11, 23, 11)}],
        "bbbbbbbbbbbbbbbbbbbbbbbb": [{"status": "Created", "price": 140.0, "createdAt": datetime(2026, 11, 23, 10)}],
    }
    order = {"_id": "ord-1", "status": "CONFIRMED", "offer": {"group_id": "aaaaaaaaaaaaaaaaaaaaaaaa"}}
    with patch.object(svc.partRequestRepository, "find_one_by_id", return_value=pr), \
         patch.object(svc.offerRepository, "find_by_request_id_and_group", side_effect=lambda rid, gids: [{**o, "group_id": g} for g in gids for o in offers.get(g, [])]), \
         patch.object(svc.requestStatusByGroupRepository, "find_by_request_id_and_groups", return_value=[]), \
         patch.object(svc, "_find_existing_order_for_selection", return_value=order), \
         patch.object(svc.groupRepository, "find_many_by_string_ids",
                      side_effect=lambda ids, projection=None: [{"_id": g, "name": f"Tienda {g}"} for g in ids]):
        result = svc.find_request_offers_by_groups("req-1")
    by_id = {g["_id"]: g["offer_summary"] for g in result["have_offered"]}
    assert by_id["aaaaaaaaaaaaaaaaaaaaaaaa"]["ordered"] is True and by_id["aaaaaaaaaaaaaaaaaaaaaaaa"]["order_id"] == "ord-1"
    assert by_id["bbbbbbbbbbbbbbbbbbbbbbbb"]["ordered"] is False and by_id["bbbbbbbbbbbbbbbbbbbbbbbb"]["order_id"] is None


def test_monitor_groups_include_followers_once():
    pr = _part_request_doc()
    pr["subscribedSellers"] = ["aaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbb"]
    pr["subscribedFollowers"] = ["bbbbbbbbbbbbbbbbbbbbbbbb", "ffffffffffffffffffffffff", "dddddddddddddddddddddddd"]  # gB is both a selected seller and a follower
    offers = {"dddddddddddddddddddddddd": [{"status": "Created", "price": 90.0, "createdAt": datetime(2026, 11, 23, 9)}]}
    with patch.object(svc.partRequestRepository, "find_one_by_id", return_value=pr), \
         patch.object(svc.offerRepository, "find_by_request_id_and_group", side_effect=lambda rid, gids: [{**o, "group_id": g} for g in gids for o in offers.get(g, [])]), \
         patch.object(svc.requestStatusByGroupRepository, "find_by_request_id_and_groups", return_value=[]), \
         patch.object(svc, "_find_existing_order_for_selection", return_value=None), \
         patch.object(svc.groupRepository, "find_many_by_string_ids",
                      side_effect=lambda ids, projection=None: [{"_id": g, "name": f"Tienda {g}"} for g in ids]):
        result = svc.find_request_offers_by_groups("req-1")
    assert [g["_id"] for g in result["have_not_offered"]] == ["aaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbb", "ffffffffffffffffffffffff"]
    assert [g["_id"] for g in result["have_offered"]] == ["dddddddddddddddddddddddd"]


def test_a_canceled_counter_order_does_not_block_reselecting():
    orders = MagicMock()
    orders.find_one.return_value = None
    with patch.object(svc, "orderRepository", orders):
        assert svc._find_existing_order_for_selection("pr-1") is None
    for call in orders.find_one.call_args_list:
        assert call.args[0]["status"] == {"$nin": ["CANCELED", "IN_PERSON_CANCELED"]}
    assert orders.find_one.called


def test_selecting_writes_only_the_changed_fields_so_dates_stay_dates(sel):
    _, pr_repo, _, _ = sel
    svc.change_offer_status("req-1", "offer-b", "selected", "tok")
    pr_repo.edit_part_request.assert_called_once()
    request_id, saved = pr_repo.edit_part_request.call_args.args
    assert request_id == "req-1"
    assert set(saved) == {"status", "last_cancellation", "updatedAt"}
    assert saved["status"] == "Offer_selected"
    assert isinstance(saved["updatedAt"], datetime)
    assert "createdAt" not in saved
