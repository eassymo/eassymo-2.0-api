"""Garage car page: detail summary and paged history, with a fixed query budget."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException
from pymongo.errors import PyMongoError

from app.authz import grant_keys as g
from app.repositories import GarageRequestsRepository, GroupCarRepository
from app.routers import GroupCarRouter as router_mod
from app.services import GarageService, authz
from tests.asgi_client import AsgiClient

SHOP, OTHER = "64b7f0f0f0f0f0f0f0f0f0f0", "64b7f0f0f0f0f0f0f0f0f0f1"
NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
_SEQ = iter(range(1, 10**6))


def days_ago(n):
    return NOW - timedelta(days=n)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _oid(days=1):
    return ObjectId(ObjectId.from_datetime(days_ago(days)).binary[:4] + next(_SEQ).to_bytes(8, "big"))


def _car(**over):
    car = {"_id": _oid(30), "group": SHOP, "user": "u1", "active": True, "maker": "Nissan", "model": "Versa",
           "year": "2019", "subModel": None, "engine": None, "licensePlate": None, "vin": None,
           "createdAt": days_ago(30).replace(tzinfo=None), "photos": None, "coverPhotoId": None}
    car.update(over)
    return car


def _req(car, days=1, status="Created", name="Balatas", amount=None, **over):
    part = {"tipoParteDescripcion": name}
    if amount is not None:
        part["amount"] = amount
    doc = {"_id": _oid(days), "vehicleId": str(car["_id"]), "status": status, "isActive": True,
           "createdAt": days_ago(days).replace(tzinfo=None), "part": part}
    doc.update(over)
    return doc


def _offer(req, price=None, status="Created", days=0):
    return {"_id": ObjectId(), "request_id": str(req["_id"]), "status": status, "price": price,
            "createdAt": days_ago(days).replace(tzinfo=None)}


def _order(req, price, status="CONFIRMED", store="Refaccionaria Sol", days=0):
    return {"_id": ObjectId(), "part_request": {"_id": str(req["_id"])}, "status": status,
            "updated_at": days_ago(days).replace(tzinfo=None), "offer": {"price": price}, "offer_group": {"name": store}}


class Data:
    def __init__(self, cars, requests=(), offers=(), orders=(), conflict=None):
        self.cars, self.requests, self.offers, self.orders = list(cars), list(requests), list(offers), list(orders)
        self.conflict = conflict
        self.calls = {"car": 0, "requests": 0, "offers": 0, "orders": 0, "conflict": 0}
        self.vehicle_requests = None  # every request of the car, any shop, removed ones marked; None = self.requests

    def count(self, vehicle_id):
        rows = self.requests if self.vehicle_requests is None else self.vehicle_requests
        return len([r for r in rows if r["vehicleId"] == vehicle_id and "removed" not in r])

    def find_in_group(self, group_id, vehicle_id):
        self.calls["car"] += 1
        return next((c for c in self.cars if str(c["_id"]) == vehicle_id and c["group"] == group_id), None)

    def reqs(self, group_id, ids, *args, **kwargs):
        self.calls["requests"] += 1
        return [r for r in self.requests if r["vehicleId"] in ids]

    def offs(self, ids):
        self.calls["offers"] += 1
        return [o for o in self.offers if o["request_id"] in ids]

    def ords(self, ids):
        self.calls["orders"] += 1
        return [o for o in self.orders if o["part_request"]["_id"] in ids]

    def plate(self, group_id, key, exclude_id):
        self.calls["conflict"] += 1
        return self.conflict


def _patches(data):
    return (patch.object(GroupCarRepository, "find_in_group", side_effect=data.find_in_group),
            patch.object(GroupCarRepository, "find_by_plate_key", side_effect=data.plate),
            patch.object(GarageRequestsRepository, "requests_for_vehicles", side_effect=data.reqs),
            patch.object(GarageRequestsRepository, "offers_for_requests", side_effect=data.offs),
            patch.object(GarageRequestsRepository, "orders_for_requests", side_effect=data.ords),
            patch.object(GarageRequestsRepository, "count_for_vehicle", side_effect=data.count))


def _call(fn, data, car, *args):
    a, b, c, d, e, f = _patches(data)
    with a, b, c, d, e, f:
        return fn(SHOP, str(car["_id"]), *args)


def _detail(data, car):
    return _call(GarageService.detail, data, car)


def _history(data, car, cursor=None):
    return _call(GarageService.history, data, car, cursor)


# ---- detail ----

def test_spent_is_line_total_of_non_canceled_orders():
    car = _car()
    a, b, c, d = (_req(car, days=i, amount=n) for i, n in ((4, 2), (3, None), (2, 5), (1, 3)))
    data = Data([car], [a, b, c, d], orders=[
        _order(a, 100.5, "CONFIRMED"), _order(b, 40, "RECIEVED"),
        _order(c, 999, "CANCELED"), _order(d, 888, "IN_PERSON_CANCELED")])
    for r in (a, b, c, d):
        r["status"] = "Offer_selected"
    summary = _detail(data, car)["summary"]
    assert summary["spent"] == 241.0          # 100.5*2 + 40*1
    assert summary["ordered"] == 2 and summary["total"] == 4


def test_summary_counts_and_first_request():
    car = _car()
    waiting = _req(car, days=10, name="Faros")
    offered = _req(car, days=5, name="Amortiguador")
    transit = _req(car, days=2, name="Alternador", status="Offer_selected")
    data = Data([car], [waiting, offered, transit], [_offer(offered, 50), _offer(offered, 70)],
                [_order(transit, 10, "DISPATCHED")])
    out = _detail(data, car)
    s = out["summary"]
    assert (s["pending"], s["waiting"], s["withOffers"], s["offers"], s["inTransitPart"]) == (3, 1, 1, 2, "Alternador")
    assert s["firstRequestAt"] == iso(days_ago(10)) and s["total"] == 3
    assert out["openParts"] == 2


def test_summary_for_a_car_without_requests():
    car = _car()
    out = _detail(Data([car]), car)
    assert out["summary"] == {"pending": 0, "waiting": 0, "withOffers": 0, "withOffersPart": None, "withOffersRequestId": None, "offers": 0,
                              "inTransitPart": None, "inTransitOrderId": None, "total": 0, "ordered": 0, "spent": 0, "firstRequestAt": None}
    assert out["identityLocked"] is False and out["openParts"] == 0 and out["plateConflictWith"] is None


def test_summary_links_single_with_offers_request_and_latest_in_transit_order():
    car = _car()
    r1 = _req(car, days=4, name="Balatas")
    r2 = _req(car, days=3, name="Disco")
    t_old = _req(car, days=2, name="Alternador", status="Offer_selected")
    t_new = _req(car, days=1, name="Bomba", status="Offer_selected")
    ord_old = _order(t_old, 100, "DISPATCHED")
    ord_new = _order(t_new, 200, "DISPATCHED")
    ord_old["updated_at"] = days_ago(2)
    ord_new["updated_at"] = days_ago(1)

    single = _detail(Data([car], [r1, t_old, t_new], [_offer(r1, 50)], [ord_old, ord_new]), car)
    assert single["summary"]["withOffersRequestId"] == str(r1["_id"])
    assert single["summary"]["inTransitOrderId"] == str(ord_new["_id"])

    multi = _detail(Data([car], [r1, r2], [_offer(r1, 50), _offer(r2, 60)], []), car)
    assert multi["summary"]["withOffers"] == 2
    assert multi["summary"]["withOffersRequestId"] is None


def test_identity_locked_with_one_request():
    car = _car()
    assert _detail(Data([car], [_req(car)]), car)["identityLocked"] is True


def test_identity_lock_counts_other_shops_requests_but_not_removed_ones():
    car = _car()
    other_shop_req = _req(car, creatorGroup=OTHER)
    data = Data([car], requests=[])          # nothing visible to this shop
    data.vehicle_requests = [other_shop_req]
    assert _detail(data, car)["identityLocked"] is True
    removed_only = Data([car], requests=[])
    removed_only.vehicle_requests = [_req(car, removed=True)]
    assert _detail(removed_only, car)["identityLocked"] is False


def test_removed_photos_are_excluded_and_dates_end_in_z():
    live = {"id": "p1", "url": "https://x/1.jpg", "tag": "frente", "takenAt": days_ago(2), "removedAt": None}
    gone = {"id": "p2", "url": "https://x/2.jpg", "tag": "otra", "takenAt": days_ago(2), "removedAt": days_ago(1)}
    car = _car(photos=[live, gone], coverPhotoId="p1", note="hola", hiddenAt=days_ago(1).replace(tzinfo=None))
    out = _detail(Data([car]), car)
    assert [p["id"] for p in out["photos"]] == ["p1"] and out["photos"][0]["takenAt"] == iso(days_ago(2))
    assert out["coverPhotoId"] == "p1"
    assert out["car"]["_id"] == str(car["_id"]) and out["car"]["note"] == "hola"
    assert out["car"]["createdAt"] == iso(days_ago(30)) and out["car"]["hiddenAt"] == iso(days_ago(1))
    assert "photos" not in out["car"] or all(not p.get("removedAt") for p in out["car"]["photos"])


def test_cover_pointing_at_a_removed_photo_is_none():
    gone = {"id": "p2", "url": "https://x/2.jpg", "tag": "otra", "takenAt": days_ago(2), "removedAt": days_ago(1)}
    car = _car(photos=[gone], coverPhotoId="p2")
    out = _detail(Data([car]), car)
    assert out["photos"] == [] and out["coverPhotoId"] is None


def test_plate_conflict_names_the_other_visible_car():
    car = _car(licensePlate="RTX-482-B", plateKey=None, plateConflict=True)
    other = _car(maker="Ford", model="Ranger", year="2021")
    data = Data([car], conflict=other)
    assert _detail(data, car)["plateConflictWith"] == {"vehicleId": str(other["_id"]), "label": "Ford Ranger 2021"}
    assert data.calls["conflict"] == 1
    hidden_keeper = dict(other, active=False)  # the car that kept the plate may be hidden
    data = Data([car], conflict=hidden_keeper)
    assert _detail(data, car)["plateConflictWith"]["vehicleId"] == str(other["_id"])
    keyed = _car(licensePlate="RTX-482-B", plateKey="RTX482B")  # has a plate but no conflict flag: no lookup
    data = Data([keyed], conflict=other)
    assert _detail(data, keyed)["plateConflictWith"] is None and data.calls["conflict"] == 0
    plain = _car()
    data = Data([plain])
    assert _detail(data, plain)["plateConflictWith"] is None and data.calls["conflict"] == 0


def test_other_shops_car_is_404():
    car = _car(group=OTHER)
    for fn in (GarageService.detail, GarageService.history):
        a, b, c, d, e, f = _patches(Data([car]))
        with a, b, c, d, e, f, pytest.raises(HTTPException) as exc:
            fn(SHOP, str(car["_id"]))
        assert exc.value.status_code == 404
    a, b, c, d, e, f = _patches(Data([car]))
    with a, b, c, d, e, f, pytest.raises(HTTPException) as exc:
        GarageService.detail(SHOP, "not-an-id")
    assert exc.value.status_code == 404


def test_every_car_datetime_ends_in_z():
    car = _car(deletedAt=days_ago(3).replace(tzinfo=None), updatedAt=days_ago(2).replace(tzinfo=None))
    out = _detail(Data([car]), car)["car"]
    assert out["deletedAt"] == iso(days_ago(3)) and out["updatedAt"] == iso(days_ago(2))


def test_detail_query_budget_is_fixed():
    car = _car(licensePlate="RTX-482-B", plateKey="RTX482B")
    small = Data([car], [_req(car)])
    _detail(small, car)
    big_car = _car(licensePlate="RTX-482-B", plateKey="RTX482B")
    reqs = [_req(big_car, days=i + 1) for i in range(40)]
    big = Data([big_car], reqs, [_offer(r, 5) for r in reqs], [_order(reqs[0], 3)])
    _detail(big, big_car)
    assert small.calls == big.calls and sum(big.calls.values()) <= 5


# ---- history ----

def test_history_pages_of_20_newest_first():
    car = _car()
    reqs = [_req(car, days=i + 1, name=f"P{i}") for i in range(25)]
    data = Data([car], reqs)
    first = _history(data, car)
    assert [i["part"] for i in first["items"]] == [f"P{i}" for i in range(20)]
    assert first["nextCursor"] == "20" and first["total"] == 25
    second = _history(data, car, first["nextCursor"])
    assert [i["part"] for i in second["items"]] == [f"P{i}" for i in range(20, 25)]
    assert second["nextCursor"] is None


def test_history_item_shape_offers_and_lowest_price():
    car = _car()
    req = _req(car, days=2, name="Faros", amount=2, subscribedSellers=["a", "b", "c"])
    offers = [_offer(req, 300), _offer(req, 250.5), _offer(req, 10, status="Pending_Changes"), _offer(req, None)]
    item = _history(Data([car], [req], offers), car)["items"][0]
    assert item == {"requestId": str(req["_id"]), "part": "Faros", "quantity": 2, "createdAt": iso(days_ago(2)),
                    "state": "has_offers", "offersCount": 3, "lowestPrice": 250.5, "order": None, "notifiedStores": 3}


def test_history_defaults_for_missing_quantity_and_sellers():
    car = _car()
    item = _history(Data([car], [_req(car)]), car)["items"][0]
    assert item["quantity"] == 1 and item["notifiedStores"] == 0 and item["offersCount"] == 0
    assert item["lowestPrice"] is None and item["state"] == "waiting"


def test_history_order_price_is_line_total():
    car = _car()
    req = _req(car, status="Offer_selected", amount=3)
    ord_doc = _order(req, 120.25, "DISPATCHED", store="Autopartes Norte")
    item = _history(Data([car], [req], orders=[ord_doc]), car)["items"][0]
    assert item["state"] == "ordered"
    assert item["order"] == {"orderId": str(ord_doc["_id"]), "store": "Autopartes Norte", "price": 360.75, "status": "DISPATCHED"}


def test_history_canceled_order_shows_canceled_state():
    car = _car()
    req = _req(car, status="Offer_selected")
    item = _history(Data([car], [req], orders=[_order(req, 80, "CANCELED")]), car)["items"][0]
    assert item["state"] == "canceled" and item["order"]["status"] == "CANCELED"


def test_history_delivered_and_reopened_part():
    car = _car()
    done = _req(car, days=3, status="Offer_selected")
    reopened = _req(car, days=2, status="Created")
    data = Data([car], [done, reopened], orders=[_order(done, 10, "RECIEVED"), _order(reopened, 5, "CANCELED")])
    items = {i["requestId"]: i for i in _history(data, car)["items"]}
    assert items[str(done["_id"])]["state"] == "delivered" and items[str(done["_id"])]["order"]["price"] == 10
    assert items[str(reopened["_id"])]["state"] == "waiting" and items[str(reopened["_id"])]["order"] is None


def test_history_query_budget_is_fixed():
    car = _car()
    one = Data([car], [_req(car)])
    _history(one, car)
    car2 = _car()
    reqs = [_req(car2, days=i + 1) for i in range(30)]
    many = Data([car2], reqs, [_offer(r, 5) for r in reqs])
    _history(many, car2)
    assert one.calls == many.calls and many.calls["car"] == 1 and sum(many.calls.values()) <= 4


def test_database_errors_are_generic_500s():
    car = _car()
    for fn, code in ((GarageService.detail, "garage_detail_failed"), (GarageService.history, "garage_history_failed")):
        with patch.object(GroupCarRepository, "find_in_group", side_effect=PyMongoError("mongodb://u:secret@h")):
            with pytest.raises(HTTPException) as exc:
                fn(SHOP, str(car["_id"]))
        assert exc.value.status_code == 500 and exc.value.detail == {"code": code}


# ---- routes ----

@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router_mod.groupCarRouter)
    grants = {g.REQUESTS_VIEW}
    car = _car()
    other = _car(group=OTHER)
    data = Data([car, other], [_req(car)])
    a, b, c, d, e, f = _patches(data)
    with patch.object(authz, "caller_uid", return_value="uid-1"), \
         patch.object(authz, "selected_group", return_value=SHOP), \
         patch.object(authz, "effective_grants", side_effect=lambda *x, **k: frozenset(grants)), a, b, c, d, e, f:
        yield AsgiClient(app), grants, car, other


def test_routes_return_wrapped_bodies(client):
    c, _, car, _ = client
    res = c.request("GET", f"/groupVehicle/{car['_id']}/detail")
    assert res.status_code == 200 and res.json()["body"]["car"]["_id"] == str(car["_id"])
    res = c.request("GET", f"/groupVehicle/{car['_id']}/history")
    assert res.status_code == 200 and len(res.json()["body"]["items"]) == 1


def test_routes_other_shop_404_and_grant_403(client):
    c, grants, car, other = client
    for path in ("detail", "history"):
        assert c.request("GET", f"/groupVehicle/{other['_id']}/{path}").status_code == 404
    grants.clear()
    for path in ("detail", "history"):
        assert c.request("GET", f"/groupVehicle/{car['_id']}/{path}").status_code == 403
