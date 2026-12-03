"""Existing /groupVehicle routes: grants, shop scoping and the single request aggregate."""
from unittest.mock import patch

import pytest
from bson import ObjectId
from fastapi import FastAPI

from app.authz import grant_keys as g
from app.routers import GroupCarRouter as router_mod
from app.services import GroupCarService, authz
from tests.asgi_client import AsgiClient

SHOP, OTHER = "64b7f0f0f0f0f0f0f0f0f0f0", "64b7f0f0f0f0f0f0f0f0f0f1"


def _car(group=SHOP, **over):
    car = {"_id": ObjectId(), "group": group, "user": "u1", "active": True, "maker": "Nissan",
           "model": "Versa", "year": "2019", "subModel": None, "engine": None, "licensePlate": None}
    car.update(over)
    return car


class Env:
    def __init__(self, cars):
        self.grants = {g.REQUESTS_VIEW, g.REQUESTS_CREATE, g.STORE_MANAGE_VEHICLES}
        self.cars = cars
        self.inserted, self.events, self.removed, self.saved = [], [], [], []
        self.participants = set()  # (vehicle id, shop id) pairs that take part in a live request
        self.client = AsgiClient(self._app())

    def _app(self):
        app = FastAPI()
        app.include_router(router_mod.groupCarRouter)
        return app


@pytest.fixture
def env():
    e = Env([_car(), _car(), _car()])
    repo = GroupCarService.GroupCarRepository
    with patch.object(authz, "caller_uid", return_value="uid-1"), \
         patch.object(authz, "selected_group", return_value=SHOP), \
         patch.object(authz, "effective_grants", side_effect=lambda *a, **k: frozenset(e.grants)), \
         patch.object(repo, "find_by_group", side_effect=lambda gid: [c for c in e.cars if c["group"] == gid]), \
         patch.object(repo, "find_in_group",
                      side_effect=lambda gid, vid: next((c for c in e.cars if c["group"] == gid and str(c["_id"]) == vid), None)), \
         patch.object(repo, "find_by_plate_key", return_value=None), \
         patch.object(repo, "insert", side_effect=lambda doc: e.inserted.append(doc) or type("R", (), {"inserted_id": ObjectId()})), \
         patch.object(repo, "find_many_in_group",
                      side_effect=lambda gid, ids: [c for c in e.cars if c["group"] == gid and str(c["_id"]) in ids]), \
         patch.object(repo, "hide_many", side_effect=lambda ids, by, at: e.removed.extend(ids) or len(ids)), \
         patch.object(GroupCarService.GroupCarEventsRepository, "record", side_effect=lambda *a: e.events.append(a)), \
         patch.object(repo, "edit", side_effect=lambda i, payload: e.saved.append(payload)), \
         patch.object(GroupCarService.GarageRequestsRepository, "count_for_vehicle", return_value=0), \
         patch.object(GroupCarService.GarageRequestsRepository, "sync_vehicle_snapshot"), \
         patch.object(repo, "find_any",
                      side_effect=lambda vid: next((c for c in e.cars if str(c["_id"]) == vid), None)), \
         patch.object(GroupCarService.GarageRequestsRepository, "shop_participates",
                      side_effect=lambda vid, gid: (vid, gid) in e.participants), \
         patch.object(GroupCarService.GarageRequestsRepository, "stats_by_vehicle", return_value={}) as stats:
        e.stats = stats
        yield e


def test_no_user_is_401():
    e = Env([])
    with patch.object(authz, "selected_group", return_value=SHOP):
        assert e.client.get("/groupVehicle").status_code == 401


ALL = {g.REQUESTS_VIEW, g.REQUESTS_CREATE, g.STORE_MANAGE_VEHICLES}
CAR_BODY = {"year": "2019", "maker": "A", "model": "B", "group": "x", "user": "y", "subModel": None}


@pytest.mark.parametrize("method,path,grants,body", [
    ("GET", "/groupVehicle", set(), None),
    ("GET", "/groupVehicle/abc", set(), None),
    ("POST", "/groupVehicle", {g.REQUESTS_VIEW}, CAR_BODY),
    ("PUT", "/groupVehicle/abc", {g.REQUESTS_VIEW}, CAR_BODY),
    ("DELETE", "/groupVehicle/abc", {g.REQUESTS_VIEW, g.REQUESTS_CREATE}, None),
])
def test_missing_grant_is_403(env, method, path, grants, body):
    env.grants = set(grants)
    assert env.client.request(method, path, json=body).status_code == 403


def test_list_for_another_shop_is_403(env):
    assert env.client.get(f"/groupVehicle?group_id={OTHER}").status_code == 403


def test_list_makes_one_requests_aggregate_for_three_cars(env):
    r = env.client.get(f"/groupVehicle?group_id={SHOP}")
    assert r.status_code == 200 and len(r.json()["body"]) == 3
    assert env.stats.call_count == 1 and len(env.stats.call_args[0][0]) == 3


def test_get_car_of_another_shop_is_404(env):
    other = _car(group=OTHER)
    env.cars.append(other)
    assert env.client.get(f"/groupVehicle/{other['_id']}").status_code == 404
    assert env.client.get(f"/groupVehicle/{env.cars[0]['_id']}").status_code == 200


def test_delete_other_shop_is_404_and_own_is_hidden(env):
    other = _car(group=OTHER)
    env.cars.append(other)
    assert env.client.request("DELETE", f"/groupVehicle/{other['_id']}").status_code == 404
    assert env.removed == []
    assert env.client.request("DELETE", f"/groupVehicle/{env.cars[0]['_id']}").status_code == 200
    assert env.removed == [env.cars[0]["_id"]]


def test_post_forces_group_and_user_sets_keys_and_records_created(env):
    body = {"year": "2019", "maker": "Kia", "model": "Rio", "group": OTHER, "user": "intruder", "subModel": None,
            "licensePlate": "abc-123", "vin": "1hgcm82633a004352"}
    r = env.client.post("/groupVehicle", json=body)
    assert r.status_code == 200
    doc = env.inserted[0]
    assert doc["group"] == SHOP and doc["user"] == "uid-1" and doc["active"] is True
    assert doc["plateKey"] == "ABC123" and doc["vinKey"] == "1HGCM82633A004352"
    assert env.events[0][1:4] == (SHOP, "uid-1", "created")


def test_post_with_a_plate_used_in_the_shop_is_409_plate_taken(env):
    owner = _car(maker="Ford", model="Ka", year="2015")
    body = {"year": "2019", "maker": "Kia", "model": "Rio", "group": SHOP, "user": "u", "subModel": None, "licensePlate": "ABC123"}
    with patch.object(GroupCarService.GroupCarRepository, "find_by_plate_key", return_value=owner):
        r = env.client.post("/groupVehicle", json=body)
    assert r.status_code == 409
    assert r.json()["detail"] == {"code": "plate_taken", "vehicleId": str(owner["_id"]), "label": "Ford Ka 2015"}
    assert env.inserted == []


def _put_body(car, **over):
    body = {"year": car["year"], "maker": car["maker"], "model": car["model"], "group": OTHER, "user": "y",
            "subModel": None, "engine": None, "licensePlate": car.get("licensePlate"), "vin": car.get("vin"),
            "serviceOrder": car.get("serviceOrder"), "active": False, "_id": "zzz"}
    body.update(over)
    return body


def test_put_applies_only_editable_fields_through_patch(env):
    car = env.cars[0]
    body = _put_body(car, licensePlate="abc-123", serviceOrder="OS-9")
    r = env.client.request("PUT", f"/groupVehicle/{car['_id']}", json=body)
    assert r.status_code == 200
    assert len(env.saved) == 1
    saved = env.saved[0]
    assert saved["licensePlate"] == "abc-123" and saved["plateKey"] == "ABC123" and saved["serviceOrder"] == "OS-9"
    assert not {"group", "user", "active", "_id"} & set(saved)


def test_put_with_stored_malformed_plate_and_vin_unchanged_saves_the_service_order(env):
    car = _car(licensePlate="AB1", vin="123", serviceOrder=None)
    env.cars.append(car)
    body = _put_body(car, serviceOrder="OS-42")
    r = env.client.request("PUT", f"/groupVehicle/{car['_id']}", json=body)
    assert r.status_code == 200
    assert env.saved and env.saved[0]["serviceOrder"] == "OS-42"
    assert not {"licensePlate", "plateKey", "vin", "vinKey"} & set(env.saved[0])


def test_put_changing_a_malformed_plate_to_another_malformed_one_is_still_422(env):
    car = _car(licensePlate="AB1")
    env.cars.append(car)
    r = env.client.request("PUT", f"/groupVehicle/{car['_id']}", json=_put_body(car, licensePlate="AB2"))
    assert r.status_code == 422 and r.json()["detail"] == {"code": "plate_invalid"}
    assert env.saved == []


def test_put_on_a_car_of_another_shop_is_404(env):
    other = _car(group=OTHER)
    env.cars.append(other)
    r = env.client.request("PUT", f"/groupVehicle/{other['_id']}", json=_put_body(other, serviceOrder="X"))
    assert r.status_code == 404
    assert env.saved == []


def test_post_duplicate_key_without_a_plate_key_is_not_reported_as_plate_taken(env):
    from pymongo.errors import DuplicateKeyError
    body = {"year": "2019", "maker": "Kia", "model": "Rio", "group": SHOP, "user": "u", "subModel": None, "licensePlate": "AB1"}
    with patch.object(GroupCarService.GroupCarRepository, "insert", side_effect=DuplicateKeyError("dup")):
        r = env.client.post("/groupVehicle", json=body)
    assert r.status_code == 500 and "plate_taken" not in r.text


# ---- sellers keep working on /groupVehicle (ruling R17) ----

SELLER_GRANTS = [g.POS_CREATE, g.OFFERS_CREATE]
MARKETPLACE_KEYS = {"_id", "maker", "model", "year", "subModel", "engine", "vin", "group", "user", "createdAt"}


def _rich_car(group=OTHER, **over):
    return _car(group=group, licensePlate="ABC-123", plateKey="ABC123", vin="1HGCM82633A004352",
                vinKey="1HGCM82633A004352", serviceOrder="OS-1", note="private", engine="1.6",
                photos=[{"id": "p1", "url": "https://x/y.jpg", "tag": "frente"}], coverPhotoId="p1",
                hiddenAt=None, plateConflict=True, createdAt="2026-01-01 10:00:00", **over)


@pytest.mark.parametrize("grant", [g.REQUESTS_VIEW, g.REQUESTS_CREATE, g.STORE_MANAGE_VEHICLES, g.POS_CREATE, g.OFFERS_CREATE])
def test_own_shop_list_and_get_accept_any_of_the_five_grants(env, grant):
    env.grants = {grant}
    assert env.client.get(f"/groupVehicle?group_id={SHOP}").status_code == 200
    assert env.client.get(f"/groupVehicle/{env.cars[0]['_id']}").status_code == 200
    assert env.client.get(f"/groupVehicle?group_id={OTHER}").status_code == 403


@pytest.mark.parametrize("grant", [g.REQUESTS_CREATE, g.STORE_MANAGE_VEHICLES, g.POS_CREATE, g.OFFERS_CREATE])
def test_post_accepts_seller_grants_and_still_forces_the_group(env, grant):
    env.grants = {grant}
    body = {"year": "2019", "maker": "Kia", "model": "Rio", "group": OTHER, "user": "x", "subModel": None}
    assert env.client.post("/groupVehicle", json=body).status_code == 200
    assert env.inserted[0]["group"] == SHOP


def test_seller_of_a_request_reads_only_the_marketplace_fields_of_the_buyers_car(env):
    env.grants = set(SELLER_GRANTS)
    car = _rich_car()
    env.cars.append(car)
    env.participants.add((str(car["_id"]), SHOP))
    r = env.client.get(f"/groupVehicle/{car['_id']}")
    assert r.status_code == 200
    body = r.json()["body"]
    assert set(body) == MARKETPLACE_KEYS
    assert body["_id"] == str(car["_id"]) and body["maker"] == "Nissan" and body["vin"] == "1HGCM82633A004352"


def test_shop_with_no_part_in_the_car_gets_404(env):
    env.grants = set(SELLER_GRANTS)
    car = _rich_car()
    env.cars.append(car)
    assert env.client.get(f"/groupVehicle/{car['_id']}").status_code == 404
    assert env.client.get(f"/groupVehicle/{ObjectId()}").status_code == 404
    assert env.client.get("/groupVehicle/not-an-id").status_code == 404


def test_own_car_is_still_answered_in_full(env):
    env.grants = set(SELLER_GRANTS)
    car = _rich_car(group=SHOP)
    env.cars.append(car)
    body = env.client.get(f"/groupVehicle/{car['_id']}").json()["body"]
    assert body["licensePlate"] == "ABC-123" and body["note"] == "private" and body["photos"]


# ---- POST keeps only the fields a new car may carry ----

def test_post_drops_fields_a_client_must_not_set(env):
    body = {"year": "2019", "maker": "Kia", "model": "Rio", "group": SHOP, "user": "u", "subModel": None,
            "serviceOrder": "OS-1", "note": "  hola  ", "coverPhotoId": "evil", "plateConflict": True,
            "photos": [{"id": "p", "url": "https://evil/x.jpg", "tag": "frente"}], "hiddenAt": "2020-01-01T00:00:00",
            "updatedBy": "someone", "updatedAt": "2020-01-01T00:00:00", "plateKey": "ZZZZZ", "vinKey": "ZZ"}
    assert env.client.post("/groupVehicle", json=body).status_code == 200
    doc = env.inserted[0]
    assert not {"photos", "coverPhotoId", "plateConflict", "updatedBy", "updatedAt"} & set(doc)
    assert doc["plateKey"] is None and doc["vinKey"] is None
    assert doc["note"] == "hola" and doc["serviceOrder"] == "OS-1" and doc["hiddenAt"] is None


def test_post_note_over_500_is_422(env):
    body = {"year": "2019", "maker": "Kia", "model": "Rio", "group": SHOP, "user": "u", "subModel": None,
            "note": "x" * 501}
    r = env.client.post("/groupVehicle", json=body)
    assert r.status_code == 422 and r.json()["detail"] == {"code": "note_too_long"}
    assert env.inserted == []
