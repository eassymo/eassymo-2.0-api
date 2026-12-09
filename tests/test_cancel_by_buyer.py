"""cancel_by_buyer: the buyer backs out of an order before a rider is assigned."""
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.services import OrderCancellationService as svc
from app.services import NotificationService, PartRequestService, PickupCodeService, notification_fanout
from tests.test_report_failed_delivery import OID, _doc

BUYER_UID, STRANGER = "buyer-uid", "stranger-uid"
BUYER_GROUP = "buyer-1"
RIDER = {"type": "group_member", "user_id": "rider-1", "assigned_at": datetime.utcnow()}

ASSIGNED = "La tienda ya asignó repartidor. Ya no se puede cancelar."


class Fake:
    def __init__(self, doc):
        self.doc = doc
        self.calls = []
        self.race_assignment = None  # set to simulate a rider assigned between the read and the update

    def find_by_id(self, oid):
        return [dict(self.doc)]

    def _update(self, kind, oid, allowed, set_, unassigned):
        self.calls.append((kind, allowed, set_))
        if self.race_assignment is not None:
            self.doc["delivery_assignment"] = self.race_assignment
            self.race_assignment = None
            return None
        if self.doc["status"] not in allowed or (unassigned and self.doc.get("delivery_assignment")):
            return None
        self.doc.update(set_)
        return dict(self.doc)

    def cancel_if_status(self, oid, allowed, set_):
        return self._update("cancel_if_status", oid, allowed, set_, False)

    def cancel_if_status_unassigned(self, oid, allowed, set_):
        return self._update("cancel_if_status_unassigned", oid, allowed, set_, True)


@pytest.fixture
def env():
    started = []

    def make(status="CONFIRMED", pickup=False, **extra):
        doc = _doc(status=status)
        doc["delivery_assignment"] = extra.pop("delivery_assignment", None)
        if pickup:
            doc["part_request"]["fulfillment_type"] = "pickup"
        doc["status_history"] = []
        doc.update(extra)
        fake = Fake(doc)
        offers, pr = MagicMock(), MagicMock()
        patches = [
            patch.object(svc.orderRepository, "find_by_id", side_effect=fake.find_by_id),
            patch.object(svc.orderRepository, "cancel_if_status", side_effect=fake.cancel_if_status),
            patch.object(svc.orderRepository, "cancel_if_status_unassigned",
                         side_effect=fake.cancel_if_status_unassigned),
            patch.object(svc, "_user_in_group", side_effect=lambda uid, g: uid == BUYER_UID and g == BUYER_GROUP),
            patch.object(svc, "offerRepository", offers),
            patch.object(svc, "partRequestRepository", pr),
            patch.object(PartRequestService, "close_request_side_effects"),
            patch.object(PickupCodeService, "delete_code"),
            patch.object(notification_fanout, "fanout_order_canceled_by_buyer"),
            patch.object(NotificationService, "resolve_decisions"),
        ]
        mocks = [p.start() for p in patches]
        fake.offers, fake.pr = offers, pr
        fake.close, fake.delete_code, fake.fanout, fake.resolve = mocks[6], mocks[7], mocks[8], mocks[9]
        fake.patches = patches
        started.append(fake)
        return fake

    yield make
    for f in reversed(started):  # unwind newest first: one test may build several envs over the same attributes
        for p in reversed(f.patches):
            p.stop()


def _go(uid=BUYER_UID, group=BUYER_GROUP, reason="bought_elsewhere", note=None, reopen=True):
    return svc.cancel_by_buyer(str(OID), uid, group, reason, note, reopen)


def _409(detail, **kw):
    with pytest.raises(HTTPException) as exc:
        _go(**kw)
    assert exc.value.status_code == 409 and exc.value.detail == detail


def _untouched(fake):
    assert not fake.close.called and not fake.pr.edit_part_request.called
    assert not fake.offers.edit_offer.called and not fake.fanout.called and not fake.resolve.called


@pytest.mark.parametrize("status", ["WAITING_FOR_CONFIRMATION", "CONFIRMED", "READY_TO_BE_DISPATCHED"])
def test_delivery_order_before_rider_is_canceled(env, status):
    fake = env(status)
    result = _go()
    assert result["status"] == "CANCELED"
    assert fake.calls[0][0] == "cancel_if_status_unassigned"
    assert fake.doc["status_history"][-1]["status"] == "CANCELED"
    c = fake.doc["cancellation"]
    assert {k: c[k] for k in ("by", "group_id", "user_id", "reason", "note", "reopen")} == {
        "by": "buyer", "group_id": BUYER_GROUP, "user_id": BUYER_UID, "reason": "bought_elsewhere",
        "note": None, "reopen": None}
    assert isinstance(c["at"], datetime)
    fake.close.assert_called_once_with("req-1")
    fake.pr.edit_part_request.assert_not_called()
    fake.offers.edit_offer.assert_called_once_with("offer-1", {"status": "Created"})
    assert "last_cancellation" not in str(fake.calls[0][2]) and "last_cancellation" not in str(fake.pr.mock_calls)
    assert fake.calls[0][2]["part_request.isActive"] is False
    fake.delete_code.assert_called_once_with(str(OID))
    fake.resolve.assert_called_once_with(f"order:{OID}:confirm")
    fake.fanout.assert_called_once_with(order=result)


@pytest.mark.parametrize("status", ["CONFIRMED", "WAITING_FOR_COLLECTION"])
def test_rider_assigned_is_409(env, status):
    fake = env(status, delivery_assignment=RIDER)
    _409(ASSIGNED)
    assert fake.calls == []
    _untouched(fake)


def test_rider_assigned_meanwhile_is_409_and_changes_nothing(env):
    fake = env("CONFIRMED")
    fake.race_assignment = RIDER
    _409(ASSIGNED)
    assert len(fake.calls) == 1
    _untouched(fake)
    assert not fake.delete_code.called


def test_lost_race_without_a_reason_to_block_is_changed_meanwhile(env):
    fake = env("CONFIRMED")
    fake.race_assignment = None
    fake.doc["status"] = "CONFIRMED"
    with patch.object(fake, "_update", return_value=None):
        _409(svc.CHANGED_MEANWHILE)
    _untouched(fake)


def test_dispatched_received_and_mostrador_are_409(env):
    env("DISPATCHED")
    _409("Tu pedido ya va en camino. Ya no se puede cancelar.")
    env("RECIEVED")
    _409("Esta orden ya se entregó.")
    env("IN_PERSON_PENDING", origin="mostrador", mostrador_folio_id="folio-1")
    _409("Esta orden se cancela desde su folio.")


@pytest.mark.parametrize("assignment", [None, RIDER])
def test_pickup_ready_is_cancelable(env, assignment):
    fake = env("WAITING_FOR_CUSTOMER_PICKUP", pickup=True, delivery_assignment=assignment)
    assert _go()["status"] == "CANCELED"
    assert fake.calls[0][0] == "cancel_if_status"


def test_pickup_ready_with_stray_assignment_is_cancelable(env):
    fake = env("WAITING_FOR_CUSTOMER_PICKUP", pickup=True, delivery_assignment=RIDER)
    assert _go()["status"] == "CANCELED"
    assert [c[0] for c in fake.calls] == ["cancel_if_status"]


def test_delivery_order_waiting_for_customer_pickup_is_not_cancelable(env):
    fake = env("WAITING_FOR_CUSTOMER_PICKUP")
    _409("Esta orden ya se entregó.")
    _untouched(fake)


@pytest.mark.parametrize("reason,reopen,reopens,stored", [
    ("wrong_part", True, True, None),
    ("wrong_part", False, True, None),
    ("other", True, True, True),
    ("other", False, False, False),
    ("bought_elsewhere", True, False, None),
])
def test_request_outcome_follows_reason_and_reopen(env, reason, reopen, reopens, stored):
    fake = env()
    _go(reason=reason, reopen=reopen)
    assert fake.doc["cancellation"]["reopen"] is stored
    assert fake.calls[0][2]["part_request.isActive"] is reopens
    if reopens:
        fake.pr.edit_part_request.assert_called_once_with("req-1", {"status": "Created", "isActive": True})
        assert not fake.close.called
    else:
        fake.close.assert_called_once_with("req-1")
        assert not fake.pr.edit_part_request.called


@pytest.mark.parametrize("kw", [{"uid": STRANGER}, {"group": "other-group"}])
def test_non_buyer_is_403(env, kw):
    fake = env()
    with pytest.raises(HTTPException) as exc:
        _go(**kw)
    assert exc.value.status_code == 403 and exc.value.detail == "Solo quien hizo el pedido puede cancelarlo."
    assert fake.calls == []
    _untouched(fake)


def test_buyer_retry_is_done_without_side_effects(env):
    fake = env("CANCELED", cancellation={"by": "buyer", "group_id": BUYER_GROUP, "user_id": BUYER_UID,
                                         "reason": "wrong_part", "note": None, "at": datetime.utcnow()})
    assert _go()["status"] == "CANCELED"
    assert fake.calls == []
    _untouched(fake)
    assert not fake.delete_code.called


@pytest.mark.parametrize("by", ["seller", "support"])
def test_canceled_by_store_is_409(env, by):
    fake = env("CANCELED", cancellation={"by": by, "group_id": "seller-1", "user_id": "x",
                                         "reason": "sold", "note": None, "at": datetime.utcnow()})
    _409("Esta orden ya fue cancelada.")
    _untouched(fake)


def test_bad_reason_or_long_note_is_422(env):
    fake = env()
    for kw, detail in [({"reason": "sold"}, "Motivo no válido."),
                       ({"note": "a" * 201}, "La nota no puede pasar de 200 caracteres.")]:
        with pytest.raises(HTTPException) as exc:
            _go(**kw)
        assert exc.value.status_code == 422 and exc.value.detail == detail
    assert fake.calls == []


def test_a_failing_side_effect_never_fails_the_cancel(env):
    fake = env()
    fake.close.side_effect = RuntimeError("db")
    fake.offers.edit_offer.side_effect = RuntimeError("db")
    fake.delete_code.side_effect = RuntimeError("db")
    fake.resolve.side_effect = RuntimeError("db")
    assert _go()["status"] == "CANCELED"
    assert fake.fanout.called


def test_repository_filter_only_matches_unassigned_orders_in_an_allowed_status():
    from bson import ObjectId
    from app.repositories import OrderRepository

    oid = ObjectId()
    allowed = ["CONFIRMED", "READY_TO_BE_DISPATCHED"]
    collection = MagicMock()
    with patch.object(OrderRepository.database, "db", {"Orders": collection}):
        OrderRepository.cancel_if_status_unassigned(oid, allowed, {"status": "CANCELED", "delivery_failures": []})
    query, update = collection.find_one_and_update.call_args.args
    assert query == {"_id": oid, "status": {"$in": allowed}, "delivery_assignment": None}
    assert update == {"$set": {"status": "CANCELED"}}
