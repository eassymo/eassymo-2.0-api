"""The store hears when the buyer cancels an order: one notice, never the rider."""
from datetime import datetime
from unittest.mock import patch

import pytest

from app.services import NotificationService, notification_fanout as fanout
from tests.test_cancel_by_buyer import BUYER_GROUP, BUYER_UID, _go, env  # noqa: F401  (env is a fixture)

BUYER, SELLER = "buyer-1", "seller-1"
SELLER_USERS = [{"_id": SELLER, "users": ["owner-uid", "rider-uid"]}]


def _order(reason="bought_elsewhere", assignment=None):
    return {
        "_id": "order-1",
        "offer": {"group_id": SELLER},
        "offer_group": {"_id": SELLER, "name": "Refacciones Lupita"},
        "request_group": {"_id": BUYER, "name": "TALLER MECÁNICO HERNÁNDEZ"},
        "part_request": {"creatorGroup": BUYER, "part": {"tipoParteDescripcion": "Balatas Delanteras"}},
        "cancellation": {"by": "buyer", "reason": reason},
        "delivery_assignment": assignment,
    }


@pytest.fixture
def sent():
    stored = []

    def insert_many(docs, state="pending"):
        out = [{**d, "_id": f"n{i}"} for i, d in enumerate(docs)]
        stored.extend(out)
        return out

    with patch.object(NotificationService.notificationRepository, "insert_many", side_effect=insert_many), \
         patch.object(NotificationService.realtime_bus, "publish_inbox_events"), \
         patch.object(NotificationService.notificationRepository, "mark_delivered"), \
         patch.object(NotificationService.push_service, "send_push_batch"), \
         patch.object(fanout, "_users_by_group_ids", side_effect=lambda ids: [g for g in SELLER_USERS if g["_id"] in ids]):
        yield stored


def test_store_hears_title_and_body(sent):
    fanout.fanout_order_canceled_by_buyer(order=_order())
    assert {n["owner"] for n in sent} == {"owner-uid", "rider-uid"}
    n = sent[0]
    assert n["type"] == "ORDER_CANCELED_BY_BUYER" and n["side"] == "sell"
    assert n["title"] == "Taller Mecánico Hernández canceló su pedido"
    assert n["body"] == "Balatas delanteras: ya la compró en otro lado."
    assert n["navigateToUrl"] == "/order-management-v3/order-1?currentRole=2"
    assert not n.get("decision_key")


@pytest.mark.parametrize("reason,text", [
    ("wrong_part", "pidió la pieza equivocada"), ("other", "otro motivo"), ("weird", "otro motivo")])
def test_reason_texts(sent, reason, text):
    fanout.fanout_order_canceled_by_buyer(order=_order(reason))
    assert sent[0]["body"] == f"Balatas delanteras: {text}."


def test_rider_is_never_notified(sent):
    with patch.object(fanout, "_rider_notification") as rider:
        fanout.fanout_order_canceled_by_buyer(
            order=_order(assignment={"type": "group_member", "user_id": "rider-uid"}))
    assert not rider.called
    assert {n["owner"] for n in sent} == {"owner-uid"}


def test_retry_sends_no_second_notice(env):  # noqa: F811
    fake = env("CANCELED", cancellation={"by": "buyer", "group_id": BUYER_GROUP, "user_id": BUYER_UID,
                                         "reason": "wrong_part", "note": None, "at": datetime.utcnow()})
    _go()
    assert not fake.fanout.called
