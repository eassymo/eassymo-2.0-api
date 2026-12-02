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
        self.inserted, self.events, self.removed, self.patched = [], [], [], []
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
         patch.object(repo, "soft_remove", side_effect=lambda i: e.removed.append(i) or type("R", (), {"modified_count": 1})), \
         patch.object(GroupCarService.GroupCarEventsRepository, "record", side_effect=lambda *a: e.events.append(a)), \
         patch.object(GroupCarService.GarageRequestsRepository, "stats_by_vehicle", return_value={}) as stats, \
         patch.object(GroupCarService, "patch", side_effect=lambda *a: e.patched.append(a) or {"ok": True}):
        e.stats = stats
        yield e


def test_no_user_is_401():
    e = Env([])
    with patch.object(authz, "selected_group", return_value=SHOP):
        assert e.client.get("/groupVehicle").status_code == 401


@pytest.mark.parametrize("method,path,needs", [
    ("GET", "/groupVehicle", g.REQUESTS_VIEW),
    ("GET", "/groupVehicle/abc", g.REQUESTS_VIEW),
    ("POST", "/groupVehicle", None),
    ("DELETE", "/groupVehicle/abc", g.STORE_MANAGE_VEHICLES),
])
def test_missing_grant_is_403(env, method, path, needs):
    env.grants = set() if needs is None else env.grants - {needs}
    if needs is None:
        env.grants = {g.REQUESTS_VIEW}
    body = {"year": "2019", "maker": "A", "model": "B", "group": "x", "user": "y", "subModel": None} if method == "POST" else None
    assert env.client.request(method, path, json=body).status_code == 403


def test_put_needs_an_edit_grant(env):
    env.grants = {g.REQUESTS_VIEW}
    body = {"year": "2019", "maker": "A", "model": "B", "group": "x", "user": "y", "subModel": None}
    assert env.client.request("PUT", "/groupVehicle/abc", json=body).status_code == 403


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


def test_delete_other_shop_is_404_and_own_is_soft_deleted(env):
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


def test_put_applies_only_editable_fields_through_patch(env):
    body = {"year": "2019", "maker": "Nissan", "model": "Versa", "group": OTHER, "user": "y", "subModel": None,
            "licensePlate": "ABC123", "vin": "", "active": False, "_id": "zzz"}
    r = env.client.request("PUT", "/groupVehicle/abc", json=body)
    assert r.status_code == 200
    group_id, vid, changes, by, can_identity = env.patched[0]
    assert (group_id, vid, by, can_identity) == (SHOP, "abc", "uid-1", True)
    assert changes["licensePlate"] == "ABC123"
    assert not {"group", "user", "active", "_id"} & set(changes)
