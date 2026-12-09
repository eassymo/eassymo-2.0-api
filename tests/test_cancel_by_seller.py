"""cancel_by_seller: the selling store backs out of an order that is has not been delivered."""
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.services import OrderCancellationService as svc
from app.services import MostradorFolioService, NotificationService, PickupCodeService, notification_fanout
from tests.test_report_failed_delivery import OID, SELLER, _doc

STORE, STRANGER = "store-uid", "stranger-uid"


class Fake:
    def __init__(self, doc):
        self.doc = doc
        self.calls = []
        self.race_lost = False

    def find_by_id(self, oid):
        return [dict(self.doc)]

    def cancel_if_status(self, oid, allowed, set_):
        self.calls.append(("cancel", allowed, set_))
        if self.race_lost or self.doc["status"] not in allowed:
            return None
        self.doc.update(set_)
        return dict(self.doc)


@pytest.fixture
def env():
    started = []

    def make(status="WAITING_FOR_CONFIRMATION", **extra):
        doc = _doc(status=status, assignment=extra.pop("assignment", None))
        doc["delivery_assignment"] = extra.pop("delivery_assignment", None)
        doc["status_history"] = []
        doc.update(extra)
        fake = Fake(doc)
        offers = MagicMock()
        offers.find.return_value = [{"_id": "x1"}, {"_id": "x2"}]
        rsg = MagicMock()
        rsg.find_by_group_and_request_id.return_value = None
        pr = MagicMock()
        patches = [
            patch.object(svc.orderRepository, "find_by_id", side_effect=fake.find_by_id),
            patch.object(svc.orderRepository, "cancel_if_status", side_effect=fake.cancel_if_status),
            patch.object(svc, "_user_in_group", side_effect=lambda uid, g: uid == STORE and g == SELLER),
            patch.object(svc, "offerRepository", offers),
            patch.object(svc, "requestStatusByGroupRepository", rsg),
            patch.object(svc, "partRequestRepository", pr),
            patch.object(svc.groupRepository, "find_by_id", return_value={"name": "AUTOPARTES ALEX"}),
            patch.object(PickupCodeService, "delete_code"),
            patch.object(notification_fanout, "fanout_order_canceled"),
            patch.object(notification_fanout, "fanout_delivery_canceled"),
            patch.object(NotificationService, "resolve_decisions"),
        ]
        mocks = [p.start() for p in patches]
        fake.offers, fake.rsg, fake.pr = offers, rsg, pr
        fake.delete_code, fake.fanout, fake.rider_alert, fake.resolve = mocks[7], mocks[8], mocks[9], mocks[10]
        fake.patches = patches
        started.append(fake)
        return fake

    yield make
    for f in started:
        for p in f.patches:
            p.stop()


def _go(uid=STORE, reason="sold", note="Se vendió en mostrador"):
    return svc.cancel_by_seller(str(OID), uid, reason, note)


@pytest.mark.parametrize("status", sorted(s.value for s in svc.SELLER_CANCELABLE))
def test_each_cancelable_status_cancels(env, status):
    fake = env(status)
    result = _go()
    assert result["status"] == "CANCELED"
    assert fake.doc["status_history"][-1]["status"] == "CANCELED"
    c = fake.doc["cancellation"]
    assert (c["by"], c["group_id"], c["user_id"], c["reason"], c["note"]) == ("seller", SELLER, STORE, "sold", "Se vendió en mostrador")
    assert isinstance(c["at"], datetime)


@pytest.mark.parametrize("status,detail", [
    ("RECIEVED", "Esta orden ya se entregó."),
    ("IN_PERSON_COMPLETED", "Esta orden ya se entregó."),
    ("CANCELED", "Esta orden ya fue cancelada."),
])
def test_not_cancelable_status_is_409(env, status, detail):
    fake = env(status)
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409 and exc.value.detail == detail
    assert not fake.fanout.called


def _mostrador(env, status="IN_PERSON_PENDING"):
    fake = env(status, origin="mostrador", mostrador_folio_id="folio-1")
    fake.mark_piece = MagicMock()
    patcher = patch.object(MostradorFolioService, "mark_piece_order_canceled", fake.mark_piece)
    patcher.start()
    fake.patches.append(patcher)
    return fake


def test_mostrador_pending_order_cancels_to_in_person_canceled(env):
    fake = _mostrador(env)
    result = _go()
    assert result["status"] == "IN_PERSON_CANCELED"
    assert fake.doc["status_history"][-1]["status"] == "IN_PERSON_CANCELED"
    c = fake.doc["cancellation"]
    assert (c["by"], c["group_id"], c["user_id"], c["reason"], c["note"]) == ("seller", SELLER, STORE, "sold", "Se vendió en mostrador")
    fake.mark_piece.assert_called_once_with("folio-1", str(OID), c["at"])
    # nothing reopens and nobody is told
    assert not fake.offers.edit_offer.called
    assert not fake.pr.edit_part_request.called
    assert not fake.rsg.insert.called
    assert "part_request.last_cancellation" not in fake.calls[0][2]
    assert not fake.fanout.called and not fake.rider_alert.called


def test_mostrador_ready_for_pickup_cancel_deletes_pickup_code(env):
    fake = _mostrador(env, "IN_PERSON_READY_FOR_PICKUP")
    assert _go()["status"] == "IN_PERSON_CANCELED"
    fake.delete_code.assert_called_once_with(str(OID))
    assert fake.mark_piece.called


def test_mostrador_completed_order_cannot_be_canceled(env):
    fake = _mostrador(env, "IN_PERSON_COMPLETED")
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409 and exc.value.detail == "Esta orden ya se entregó."
    assert not fake.mark_piece.called


def test_mostrador_already_canceled_is_409(env):
    fake = _mostrador(env, "IN_PERSON_CANCELED")
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409 and exc.value.detail == "Esta orden ya fue cancelada."
    assert fake.mark_piece.call_count == 1  # the idempotent repair, see the retry test


def test_mostrador_piece_is_marked_before_the_pickup_code_is_deleted(env):
    fake = _mostrador(env)
    order = MagicMock()
    order.attach_mock(fake.mark_piece, "mark")
    order.attach_mock(fake.delete_code, "delete")
    _go()
    assert [c[0] for c in order.mock_calls] == ["mark", "delete"]


def test_mostrador_pickup_code_failure_does_not_fail_the_cancel(env):
    fake = _mostrador(env)
    fake.delete_code.side_effect = RuntimeError("redis down")
    assert _go()["status"] == "IN_PERSON_CANCELED"
    assert fake.mark_piece.called


def test_mostrador_retry_on_a_canceled_order_repairs_the_piece_then_409(env):
    fake = _mostrador(env, "IN_PERSON_CANCELED")
    fake.doc["cancellation"] = {"at": datetime(2026, 12, 8)}
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409 and exc.value.detail == "Esta orden ya fue cancelada."
    fake.mark_piece.assert_called_once_with("folio-1", str(OID), datetime(2026, 12, 8))


def test_mostrador_pickup_code_is_deleted_even_when_the_piece_mark_fails(env):
    fake = _mostrador(env, "IN_PERSON_READY_FOR_PICKUP")
    fake.mark_piece.side_effect = RuntimeError("db down")
    with pytest.raises(RuntimeError):
        _go()
    assert fake.doc["status"] == "IN_PERSON_CANCELED"
    fake.delete_code.assert_called_once_with(str(OID))


def test_mostrador_retry_deletes_the_pickup_code_then_409(env):
    fake = _mostrador(env, "IN_PERSON_CANCELED")
    fake.doc["cancellation"] = {"at": datetime(2026, 12, 8)}
    fake.delete_code.side_effect = RuntimeError("redis down")
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409 and exc.value.detail == "Esta orden ya fue cancelada."
    fake.delete_code.assert_called_once_with(str(OID))


def test_mostrador_retry_by_a_stranger_does_not_touch_the_folio(env):
    fake = _mostrador(env, "IN_PERSON_CANCELED")
    with pytest.raises(HTTPException) as exc:
        _go(uid=STRANGER)
    assert exc.value.status_code == 403
    assert not fake.mark_piece.called


def test_mostrador_cancel_syncs_the_assigned_folio_after_marking_the_piece(env):
    fake = _mostrador(env)
    sync = MagicMock()
    order = MagicMock()
    order.attach_mock(fake.mark_piece, "mark")
    order.attach_mock(sync, "sync")
    with patch.object(MostradorFolioService, "sync_assigned_folio", sync):
        _go()
    assert [c[0] for c in order.mock_calls] == ["mark", "sync"]
    sync.assert_called_once_with("folio-1")


def test_mostrador_cancel_survives_a_failing_folio_sync(env):
    _mostrador(env)
    with patch.object(MostradorFolioService, "sync_assigned_folio", side_effect=RuntimeError("db")):
        assert _go()["status"] == "IN_PERSON_CANCELED"


def test_mostrador_order_without_a_folio_id_cancels_and_skips_the_piece_mark(env):
    fake = env("IN_PERSON_PENDING", origin="mostrador")
    fake.mark_piece = MagicMock()
    with patch.object(MostradorFolioService, "mark_piece_order_canceled", fake.mark_piece):
        assert _go()["status"] == "IN_PERSON_CANCELED"
        assert not fake.mark_piece.called
        with pytest.raises(HTTPException) as exc:
            _go()
    assert exc.value.status_code == 409 and exc.value.detail == "Esta orden ya fue cancelada."


def test_an_order_with_only_a_folio_id_is_treated_as_mostrador(env):
    fake = env("IN_PERSON_PENDING", mostrador_folio_id="folio-1")
    with patch.object(MostradorFolioService, "mark_piece_order_canceled") as mark:
        assert _go()["status"] == "IN_PERSON_CANCELED"
    mark.assert_called_once()
    assert not fake.fanout.called


def test_mostrador_cancel_by_non_member_is_403(env):
    fake = _mostrador(env)
    with pytest.raises(HTTPException) as exc:
        _go(uid=STRANGER)
    assert exc.value.status_code == 403 and exc.value.detail == "Solo la tienda que vende puede cancelar esta orden."
    assert not fake.mark_piece.called


def test_mostrador_cancel_loses_race_and_leaves_the_piece_alone(env):
    fake = _mostrador(env)
    fake.race_lost = True
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409 and exc.value.detail == svc.CHANGED_MEANWHILE
    assert not fake.mark_piece.called and not fake.delete_code.called


def test_not_seller_is_403(env):
    env()
    with pytest.raises(HTTPException) as exc:
        _go(uid=STRANGER)
    assert exc.value.status_code == 403 and exc.value.detail == "Solo la tienda que vende puede cancelar esta orden."


@pytest.mark.parametrize("reason,note", [("x", None), ("sold", "a" * 201)])
def test_invalid_input_is_422(env, reason, note):
    env()
    with pytest.raises(HTTPException) as exc:
        _go(reason=reason, note=note)
    assert exc.value.status_code == 422


def test_note_is_trimmed_and_blank_becomes_none(env):
    fake = env()
    _go(note="   ")
    assert fake.doc["cancellation"]["note"] is None


def test_race_loser_gets_409_and_nothing_else_changes(env):
    fake = env("CONFIRMED")
    fake.race_lost = True
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409 and exc.value.detail == "La orden cambió mientras la cancelabas. Revisa su estado."
    fake.offers.edit_offer.assert_not_called()
    fake.pr.edit_part_request.assert_not_called()
    fake.rsg.insert.assert_not_called()
    fake.fanout.assert_not_called()
    fake.resolve.assert_not_called()


def test_side_effects(env):
    fake = env()
    _go()
    fake.offers.edit_offer.assert_called_once_with("offer-1", {"status": "No_Inventory"})
    saved = fake.rsg.insert.call_args.args[0]
    assert (saved.group_id, saved.request_id, saved.status.value) == (SELLER, "req-1", "No_Inventory")
    request_id, data = fake.pr.edit_part_request.call_args.args
    assert request_id == "req-1" and data["status"] == "Created" and data["isActive"] is True
    last = data["last_cancellation"]
    assert last["store_name"] == "Autopartes Alex" and last["store_group_id"] == SELLER
    assert last["order_id"] == str(OID) and last["reason"] == "sold"
    fake.delete_code.assert_called_once_with(str(OID))
    assert fake.fanout.call_count == 1 and fake.fanout.call_args.kwargs["remaining_offers"] == 2
    fake.resolve.assert_called_once_with(f"order:{OID}:confirm")


def test_existing_request_status_is_updated_not_duplicated(env):
    fake = env()
    existing = MagicMock(id="rs1", status=None)
    fake.rsg.find_by_group_and_request_id.return_value = existing
    _go()
    fake.rsg.insert.assert_not_called()
    fake.rsg.update.assert_called_once()


def test_assigned_rider_gets_the_canceled_alert_with_assignment(env):
    assignment = {"type": "group_member", "user_id": "rider-1", "assigned_at": datetime.utcnow()}
    fake = env("WAITING_FOR_COLLECTION", delivery_assignment=assignment)
    _go()
    alerted = fake.rider_alert.call_args.kwargs["order"]
    assert alerted["delivery_assignment"]["user_id"] == "rider-1"
    fake.delete_code.assert_called_once()


def test_end_to_end_buyer_group_gets_the_real_cancel_notice(env):
    fake = env()
    fake.patches[8].stop()  # use the real fanout_order_canceled
    fake.doc["offer_group"] = {"name": "AUTOPARTES ALEX"}
    with patch("app.services.notification_fanout._users_by_group_ids", return_value=[{"_id": "buyer-1", "users": ["b1"]}]), \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        _go(reason="no_stock", note=None)
    n = batch.call_args.args[0][0]
    assert n.title == "Autopartes Alex canceló tu pedido" and n.decision_key == "request:req-1:choose"
    assert n.body.startswith("Balata: no hay existencia.") and "Tienes 2 ofertas más" in n.body
    fake.patches[8].start()


def test_the_order_carries_the_cancel_so_comprando_can_see_it(env):
    fake = env()
    _go()
    last = fake.doc["part_request.last_cancellation"]
    assert last["order_id"] == str(OID) and last["store_group_id"] == SELLER and last["reason"] == "sold"
    assert fake.doc["part_request.isActive"] is True


RIDER = {"type": "group_member", "user_id": "rider-1", "assigned_at": datetime.utcnow()}


def _rider_body(env, status, **extra):
    """Cancel with the real rider fanout and return the body the rider would read."""
    fake = env(status, delivery_assignment=RIDER, **extra)
    fake.patches[9].stop()
    try:
        with patch.object(notification_fanout, "_send_one") as send:
            _go()
    finally:
        fake.patches[9].start()
    return send.call_args.args[0].metaData["body"]


def test_dispatched_order_can_be_canceled(env):
    fake = env("DISPATCHED", delivery_assignment=RIDER)
    assert _go()["status"] == "CANCELED"
    fake.pr.edit_part_request.assert_called_once()
    assert fake.pr.edit_part_request.call_args.args[1]["status"] == "Created"
    assert fake.rider_alert.call_args.kwargs["left_store"] is True


def test_dispatched_cancel_tells_rider_to_return_without_picked_up_at(env):
    assert not _doc("DISPATCHED").get("picked_up_at")
    assert _rider_body(env, "DISPATCHED").endswith("Devuélvela a la tienda.")


def test_waiting_for_collection_cancel_tells_rider_not_to_pick_up(env):
    body = _rider_body(env, "WAITING_FOR_COLLECTION")
    assert body.endswith("No la recojas.")


def test_received_order_cannot_be_canceled(env):
    env("RECIEVED")
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409 and exc.value.detail == "Esta orden ya se entregó."


def test_cancel_loses_race_when_status_moved(env):
    fake = env("DISPATCHED", delivery_assignment=RIDER)
    fake.race_lost = True
    with pytest.raises(HTTPException) as exc:
        _go()
    assert exc.value.status_code == 409
    assert exc.value.detail == "La orden cambió mientras la cancelabas. Revisa su estado."
    fake.rider_alert.assert_not_called()
