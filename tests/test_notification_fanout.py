import sys
from unittest.mock import MagicMock, patch

import pytest

sys.modules.setdefault("app.config.database", MagicMock())

from app.services import notification_fanout


def test_fanout_part_request_created_batches_notifications():
    part_requests = [{
        "_id": "pr-1",
        "part": {"tipoParteDescripcion": "Filtro"},
        "subscribedSellers": ["seller-g1"],
    }]

    with patch("app.services.notification_fanout._users_by_group_ids", return_value=[{"_id": "seller-g1", "users": ["u1"]}]), \
         patch("app.services.notification_fanout.callCenterService.get_users_of_callcenters_from_group_ids", return_value=[]), \
         patch("app.services.notification_fanout.groupRepository.find_names_by_ids", return_value={}), \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_part_request_created(
            part_requests=part_requests,
            creator_group_name="Taller Demo",
            subscribed_sellers=["seller-g1"],
        )
        batch.assert_called_once()
        assert len(batch.call_args.args[0]) == 1


def test_fanout_offer_after_insert_notifies_buyer():
    part_request = {
        "_id": "pr-1",
        "creatorGroup": "buyer-g1",
        "part": {"tipoParteDescripcion": "Filtro"},
    }
    offer_payload = {
        "status": "Created",
        "group_id": "seller-g1",
        "group_info": {"name": "Refaccionaria Demo"},
    }

    with patch("app.services.notification_fanout._users_by_group_ids", return_value=[{"_id": "buyer-g1", "users": ["u1"]}]), \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_offer_after_insert(
            offer_payload=offer_payload,
            part_request=part_request,
            offer_id="offer-1",
        )
        batch.assert_called_once()
        assert batch.call_args.args[0][0].type.value == "OFFER_CREATED"


def test_persist_notification_dicts_noop_on_empty():
    with patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.persist_notification_dicts([])
        batch.assert_not_called()


def test_fanout_order_delayed_notifies_buyer_creator():
    order = {
        "_id": "order-1",
        "part_request": {
            "creatorUser": "buyer-u1",
            "creatorGroup": "buyer-g1",
            "part": {"tipoParteDescripcion": "Pastillas"},
        },
        "offer_group": {"name": "Refaccionaria Demo"},
    }

    with patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_order_delayed(order=order)
        batch.assert_called_once()
        notif = batch.call_args.args[0][0]
        assert notif.type.value == "ORDER_DELAYED"
        assert notif.owner == "buyer-u1"
        assert notif.ownerGroup == "buyer-g1"


def _invite_part(maker="Nissan"):
    return {"vehicleInformation": {"maker": maker, "model": "Altima", "year": "2010"},
            "part": {"tipoParteDescripcion": "Filtro"}}


def _fanout_invite(part_requests):
    with patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_part_request_invite(
            invite_id="inv-1", inviter_group_name="Taller Hernández", inviter_user="u1",
            owner="o1", owner_group="g1", part_requests=part_requests)
    return batch


def test_part_request_invite_sends_one_notification_for_all_parts():
    parts = [_invite_part(), _invite_part()]
    batch = _fanout_invite(parts)
    batch.assert_called_once()
    sent = batch.call_args.args[0]
    assert len(sent) == 1
    assert sent[0].title == "Taller Hernández te invita a cotizar"
    assert sent[0].body == "2 piezas · Nissan Altima 2010"
    assert sent[0].navigateToUrl == "/join-request-invite/inv-1"
    assert sent[0].metaData == {"partRequests": parts, "partRequest": parts[0]}


def test_part_request_invite_message_singular():
    sent = _fanout_invite([_invite_part()]).call_args.args[0]
    assert sent[0].title == "Taller Hernández te invita a cotizar"
    assert sent[0].body == "1 pieza · Nissan Altima 2010"


def _canceled_order(reason="sold"):
    return {
        "_id": "order-9",
        "offer": {"group_id": "seller-g1"},
        "offer_group": {"name": "AUTOPARTES ALEX"},
        "cancellation": {"by": "seller", "reason": reason},
        "part_request": {
            "_id": "req-7", "creatorGroup": "buyer-g1", "vehicleId": "veh-3",
            "part": {"tipoParteDescripcion": "Conector De La Linea Del Enfriador De Aceite"},
            "vehicleInformation": {"maker": "Jeep", "model": "J10", "year": 1980},
        },
    }


@pytest.mark.parametrize("remaining,body_tail,label", [
    (3, "Tienes 3 ofertas más para elegir.", "Ver otras ofertas (3)"),
    (0, "Envía tu solicitud a más tiendas.", "Ampliar búsqueda"),
])
def test_fanout_order_canceled_tells_only_the_buyer_group(remaining, body_tail, label):
    with patch("app.services.notification_fanout._users_by_group_ids", return_value=[{"_id": "buyer-g1", "users": ["b1", "b2"]}]) as users, \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_order_canceled(order=_canceled_order(), remaining_offers=remaining)
    users.assert_called_once_with(["buyer-g1"])
    sent = batch.call_args.args[0]
    assert [n.owner for n in sent] == ["b1", "b2"]
    n = sent[0]
    assert n.type.value == "ORDER_CANCELED" and n.side == "buy" and n.vehicle == "Jeep J10 1980"
    assert n.title == "Autopartes Alex canceló tu pedido"
    assert n.body == f"Conector de la linea del enfriador de aceite: ya se vendió. {body_tail}"
    assert n.action == {"label": label, "href": "/request-monitor/veh-3?requestId=req-7"}
    assert n.decision_key == "request:req-7:choose"


def test_received_notifies_the_selling_group_not_the_buyer():
    order = {
        "_id": "order-1", "offer": {"group_id": "seller-g1"}, "offer_group": {"name": "AUTOPARTES ALEX"},
        "request_group": {"name": "TALLER HERNANDEZ"}, "updated_at": "2026-11-23T18:40:00Z",
        "part_request": {"creatorGroup": "buyer-g1", "part": {"tipoParteDescripcion": "Alternador"}},
    }
    with patch("app.services.notification_fanout._users_by_group_ids", return_value=[{"_id": "seller-g1", "users": ["s1"]}]) as users, \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_order_status_change(order=order, new_status="RECIEVED")
    users.assert_called_once_with(["seller-g1"])
    n = batch.call_args.args[0][0]
    assert (n.title, n.body, n.side, n.ownerGroup) == ("Taller Hernandez recibió su pedido", "Alternador · 12:40 p. m.", "sell", "seller-g1")


def test_fanout_part_request_created_notifies_each_part_only_to_its_own_sellers():
    part_requests = [
        {"_id": "pr-wide", "part": {"tipoParteDescripcion": "Filtro"}, "subscribedSellers": ["g-a"]},
        {"_id": "pr-capped", "part": {"tipoParteDescripcion": "Balata"}, "subscribedSellers": ["g-b"]},
    ]
    users = [{"_id": "g-a", "users": ["ua"]}, {"_id": "g-b", "users": ["ub"]}]

    with patch("app.services.notification_fanout._users_by_group_ids", return_value=users) as lookup, \
         patch("app.services.notification_fanout.callCenterService.get_users_of_callcenters_from_group_ids", return_value=[]), \
         patch("app.services.notification_fanout.groupRepository.find_names_by_ids", return_value={}), \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_part_request_created(
            part_requests=part_requests,
            creator_group_name="Taller Demo",
            subscribed_sellers=["g-a", "g-b"],
        )
    lookup.assert_called_once_with(["g-a", "g-b"])
    sent = {(n.owner, n.title, n.body, n.metaData["requestId"]) for n in batch.call_args.args[0]}
    # One notice per (user, group); each seller only sees the part that reached them.
    assert sent == {
        ("ua", "Taller Demo busca una pieza", "Filtro", "pr-wide"),
        ("ub", "Taller Demo busca una pieza", "Balata", "pr-capped"),
    }


def test_fanout_part_request_created_scopes_callcenter_notices_per_part():
    part_requests = [
        {"_id": "pr-wide", "part": {}, "subscribedSellers": ["g-a"]},
        {"_id": "pr-capped", "part": {}, "subscribedSellers": [],
         "nonCompatibleSellers": [{"group_id": "g-b", "reason": "armadora"}]},
    ]
    cc_users = [
        {"group_id": "g-a", "user_id": "cc-a", "callcenter_id": "cc1"},
        {"group_id": "g-b", "user_id": "cc-b", "callcenter_id": "cc1"},
        {"group_id": "g-f", "user_id": "cc-f", "callcenter_id": "cc1"},
    ]

    with patch("app.services.notification_fanout._users_by_group_ids", return_value=[]), \
         patch("app.services.notification_fanout.callCenterService.get_users_of_callcenters_from_group_ids", return_value=cc_users) as cc, \
         patch("app.services.notification_fanout.groupRepository.find_names_by_ids",
               side_effect=lambda ids: {gid: f"name-{gid}" for gid in ids}), \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_part_request_created(
            part_requests=part_requests,
            creator_group_name="Taller Demo",
            subscribed_sellers=["g-a", "g-b", "g-c"],
            subscribed_followers=["g-f"],
        )
    cc.assert_called_once_with(["g-a", "g-b", "g-c", "g-f"])
    sent = {(n.owner, tuple(n.metaData["requestIds"])) for n in batch.call_args.args[0]}
    # g-c was selected but reaches no part (capped out); followers reach every part, in one notice.
    assert sent == {("cc-a", ("pr-wide",)), ("cc-b", ("pr-capped",)), ("cc-f", ("pr-wide", "pr-capped"))}


@pytest.mark.parametrize("sellers", [["seller-g1"], []])
def test_fanout_part_request_created_notifies_followers_once(sellers):
    part_requests = [{
        "_id": "pr-1",
        "part": {"tipoParteDescripcion": "Filtro"},
        "subscribedSellers": sellers,
        # A follower can also be a seller of the part: still one notice.
        "subscribedFollowers": ["follower-g1", *sellers],
    }]
    users = [{"_id": "seller-g1", "users": ["u1"]}, {"_id": "follower-g1", "users": ["u2"]}]

    with patch("app.services.notification_fanout._users_by_group_ids",
               side_effect=lambda ids: [g for g in users if g["_id"] in ids]), \
         patch("app.services.notification_fanout.callCenterService.get_users_of_callcenters_from_group_ids", return_value=[]), \
         patch("app.services.notification_fanout.groupRepository.find_names_by_ids", return_value={}), \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_part_request_created(
            part_requests=part_requests,
            creator_group_name="Taller Demo",
            subscribed_sellers=sellers,
            subscribed_followers=["follower-g1"],
        )

    assert sorted(n.ownerGroup for n in batch.call_args.args[0]) == sorted(["follower-g1", *sellers])


def _part(pr_id, name, sellers, **extra):
    return {"_id": pr_id, "part": {"tipoParteDescripcion": name}, "subscribedSellers": sellers, **extra}


def _run_fanout(part_requests, users, sellers, *, followers=None, cc_users=(), names=None):
    with patch("app.services.notification_fanout._users_by_group_ids",
               side_effect=lambda ids: [g for g in users if g["_id"] in ids]), \
         patch("app.services.notification_fanout.callCenterService.get_users_of_callcenters_from_group_ids",
               return_value=list(cc_users)), \
         patch("app.services.notification_fanout.groupRepository.find_names_by_ids",
               side_effect=lambda ids: {g: (names or {}).get(g, f"name-{g}") for g in ids}) as lookup, \
         patch("app.services.notification_fanout.groupRepository.find_by_id") as find_by_id, \
         patch("app.services.notification_fanout.send_notifications_batch") as batch:
        notification_fanout.fanout_part_request_created(
            part_requests=part_requests,
            creator_group_name="Taller Demo",
            subscribed_sellers=sellers,
            subscribed_followers=followers,
        )
    return (batch.call_args.args[0] if batch.called else []), lookup, find_by_id


def test_compound_one_notice_per_user_for_three_parts():
    parts = [_part("r1", "Filtro", ["s1"]), _part("r2", "Balata", ["s1"]), _part("r3", "Bujia", ["s1"])]
    sent, _, _ = _run_fanout(parts, [{"_id": "s1", "users": ["u1", "u2"]}], ["s1"])
    assert len(sent) == 2
    for n in sent:
        assert "busca 3 piezas" in n.title
        assert n.metaData == {"requestId": "r1", "requestIds": ["r1", "r2", "r3"]}
        assert n.navigateToUrl.endswith("/r1")


def test_compound_lists_only_the_parts_the_seller_got():
    parts = [_part("r1", "Filtro", ["s1", "s2"]), _part("r2", "Balata", ["s1"])]
    users = [{"_id": "s1", "users": ["u1"]}, {"_id": "s2", "users": ["u2"]}]
    sent, _, _ = _run_fanout(parts, users, ["s1", "s2"])
    by_owner = {n.owner: n for n in sent}
    assert by_owner["u2"].title == "Taller Demo busca una pieza" and by_owner["u2"].body == "Filtro"
    assert by_owner["u2"].metaData == {"requestId": "r1", "requestIds": ["r1"]}
    assert "busca 2 piezas" in by_owner["u1"].title
    assert by_owner["u1"].metaData["requestIds"] == ["r1", "r2"]


def test_compound_one_per_user_and_group():
    parts = [_part("r1", "Filtro", ["s1", "s2"], subscribedFollowers=["s2"]), _part("r2", "Balata", ["s1"])]
    users = [{"_id": "s1", "users": ["u1"]}, {"_id": "s2", "users": ["u1"]}]
    sent, _, _ = _run_fanout(parts, users, ["s1", "s2"], followers=["s2"])
    assert len(sent) == 2
    assert {n.ownerGroup for n in sent if n.owner == "u1"} == {"s1", "s2"}


def test_callcenter_one_notice_per_user_per_group():
    parts = [_part("r1", "Filtro", ["s1"]), _part("r2", "Balata", ["s1"])]
    cc = [{"group_id": "s1", "user_id": "cc-u", "callcenter_id": "cc1"}]
    sent, _, _ = _run_fanout(parts, [], ["s1"], cc_users=cc)
    assert len(sent) == 1
    assert "recibió 2 piezas" in sent[0].title
    assert sent[0].metaData["requestIds"] == ["r1", "r2"]


def test_callcenter_names_one_query_only_for_groups_with_users():
    sellers = [f"s{i}" for i in range(40)]
    parts = [_part("r1", "Filtro", sellers)]
    cc = [{"group_id": "s7", "user_id": "cc-u", "callcenter_id": "cc1"}]
    sent, lookup, find_by_id = _run_fanout(parts, [], sellers, cc_users=cc)
    lookup.assert_called_once()
    assert set(lookup.call_args.args[0]) == {"s7", "cc1"}
    find_by_id.assert_not_called()
    assert len(sent) == 1


def test_callcenter_users_one_query_no_limit():
    from app.services import CallCenterService
    conns = [MagicMock(callcenter_id="cc1", group_id="g1"), MagicMock(callcenter_id="cc2", group_id="g2")]
    users = [{"uid": f"u{i}", "name": f"n{i}", "groups": ["cc1"] if i < 30 else ["cc2"]} for i in range(35)]
    with patch.object(CallCenterService.CallCenterConnectionRepository, "find", return_value=conns), \
         patch.object(CallCenterService.UserRepository, "find_all", return_value=users) as find_all:
        out = CallCenterService.get_users_of_callcenters_from_group_ids(["g1", "g2"])
    find_all.assert_called_once()
    assert find_all.call_args.args[0] == {"groups": {"$in": ["cc1", "cc2"]}}
    assert len(out) == 35
    assert {(o["user_id"], o["group_id"]) for o in out if o["user_id"] == "u34"} == {("u34", "g2")}
    assert {o["callcenter_id"] for o in out if o["group_id"] == "g1"} == {"cc1"}
