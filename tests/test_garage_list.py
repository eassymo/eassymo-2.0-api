"""Garage list: states, sections, search, stale count, paging and a fixed query budget."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from bson import ObjectId
from fastapi import FastAPI

from app.authz import grant_keys as g
from app.repositories import GarageRequestsRepository, GroupCarRepository
from app.routers import GroupCarRouter as router_mod
from app.services import GarageService, authz
from tests.asgi_client import AsgiClient

SHOP, OTHER = "64b7f0f0f0f0f0f0f0f0f0f0", "64b7f0f0f0f0f0f0f0f0f0f1"
NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)


def days_ago(n):
    return NOW - timedelta(days=n)


_SEQ = iter(range(1, 10**6))


def _oid(days):
    """Unique ObjectId whose embedded time is `days` ago."""
    return ObjectId(ObjectId.from_datetime(days_ago(days)).binary[:4] + next(_SEQ).to_bytes(8, "big"))


def _car(days=1, **over):
    car = {"_id": _oid(days), "group": SHOP, "user": "u1", "active": True,
           "maker": "Nissan", "model": "Versa", "year": "2019", "subModel": None, "engine": None,
           "licensePlate": None, "vin": None, "photos": None, "coverPhotoId": None}
    car.update(over)
    return car


def _req(car, days=1, status="Created", name="Balatas", **over):
    doc = {"_id": ObjectId(), "vehicleId": str(car["_id"]), "status": status, "isActive": True,
           "createdAt": days_ago(days).replace(tzinfo=None), "part": {"tipoParteDescripcion": name}}
    doc.update(over)
    return doc


def _offer(req, days=0, status="Created"):
    return {"_id": ObjectId(), "request_id": str(req["_id"]), "status": status,
            "createdAt": days_ago(days).replace(tzinfo=None)}


def _order(req, status="CONFIRMED", days=0):
    return {"_id": ObjectId(), "part_request": {"_id": str(req["_id"])}, "status": status,
            "updated_at": days_ago(days).replace(tzinfo=None)}


class Data:
    def __init__(self, cars, requests=(), offers=(), orders=()):
        self.cars, self.requests, self.offers, self.orders = list(cars), list(requests), list(offers), list(orders)
        self.calls = {"cars": 0, "stats": 0, "requests": 0, "offers": 0, "orders": 0}

    def find_for_garage(self, group_id, include_hidden):
        self.calls["cars"] += 1
        return [c for c in self.cars if c["group"] == group_id and (include_hidden or c["active"])]

    def stats(self, ids):
        self.calls["stats"] += 1
        out = {}
        for r in self.requests:
            if r["vehicleId"] in ids:
                row = out.setdefault(r["vehicleId"], {"count": 0, "lastCreatedAt": None, "lastId": r["_id"]})
                row["count"] += 1
                if row["lastCreatedAt"] is None or r["createdAt"] > row["lastCreatedAt"]:
                    row["lastCreatedAt"] = r["createdAt"]
        return out

    def reqs(self, group_id, ids):
        self.calls["requests"] += 1
        return [r for r in self.requests if r["vehicleId"] in ids and "removed" not in r]

    def offs(self, ids):
        self.calls["offers"] += 1
        return [o for o in self.offers if o["request_id"] in ids]

    def ords(self, ids):
        self.calls["orders"] += 1
        return [o for o in self.orders if o["part_request"]["_id"] in ids]


def _list(data, q=None, cursor=None):
    with patch.object(GroupCarRepository, "find_for_garage", side_effect=data.find_for_garage), \
         patch.object(GarageRequestsRepository, "stats_by_vehicle", side_effect=data.stats), \
         patch.object(GarageRequestsRepository, "requests_for_vehicles", side_effect=data.reqs), \
         patch.object(GarageRequestsRepository, "offers_for_requests", side_effect=data.offs), \
         patch.object(GarageRequestsRepository, "orders_for_requests", side_effect=data.ords):
        return GarageService.list(SHOP, q, cursor, now=NOW)


def _ids(result):
    return [i["_id"] for i in result["items"]]


# ---- state helpers ----

def test_part_state_mapping():
    created = {"status": "Created", "isActive": True}
    visible, draft = {"status": "Created"}, {"status": "Pending_Changes"}
    assert GarageService.part_state(created, [], None) == "waiting"
    assert GarageService.part_state(created, [draft], None) == "waiting"
    assert GarageService.part_state(created, [visible], None) == "has_offers"
    selected = {"status": "Offer_selected", "isActive": True}
    assert GarageService.part_state(selected, [], {"status": "CONFIRMED"}) == "ordered"
    assert GarageService.part_state(selected, [], {"status": "RECIEVED"}) == "delivered"
    assert GarageService.part_state(selected, [], {"status": "IN_PERSON_COMPLETED"}) == "delivered"
    assert GarageService.part_state(selected, [], {"status": "CANCELED"}) == "canceled"
    assert GarageService.part_state({"status": "No_Inventory"}, [], None) == "closed"
    assert GarageService.part_state({"status": "Rejected"}, [], None) == "closed"
    assert GarageService.part_state({"status": "Created", "isActive": False}, [visible], None) == "closed"


def test_is_pending():
    assert GarageService.is_pending("waiting", None)
    assert GarageService.is_pending("has_offers", None)
    assert GarageService.is_pending("ordered", {"status": "DISPATCHED"})
    assert not GarageService.is_pending("ordered", {"status": "RECIEVED"})
    assert not GarageService.is_pending("ordered", {"status": "IN_PERSON_CANCELED"})
    for state in ("delivered", "canceled", "closed"):
        assert not GarageService.is_pending(state, None)


# ---- list behaviour ----

def test_pending_cars_first_then_each_section_by_last_activity():
    pend_old, pend_new = _car(), _car()
    idle_old, idle_new = _car(), _car()
    data = Data([idle_old, pend_old, idle_new, pend_new], [
        _req(pend_old, days=5), _req(pend_new, days=2),
        _req(idle_old, days=40, status="No_Inventory"), _req(idle_new, days=10, status="Rejected"),
    ])
    result = _list(data)
    assert _ids(result) == [str(pend_new["_id"]), str(pend_old["_id"]), str(idle_new["_id"]), str(idle_old["_id"])]
    assert [i["section"] for i in result["items"]] == ["pending", "pending", "idle", "idle"]


def test_item_shape_and_pending_summary():
    car = _car(maker="Ford", model="Ranger", year="2021", subModel="XLT", engine="3.2",
               licensePlate="RTX-482-B", vin="3FA6P0H79ER123456")
    waiting = _req(car, days=3, name="Faros")
    offered = _req(car, days=2, name="Amortiguador")
    ordered = _req(car, days=1, name="Alternador", status="Offer_selected")
    delivered = _req(car, days=9, name="Balatas", status="Offer_selected")
    data = Data([car], [waiting, offered, ordered, delivered],
                [_offer(offered, days=1)], [_order(ordered, "DISPATCHED", days=0), _order(delivered, "RECIEVED", days=8)])
    item = _list(data)["items"][0]
    assert set(item) == {"_id", "maker", "model", "year", "subModel", "engine", "licensePlate", "vinTail", "coverUrl",
                         "hidden", "pending", "lastDone", "lastActivityAt", "section", "stale"}
    assert item["vinTail"] == "123456" and item["licensePlate"] == "RTX-482-B" and item["hidden"] is False
    assert item["pending"] == {"waiting": 1, "withOffers": 1, "offers": 1, "inTransit": 1, "inTransitPart": "Alternador"}
    assert item["lastDone"] == {"part": "Balatas", "state": "delivered"}
    assert item["lastActivityAt"] == iso(days_ago(0))
    assert item["section"] == "pending"


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def test_datetimes_end_with_z():
    car = _car()
    result = _list(Data([car], [_req(car, days=3)]))
    assert result["items"][0]["lastActivityAt"].endswith("Z")
    assert result["staleSince"].endswith("Z")
    assert result["staleSince"] == iso(days_ago(180))


def test_cover_url_is_the_visible_cover_photo_only():
    visible = {"id": "p1", "url": "https://x/p1.jpg", "removedAt": None}
    removed = {"id": "p2", "url": "https://x/p2.jpg", "removedAt": days_ago(1)}
    a = _car(photos=[visible, removed], coverPhotoId="p1")
    b = _car(photos=[visible, removed], coverPhotoId="p2")
    c = _car(photos=[visible], coverPhotoId=None)
    d = _car(photos=None, coverPhotoId="gone")
    urls = {i["_id"]: i["coverUrl"] for i in _list(Data([a, b, c, d]))["items"]}
    assert urls == {str(a["_id"]): "https://x/p1.jpg", str(b["_id"]): None, str(c["_id"]): None, str(d["_id"]): None}


def test_canceled_order_with_part_back_to_waiting_is_pending_again():
    car = _car()
    req = _req(car, status="Created")
    item = _list(Data([car], [req], orders=[_order(req, "CANCELED")]))["items"][0]
    assert item["pending"]["waiting"] == 1 and item["section"] == "pending"


def test_search_by_plate_ignores_case_dashes_and_spaces():
    hit = _car(licensePlate="RTX-482-B")
    miss = _car(licensePlate="ABC-111-Z")
    assert _ids(_list(Data([hit, miss]), q="rtx 482")) == [str(hit["_id"])]
    assert _ids(_list(Data([hit, miss]), q="rtx-482-b")) == [str(hit["_id"])]


def test_search_by_vin_and_by_model_word():
    by_vin = _car(vin="3FA6P0H79ER123456", model="Kicks")
    versa = _car(model="Versa")
    march = _car(model="March")
    assert _ids(_list(Data([by_vin, versa, march]), q="3fa6p0h7")) == [str(by_vin["_id"])]
    assert _ids(_list(Data([by_vin, versa, march]), q="versa")) == [str(versa["_id"])]
    assert _ids(_list(Data([versa, march]), q="nissan march")) == [str(march["_id"])]


def test_hidden_cars_only_with_q_and_flagged():
    shown = _car(licensePlate="AAA-111-A")
    hidden = _car(licensePlate="AAA-222-B", active=False)
    hidden_req = _req(hidden, days=1)
    data = Data([shown, hidden], [hidden_req])
    assert _ids(_list(data)) == [str(shown["_id"])]
    found = _list(data, q="aaa")["items"]
    flags = {i["_id"]: (i["hidden"], i["section"]) for i in found}
    assert flags[str(hidden["_id"])] == (True, "idle")
    assert flags[str(shown["_id"])][0] is False


def test_hidden_car_never_counts_as_stale_and_stale_counts_visible_cars_without_recent_request():
    recent = _car(days=400)
    recent_req = _req(recent, days=10)
    old = _car(days=400)
    old_req = _req(old, days=200)
    never = _car(days=300)           # no requests, added long ago
    new_empty = _car(days=2)         # no requests, just added: not stale
    hidden_old = _car(days=400, active=False)
    data = Data([recent, old, never, new_empty, hidden_old], [recent_req, old_req])
    assert _list(data)["staleCount"] == 2
    assert _list(Data([hidden_old]))["staleCount"] == 0


def test_stale_comes_from_the_loaded_non_removed_requests_not_a_second_query():
    removed_recent = _car(days=400)
    removed_req = _req(removed_recent, days=10, removed=True)   # only recent request was removed
    live = _car(days=400)
    live_req = _req(live, days=10)
    data = Data([removed_recent, live], [removed_req, live_req])
    result = _list(data)
    flags = {i["_id"]: i["stale"] for i in result["items"]}
    assert flags == {str(removed_recent["_id"]): True, str(live["_id"]): False}
    assert result["staleCount"] == 1
    assert data.calls["stats"] == 0


def test_pages_of_30_with_cursor():
    cars = [_car(days=1 + i % 50) for i in range(65)]
    data = Data(cars, [_req(c, days=1 + i) for i, c in enumerate(cars)])
    first = _list(data)
    assert len(first["items"]) == 30 and first["nextCursor"]
    second = _list(data, cursor=first["nextCursor"])
    assert len(second["items"]) == 30 and second["nextCursor"]
    third = _list(data, cursor=second["nextCursor"])
    assert len(third["items"]) == 5 and third["nextCursor"] is None
    seen = _ids(first) + _ids(second) + _ids(third)
    assert len(set(seen)) == 65


def test_bad_cursor_starts_at_the_top():
    car = _car()
    assert len(_list(Data([car]), cursor="nope")["items"]) == 1


def test_fixed_query_budget_for_30_cars():
    cars = [_car(days=3) for _ in range(30)]
    requests = [_req(c, days=2) for c in cars for _ in range(3)]
    offers = [_offer(r) for r in requests]
    orders = [_order(r) for r in requests[:10]]
    data = Data(cars, requests, offers, orders)
    _list(data)
    assert data.calls == {"cars": 1, "stats": 0, "requests": 1, "offers": 1, "orders": 1}
    assert sum(data.calls.values()) <= 4
    empty = Data([])
    _list(empty)
    assert sum(empty.calls.values()) <= 4


# ---- route ----

@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router_mod.groupCarRouter)
    grants = {g.REQUESTS_VIEW}
    car = _car(licensePlate="RTX-482-B")
    other_car = _car(licensePlate="RTX-999-Z", group=OTHER)
    data = Data([car, other_car])
    with patch.object(authz, "caller_uid", return_value="uid-1"), \
         patch.object(authz, "selected_group", return_value=SHOP), \
         patch.object(authz, "effective_grants", side_effect=lambda *a, **k: frozenset(grants)), \
         patch.object(GroupCarRepository, "find_for_garage", side_effect=data.find_for_garage), \
         patch.object(GarageRequestsRepository, "stats_by_vehicle", side_effect=data.stats), \
         patch.object(GarageRequestsRepository, "requests_for_vehicles", side_effect=data.reqs), \
         patch.object(GarageRequestsRepository, "offers_for_requests", side_effect=data.offs), \
         patch.object(GarageRequestsRepository, "orders_for_requests", side_effect=data.ords):
        yield AsgiClient(app), grants, car


def test_route_returns_wrapped_body_before_the_id_route(client):
    c, _, car = client
    res = c.request("GET", "/groupVehicle/garage")
    assert res.status_code == 200
    body = res.json()["body"]
    assert [i["_id"] for i in body["items"]] == [str(car["_id"])]  # only this shop's car
    assert set(body) == {"items", "nextCursor", "staleCount", "staleSince"}
    res = c.request("GET", "/groupVehicle/garage?q=rtx%20482")
    assert len(res.json()["body"]["items"]) == 1


def test_route_requires_requests_view(client):
    c, grants, _ = client
    grants.clear()
    assert c.request("GET", "/groupVehicle/garage").status_code == 403


def test_pending_offers_counts_open_offers_across_parts_with_offers():
    car = _car()
    one_part = _req(car, days=2, name="Faros")
    other = _req(car, days=1, name="Balatas")
    waiting = _req(car, days=1, name="Filtro")
    offers = [_offer(one_part), _offer(one_part), _offer(one_part), _offer(other),
              _offer(one_part, status="Pending_Changes"), _offer(waiting, status="Pending_Changes")]
    pending = _list(Data([car], [one_part, other, waiting], offers))["items"][0]["pending"]
    assert pending["withOffers"] == 2 and pending["offers"] == 4 and pending["waiting"] == 1


def test_one_part_with_three_offers():
    car = _car()
    req = _req(car)
    pending = _list(Data([car], [req], [_offer(req), _offer(req), _offer(req)]))["items"][0]["pending"]
    assert pending["withOffers"] == 1 and pending["offers"] == 3


def test_pending_approval_counts_with_commissioner_only():
    car = _car()
    plain = _req(car, name="A")
    commissioned = _req(car, name="B", commissioner_group="64b7f0f0f0f0f0f0f0f0f0aa")
    via_call_center = _req(car, name="C")
    cc_offer = dict(_offer(via_call_center, status="Pending_Approval"), call_center_that_posted_offer={"_id": "cc1"})
    offers = [_offer(plain, status="Pending_Approval"),
              _offer(commissioned, status="Pending_Approval"), _offer(commissioned),
              cc_offer]
    pending = _list(Data([car], [plain, commissioned, via_call_center], offers))["items"][0]["pending"]
    assert pending["waiting"] == 2          # plain and unapproved call-center Pending_Approval stay hidden from buyer
    assert pending["withOffers"] == 1 and pending["offers"] == 2


def test_part_state_pending_approval_rules():
    po = {"status": "Pending_Approval"}
    assert GarageService.part_state({"status": "Created"}, [po], None) == "waiting"
    assert GarageService.part_state({"status": "Created", "commissioner_group": "g1"}, [po], None) == "has_offers"
    assert GarageService.part_state({"status": "Created"}, [dict(po, call_center_that_posted_offer={"_id": "x"})], None) == "waiting"


def test_database_error_is_a_generic_500_without_the_driver_text():
    from fastapi import HTTPException
    from pymongo.errors import PyMongoError
    with patch.object(GroupCarRepository, "find_for_garage", side_effect=PyMongoError("mongodb://user:secret@host")):
        with pytest.raises(HTTPException) as exc:
            GarageService.list(SHOP)
    assert exc.value.status_code == 500 and "secret" not in str(exc.value.detail)
    assert exc.value.detail == {"code": "garage_list_failed"}


def test_stale_flag_matches_stale_count():
    stale = _car(days=400)
    stale_req = _req(stale, days=200)
    recent = _car(days=400)
    recent_req = _req(recent, days=10)
    never = _car(days=300)
    new_empty = _car(days=2)
    hidden = _car(days=400, active=False)
    result = _list(Data([stale, recent, never, new_empty], [stale_req, recent_req]))
    flags = {i["_id"]: i["stale"] for i in result["items"]}
    assert flags == {str(stale["_id"]): True, str(recent["_id"]): False, str(never["_id"]): True, str(new_empty["_id"]): False}
    assert sum(flags.values()) == result["staleCount"]
    found = _list(Data([hidden]), q=hidden["maker"])["items"][0]
    assert found["hidden"] is True and found["stale"] is False
