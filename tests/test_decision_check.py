"""An action on a notice stays open only while the thing it asks for can still be done."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from bson import ObjectId

from app.services import decision_check as dc

NOW = datetime(2026, 12, 9, 22, 0, tzinfo=timezone.utc)


def _oid(days_old: float) -> str:
    return str(ObjectId.from_datetime(NOW - timedelta(days=days_old)))


def _state(**kw) -> dc.DecisionState:
    return dc.DecisionState(**kw)


# --- «Cotizar»: request:<rid>:quote:<group> ---------------------------------------------------------------

def test_quote_stays_open_while_the_request_waits_on_this_store():
    rid = _oid(1)
    state = _state(requests={rid: {"status": "Created"}})
    assert not dc.is_settled(f"request:{rid}:quote:g1", state, NOW)


def test_quote_closes_once_this_store_sent_an_offer():
    rid = _oid(1)
    state = _state(requests={rid: {"status": "Created"}}, quoted={(rid, "g1")})
    assert dc.is_settled(f"request:{rid}:quote:g1", state, NOW)


def test_another_stores_offer_does_not_close_this_stores_quote():
    rid = _oid(1)
    state = _state(requests={rid: {"status": "Created"}}, quoted={(rid, "g2")})
    assert not dc.is_settled(f"request:{rid}:quote:g1", state, NOW)


def test_quote_closes_when_the_store_said_no_stock():
    rid = _oid(1)
    state = _state(requests={rid: {"status": "Created"}}, declined={(rid, "g1")})
    assert dc.is_settled(f"request:{rid}:quote:g1", state, NOW)


def test_quote_closes_once_the_buyer_ordered_from_anyone():
    rid = _oid(1)
    state = _state(requests={rid: {"status": "Created"}}, ordered_requests={rid})
    assert dc.is_settled(f"request:{rid}:quote:g1", state, NOW)


def test_quote_closes_when_the_request_left_the_open_states():
    rid = _oid(1)
    state = _state(requests={rid: {"status": "Offer_selected"}})
    assert dc.is_settled(f"request:{rid}:quote:g1", state, NOW)


def test_quote_closes_when_the_request_is_gone():
    rid = _oid(1)
    assert dc.is_settled(f"request:{rid}:quote:g1", _state(), NOW)


def test_quote_stops_asking_seven_days_after_it_was_asked():
    rid = _oid(30)
    state = _state(requests={rid: {"status": "Created"}})
    key = f"request:{rid}:quote:g1"
    assert not dc.is_settled(key, state, NOW, asked_at=NOW - timedelta(days=6.9))
    assert dc.is_settled(key, state, NOW, asked_at=NOW - timedelta(days=7))


def test_a_fresh_reminder_on_an_old_request_still_asks():
    rid = _oid(30)
    state = _state(requests={rid: {"status": "Created"}})
    assert not dc.is_settled(f"request:{rid}:quote:g1", state, NOW, asked_at=NOW - timedelta(hours=1))


# --- «Ampliar búsqueda» after a canceled order: request:<rid>:choose ---------------------------------------

def test_choose_stays_open_while_the_request_is_reopened_and_unordered():
    rid = _oid(10)
    state = _state(requests={rid: {"status": "Created"}})
    assert not dc.is_settled(f"request:{rid}:choose", state, NOW)


def test_choose_closes_once_the_buyer_ordered_again():
    rid = _oid(1)
    state = _state(requests={rid: {"status": "Created"}}, ordered_requests={rid})
    assert dc.is_settled(f"request:{rid}:choose", state, NOW)


def test_choose_closes_when_the_request_was_selected_or_is_gone():
    rid = _oid(1)
    assert dc.is_settled(f"request:{rid}:choose", _state(requests={rid: {"status": "Offer_selected"}}), NOW)
    assert dc.is_settled(f"request:{rid}:choose", _state(), NOW)


# --- «Confirmar hora»: order:<oid>:confirm -----------------------------------------------------------------

def test_confirm_stays_open_while_the_order_waits_for_confirmation():
    state = _state(orders={"o1": {"status": "WAITING_FOR_CONFIRMATION"}})
    assert not dc.is_settled("order:o1:confirm", state, NOW)


def test_confirm_closes_once_the_order_moved_on_or_is_gone():
    for status in ("CONFIRMED", "CANCELED", "READY_TO_BE_DISPATCHED"):
        assert dc.is_settled("order:o1:confirm", _state(orders={"o1": {"status": status}}), NOW)
    assert dc.is_settled("order:o1:confirm", _state(), NOW)


# --- «Revisar» a list: folio:<fid>:open --------------------------------------------------------------------

def test_folio_stays_open_while_the_list_is_shared():
    assert not dc.is_settled("folio:f1:open", _state(folios={"f1": {"status": "shared"}}), NOW)


def test_folio_closes_once_the_list_is_confirmed_closed_canceled_or_gone():
    for status in ("confirmed", "closed", "canceled"):
        assert dc.is_settled("folio:f1:open", _state(folios={"f1": {"status": status}}), NOW)
    assert dc.is_settled("folio:f1:open", _state(), NOW)


# --- approve an offer: offer:<id>:approve ------------------------------------------------------------------

def test_approve_stays_open_while_the_offer_waits_for_approval():
    for status in ("Pending_Approval", "Workshop_Approval_Pending"):
        assert not dc.is_settled("offer:of1:approve", _state(offers={"of1": {"status": status}}), NOW)


def test_approve_closes_once_the_offer_was_decided_or_is_gone():
    assert dc.is_settled("offer:of1:approve", _state(offers={"of1": {"status": "Created"}}), NOW)
    assert dc.is_settled("offer:of1:approve", _state(), NOW)


# --- anything else is left to the events that settle it ----------------------------------------------------

def test_unknown_kinds_are_never_settled_here():
    for key in ("order:o1:handoff", "order:o1:issue:i1", "commissioner_invite:c1", "garbage", ""):
        assert not dc.is_settled(key, _state(), NOW)


# --- settle_stale: reads the inbox's open actions and closes only the stale ones --------------------------

def test_settle_stale_closes_only_the_stale_docs_of_this_inbox():
    rid_open, rid_ordered = _oid(1), _oid(2)
    open_docs = [
        {"_id": ObjectId.from_datetime(NOW - timedelta(days=1)), "decision_key": f"request:{rid_open}:quote:g1"},
        {"_id": ObjectId(), "decision_key": f"request:{rid_ordered}:quote:g1"},
        {"_id": ObjectId(), "decision_key": "order:o1:confirm"},
    ]
    state = _state(requests={rid_open: {"status": "Created"}, rid_ordered: {"status": "Created"}},
                   ordered_requests={rid_ordered}, orders={"o1": {"status": "CONFIRMED"}})
    coll = MagicMock()
    coll.find.return_value = open_docs
    coll.update_many.return_value.modified_count = 2
    with patch.object(dc, "_inbox", return_value=coll), patch.object(dc, "load_state", return_value=state) as load:
        assert dc.settle_stale("u1", "g1", now=NOW) == 2
    query = coll.find.call_args.args[0]
    assert query == {"owner": "u1", "ownerGroup": "g1", "decision_key": {"$ne": None}, "resolved_at": None}
    assert sorted(load.call_args.args[0]) == sorted(d["decision_key"] for d in open_docs)
    where, update = coll.update_many.call_args.args
    assert where == {"_id": {"$in": [open_docs[1]["_id"], open_docs[2]["_id"]]}, "resolved_at": None}
    assert update["$set"]["resolved_at"] == int(NOW.timestamp() * 1000)


def test_settle_stale_writes_nothing_when_every_action_is_still_open():
    rid = _oid(1)
    coll = MagicMock()
    coll.find.return_value = [{"_id": ObjectId(), "decision_key": f"request:{rid}:quote:g1"}]
    with patch.object(dc, "_inbox", return_value=coll), \
         patch.object(dc, "load_state", return_value=_state(requests={rid: {"status": "Created"}})):
        assert dc.settle_stale("u1", "g1", now=NOW) == 0
    coll.update_many.assert_not_called()


def test_settle_stale_never_raises():
    with patch.object(dc, "_inbox", side_effect=RuntimeError("db down")):
        assert dc.settle_stale("u1", "g1", now=NOW) == 0


# --- load_state: one batched read per collection, live orders only ----------------------------------------

def test_load_state_reads_each_collection_once_and_ignores_canceled_orders():
    rid = _oid(1)
    order_oid, folio_oid, offer_oid = ObjectId(), ObjectId(), ObjectId()
    colls = {name: MagicMock(name=name) for name in ("PartRequests", "Offers", "RequestStatusByGroup", "Orders", "MostradorFolios")}
    colls["PartRequests"].find.return_value = [{"_id": ObjectId(rid), "status": "Created"}]
    colls["Offers"].find.side_effect = [
        [{"request_id": rid, "group_id": "g1"}],                       # sent offers for the quote keys
        [{"_id": offer_oid, "status": "Pending_Approval"}],            # offers to approve
    ]
    colls["RequestStatusByGroup"].find.return_value = [{"request_id": rid, "group_id": "g2"}]
    colls["Orders"].find.side_effect = [
        [{"offer": {"request_id": rid}, "part_request": {"_id": None}}],  # live orders for the requests
        [{"_id": order_oid, "status": "WAITING_FOR_CONFIRMATION"}],      # orders to confirm
    ]
    colls["MostradorFolios"].find.return_value = [{"_id": folio_oid, "status": "shared"}]
    fake_db = MagicMock(__getitem__=lambda self, name: colls[name])
    keys = [f"request:{rid}:quote:g1", f"request:{rid}:choose", f"order:{order_oid}:confirm",
            f"folio:{folio_oid}:open", f"offer:{offer_oid}:approve"]
    with patch.object(dc, "db", fake_db):
        state = dc.load_state(keys)
    assert state.requests == {rid: {"status": "Created"}}
    assert state.quoted == {(rid, "g1")}
    assert state.declined == {(rid, "g2")}
    assert state.ordered_requests == {rid}
    assert state.orders == {str(order_oid): {"status": "WAITING_FOR_CONFIRMATION"}}
    assert state.folios == {str(folio_oid): {"status": "shared"}}
    assert state.offers == {str(offer_oid): {"status": "Pending_Approval"}}
    live_orders_query = colls["Orders"].find.call_args_list[0].args[0]
    assert live_orders_query["status"] == {"$nin": ["CANCELED", "IN_PERSON_CANCELED"]}
    sent_query = colls["Offers"].find.call_args_list[0].args[0]
    assert sent_query["status"] == {"$ne": "Pending_Changes"}


def test_load_state_skips_ids_that_are_not_object_ids():
    fake_db = MagicMock(__getitem__=lambda self, name: MagicMock(find=MagicMock(return_value=[])))
    with patch.object(dc, "db", fake_db):
        state = dc.load_state(["order:not-an-id:confirm", "request:nope:choose"])
    assert state.orders == {} and state.requests == {}
