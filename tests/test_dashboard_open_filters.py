"""Inicio: open requests only, state filter and chip counts, newest-first sort and Mexico-time day buckets."""
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from bson import ObjectId
from starlette.routing import Match

from app.routers.PartRequestRouter import partRequestRouter
from app.services import PartRequestService as svc
from app.services.dashboard_states import dashboard_state

R = {k: ObjectId() for k in "abcdef"}


def _req(status="Created", commissioner=None):
    return {"status": status, "commissioner_group": commissioner}


def _offer(status, call_center=None):
    return {"status": status, "call_center_that_posted_offer": call_center}


# ---- dashboard_state -------------------------------------------------------

def test_buyer_offers_when_badge_count_positive():
    assert dashboard_state(_req(), [_offer("Created")], 1) == "offers"
    assert dashboard_state(_req(), [_offer("Workshop_Approval_Pending")], 1) == "offers"
    assert dashboard_state(_req(commissioner="c1"), [_offer("Pending_Approval")], 1) == "offers"


def test_buyer_waiting_otherwise():
    assert dashboard_state(_req(), [], 1) == "waiting"
    # a Pending_Approval offer with no commissioner (including unapproved call-center quotes) stays hidden from the buyer
    assert dashboard_state(_req(), [_offer("Pending_Approval")], 1) == "waiting"
    assert dashboard_state(_req(), [_offer("Pending_Approval", {"_id": "cc"})], 1) == "waiting"
    assert dashboard_state(_req(), [_offer("No_Inventory")], 1) == "waiting"


def test_seller_states():
    assert dashboard_state(_req(), [], 2) == "unquoted"
    assert dashboard_state(_req(), [_offer("Pending_Approval"), _offer("Pending_Changes")], 2) == "approval"
    assert dashboard_state(_req(), [_offer("Workshop_Approval_Pending")], 2) == "approval"
    assert dashboard_state(_req("Pending"), [_offer("Created")], 2) == "approval"
    assert dashboard_state(_req(), [_offer("Pending_Changes"), _offer("Created")], 2) == "unsent"
    assert dashboard_state(_req(), [_offer("Created")], 2) == "sent"
    assert dashboard_state(_req(), [_offer("Rejected")], 2) == "sent"
    assert dashboard_state(_req(), [_offer("Selected")], 2) == "sent"
    assert dashboard_state(_req(), [_offer("No_Inventory"), _offer("Created")], 2) == "sent"


def test_seller_no_inventory_only_has_no_state():
    assert dashboard_state(_req(), [_offer("No_Inventory")], 2) is None


# ---- service ---------------------------------------------------------------

def _doc(oid, created=datetime(2026, 12, 9, 1, 30, tzinfo=timezone.utc), status="Created"):
    return {
        "_id": oid, "status": status, "creatorGroup": "buyer-1", "creatorUser": "u1", "vehicleId": "v1",
        "subscribedSellers": ["g1"], "part": "Balatas", "createdAt": created,
    }


def _state_docs():
    return [{"_id": R[k], "status": "Created", "commissioner_group": None} for k in "abcd"]


def _grouped(role, state, offers, page_docs=None, group="g1", page=1, limit=10):
    docs = _state_docs()
    page_docs = page_docs if page_docs is not None else [_doc(R["a"])]
    with patch.object(svc.partRequestRepository, "find_open_for_states", return_value=docs) as open_docs, \
            patch.object(svc.offerRepository, "find_state_offers", return_value=offers) as find_offers, \
            patch.object(svc.partRequestRepository, "find_grouped", return_value=page_docs) as find, \
            patch.object(svc.partRequestRepository, "count_grouped", return_value=99) as count, \
            patch.object(svc.offerRepository, "find_by_request_ids", return_value=[]):
        result = svc.find_grouped(group, role, None, None, None, None, None, page, limit, state)
    return result, find, count, find_offers


def _ids_of(find):
    clauses = find.call_args.args[0]["$and"]
    return [c["_id"]["$in"] for c in clauses if isinstance(c, dict) and "_id" in c][0]


def test_seller_state_filters_and_paginates_over_the_matching_ids():
    offers = [
        {"request_id": str(R["a"]), "status": "Created"},
        {"request_id": str(R["b"]), "status": "Pending_Changes"},
        {"request_id": str(R["c"]), "status": "No_Inventory"},
    ]
    result, find, count, find_offers = _grouped("2", "sent", offers)
    assert set(_ids_of(find)) == {R["a"]}
    assert find.call_args.args[1:] == (0, 10)
    assert result["pagination"]["total"] == 1
    count.assert_not_called()
    # only this seller's own offers are read
    assert find_offers.call_args.args[1] == "g1"

    _, find, _, _ = _grouped("2", "unquoted", offers)
    assert set(_ids_of(find)) == {R["d"]}
    _, find, _, _ = _grouped("2", "unsent", offers)
    assert set(_ids_of(find)) == {R["b"]}


def test_state_with_no_match_returns_empty_page():
    result, find, _, _ = _grouped("2", "approval", [])
    find.assert_not_called()
    assert result["data"] == [] and result["pagination"]["total"] == 0


def test_state_page_two_skips_over_the_filtered_set():
    offers = [{"request_id": str(R[k]), "status": "Created"} for k in "abc"]
    result, find, _, _ = _grouped("2", "sent", offers, page=2, limit=2)
    assert find.call_args.args[1:] == (2, 2)
    assert result["pagination"]["total"] == 3
    assert result["pagination"]["total_pages"] == 2


def test_buyer_state_uses_all_offers_and_open_filter():
    offers = [{"request_id": str(R["a"]), "status": "Created"}]
    result, find, _, find_offers = _grouped("1", "offers", offers)
    assert set(_ids_of(find)) == {R["a"]}
    assert find_offers.call_args.args[1] is None
    assert find.call_args.args[0]["$and"][0]["status"] == "Created"
    _, find, _, _ = _grouped("1", "waiting", offers)
    assert set(_ids_of(find)) == {R["b"], R["c"], R["d"]}


def test_unknown_or_foreign_state_is_ignored():
    for role, state in (("1", "bogus"), ("1", "sent"), ("2", "offers"), ("2", "")):
        with patch.object(svc.partRequestRepository, "find_open_for_states") as open_docs, \
                patch.object(svc.partRequestRepository, "find_grouped", return_value=[_doc(R["a"])]) as find, \
                patch.object(svc.partRequestRepository, "count_grouped", return_value=1), \
                patch.object(svc.offerRepository, "find_by_request_ids", return_value=[]):
            result = svc.find_grouped("g1", role, None, None, None, None, None, 1, 10, state)
        open_docs.assert_not_called()
        assert result["pagination"]["total"] == 1


def test_buyer_inicio_list_leaves_out_ordered_requests():
    with patch.object(svc.partRequestRepository, "find_grouped", return_value=[]) as find:
        svc.find_grouped("g1", "1", None, None, None, None, None, open_only=True)
    assert find.call_args.args[0]["status"] == "Created"


def test_buyer_list_keeps_ordered_requests_for_other_screens():
    """Transacciones and the vehicle monitor read the same route: without open_only they keep the request history."""
    with patch.object(svc.partRequestRepository, "find_grouped", return_value=[]) as find:
        svc.find_grouped("g1", "1", None, None, None, None, None)
    assert "status" not in find.call_args.args[0]


def test_seller_list_stays_open_only():
    with patch.object(svc.partRequestRepository, "find_grouped", return_value=[]) as find:
        svc.find_grouped("g1", "2", None, None, None, None, None)
    assert find.call_args.args[0]["status"] == "Created"


def test_day_bucket_uses_mexico_time():
    with patch.object(svc.partRequestRepository, "find_grouped", return_value=[_doc(R["a"])]), \
            patch.object(svc.partRequestRepository, "count_grouped", return_value=1), \
            patch.object(svc.offerRepository, "find_by_request_ids", return_value=[]):
        result = svc.find_grouped("g1", "2", None, None, None, None, None)
    assert [g["date"] for g in result["data"]] == ["2026-12-08"]


def test_day_bucket_reads_naive_values_as_utc():
    doc = _doc(R["a"], created=datetime(2026, 12, 9, 1, 30))
    with patch.object(svc.partRequestRepository, "find_grouped", return_value=[doc]), \
            patch.object(svc.partRequestRepository, "count_grouped", return_value=1), \
            patch.object(svc.offerRepository, "find_by_request_ids", return_value=[]):
        result = svc.find_grouped("g1", "2", None, None, None, None, None)
    assert result["data"][0]["date"] == "2026-12-08"


# ---- counts ----------------------------------------------------------------

def _counts(role, offers, group="g1"):
    with patch.object(svc.partRequestRepository, "find_open_for_states", return_value=_state_docs()) as open_docs, \
            patch.object(svc.offerRepository, "find_state_offers", return_value=offers):
        result = svc.count_grouped_states(group, role)
    return result, open_docs


def test_buyer_counts():
    offers = [{"request_id": str(R["a"]), "status": "Created"}, {"request_id": str(R["b"]), "status": "Created"}]
    result, _ = _counts("1", offers)
    assert result == {"offers": 2, "waiting": 2}


def test_seller_counts_and_no_inventory_is_in_no_chip():
    offers = [
        {"request_id": str(R["a"]), "status": "Created"},
        {"request_id": str(R["b"]), "status": "Pending_Changes"},
        {"request_id": str(R["c"]), "status": "No_Inventory"},
    ]
    result, open_docs = _counts("2", offers)
    assert result == {"unquoted": 1, "approval": 0, "sent": 1, "unsent": 1}
    filters = open_docs.call_args.args[0]
    assert filters["status"] == "Created"
    assert {"creatorGroup": {"$ne": "g1"}} in filters["$and"]
    assert {"$or": [{"subscribedSellers": "g1"}, {"subscribedFollowers": "g1"}]} in filters["$and"]


def test_counts_route_returns_wrapped_body_and_precedes_id_routes():
    from app.routers.PartRequestRouter import find_grouped_counts

    with patch.object(svc, "count_grouped_states", return_value={"offers": 1, "waiting": 2}) as counts, \
            patch("app.routers.PartRequestRouter.check_group_scope"):
        response = find_grouped_counts(MagicMock(), group_id="g1", group_role="1", since=None)
    assert json.loads(response.body)["body"] == {"offers": 1, "waiting": 2}
    counts.assert_called_once_with("g1", "1", since=None)
    scope = {"type": "http", "method": "GET", "path": "/partRequest/grouped/counts"}
    matched = [r for r in partRequestRouter.routes if r.matches(scope)[0] == Match.FULL]
    assert matched[0].endpoint.__name__ == "find_grouped_counts"


def test_grouped_route_passes_state():
    from app.routers.PartRequestRouter import find_grouped

    with patch.object(svc, "find_grouped", return_value={"data": []}) as grouped, \
            patch("app.routers.PartRequestRouter.check_group_scope"):
        find_grouped(MagicMock(), "g1", "2", None, None, None, None, None, 1, 10, "sent", True)
    assert grouped.call_args.kwargs.get("state") == "sent"
    assert grouped.call_args.kwargs.get("open_only") is True


# ---- repository pipelines --------------------------------------------------

def _pipeline(fn, *args, **kwargs):
    from app.repositories import PartRequestRepository as repo
    db = MagicMock()
    with patch.object(repo.database, "db", db):
        fn(*args, **kwargs)
    return db["PartRequests"].aggregate.call_args.args[0]


def test_grouped_sorts_by_real_date_even_for_text_dates():
    from app.repositories import PartRequestRepository as repo
    stages = _pipeline(repo.find_grouped, {}, 0, 10)
    keys = [list(s)[0] for s in stages]
    add = keys.index("$addFields")
    assert stages[add]["$addFields"] == {"_sortAt": {"$convert": {"input": "$createdAt", "to": "date", "onError": None, "onNull": None}}}
    assert stages[keys.index("$sort")]["$sort"] == {"_sortAt": -1, "_id": -1}
    assert add < keys.index("$sort") < keys.index("$skip")
    assert {"$project": {"_sortAt": 0}} in stages
    assert keys.index("$project") > keys.index("$sort")


def test_unquoted_sorts_by_real_date_even_for_text_dates():
    from app.repositories import PartRequestRepository as repo
    stages = _pipeline(repo.find_unquoted, {}, [], limit=5)
    keys = [list(s)[0] for s in stages]
    assert stages[keys.index("$addFields")]["$addFields"] == {"_sortAt": {"$convert": {"input": "$createdAt", "to": "date", "onError": None, "onNull": None}}}
    assert stages[keys.index("$sort")]["$sort"] == {"_sortAt": -1, "_id": -1}
    assert keys.index("$sort") < keys.index("$limit")
    assert {"$project": {"_sortAt": 0}} in stages


# ---- repair script ---------------------------------------------------------

def test_convert_text_dates_parses_only_text_fields():
    from scripts.fix_request_text_dates import convert_text_dates, parse_text_date

    now = datetime(2026, 12, 9, 1, 30, tzinfo=timezone.utc)
    assert parse_text_date("2026-12-09T01:30:00.000Z") == now
    assert parse_text_date("2026-12-08T19:30:00-06:00") == now
    assert parse_text_date("2026-12-09T01:30:00") == now
    changes = convert_text_dates({"createdAt": "2026-12-09T01:30:00.000Z", "updatedAt": now})
    assert changes == {"createdAt": now}
    assert convert_text_dates({"createdAt": now, "updatedAt": now}) == {}
