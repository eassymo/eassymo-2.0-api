"""Hide and restore: one write for many cars, one event per change, requests/offers/orders untouched."""
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import FastAPI

from app.authz import grant_keys as g
from app.repositories import GarageRequestsRepository, OfferRepository, OrderRepository, PartRequestRepository
from app.routers import GroupCarRouter as router_mod
from app.services import GroupCarService, authz
from tests.asgi_client import AsgiClient

SHOP, OTHER = "64b7f0f0f0f0f0f0f0f0f0f0", "64b7f0f0f0f0f0f0f0f0f0f1"
REQUEST_SIDE = (PartRequestRepository, OfferRepository, OrderRepository, GarageRequestsRepository)


def _car(group=SHOP, **over):
    car = {"_id": ObjectId(), "group": group, "user": "u1", "active": True, "maker": "Nissan",
           "model": "Versa", "year": "2019", "subModel": None, "engine": None, "licensePlate": None}
    car.update(over)
    return car


class Env:
    def __init__(self, cars):
        self.cars, self.events, self.grants = cars, [], {g.REQUESTS_VIEW, g.STORE_MANAGE_VEHICLES}
        self.hide_writes = 0
        self.client = AsgiClient(self._app())

    def _app(self):
        app = FastAPI()
        app.include_router(router_mod.groupCarRouter)
        return app

    def find_many(self, group, ids):
        return [c for c in self.cars if c["group"] == group and str(c["_id"]) in ids]

    def hide_many(self, ids, by, at):
        self.hide_writes += 1
        hit = [c for c in self.cars if c["_id"] in ids and c["active"] is not False]
        for c in hit:
            c.update(active=False, hiddenAt=at, hiddenBy=by)
        return len(hit)

    def restore(self, oid, by, at):
        car = next(c for c in self.cars if c["_id"] == oid)
        if car["active"] is not False:
            return 0
        car.update(active=True, hiddenAt=None, hiddenBy=None)
        return 1

    def kinds(self):
        return [e[3] for e in self.events]


@pytest.fixture
def env():
    e = Env([_car(), _car(), _car(), _car(OTHER)])
    repo = GroupCarService.GroupCarRepository
    spies = []
    for module in REQUEST_SIDE:
        for name in dir(module):
            if not name.startswith("_") and callable(getattr(module, name)) and getattr(
                    getattr(module, name), "__module__", None) == module.__name__:
                spies.append(patch.object(module, name, MagicMock(name=f"{module.__name__}.{name}")))
    e.spies = [p.start() for p in spies]
    with patch.object(authz, "caller_uid", return_value="uid-1"), \
         patch.object(authz, "selected_group", return_value=SHOP), \
         patch.object(authz, "effective_grants", side_effect=lambda *a, **k: frozenset(e.grants)), \
         patch.object(repo, "find_in_group",
                      side_effect=lambda gid, vid: next((c for c in e.cars if c["group"] == gid and str(c["_id"]) == vid), None)), \
         patch.object(repo, "find_many_in_group", side_effect=e.find_many), \
         patch.object(repo, "hide_many", side_effect=e.hide_many), \
         patch.object(repo, "restore", side_effect=e.restore), \
         patch.object(GroupCarService.GroupCarEventsRepository, "record", side_effect=lambda *a: e.events.append(a)):
        yield e
    for p in spies:
        p.stop()


def _post(env, path, body=None):
    return env.client.request("POST", path, json=body)


def _assert_requests_side_untouched(env):
    assert all(not spy.called for spy in env.spies)
    assert len(env.spies) > 4  # the spies really cover the repositories' functions


def test_hide_sets_hidden_fields_and_records_one_event(env):
    car = env.cars[0]
    r = _post(env, f"/groupVehicle/{car['_id']}/hide")
    assert r.status_code == 200 and r.json()["body"] == {"hidden": 1}
    assert car["active"] is False and car["hiddenBy"] == "uid-1" and isinstance(car["hiddenAt"], datetime)
    assert env.events == [(str(car["_id"]), SHOP, "uid-1", "hidden", {})]
    _assert_requests_side_untouched(env)


def test_hide_twice_is_idempotent_with_one_event(env):
    car = env.cars[0]
    _post(env, f"/groupVehicle/{car['_id']}/hide")
    r = _post(env, f"/groupVehicle/{car['_id']}/hide")
    assert r.status_code == 200 and r.json()["body"] == {"hidden": 0}
    assert env.kinds() == ["hidden"] and env.hide_writes == 1


def test_restore_clears_fields_and_records_restored(env):
    car = env.cars[0]
    _post(env, f"/groupVehicle/{car['_id']}/hide")
    r = _post(env, f"/groupVehicle/{car['_id']}/restore")
    assert r.status_code == 200 and r.json()["body"]["active"] is True
    assert car["active"] is True and car["hiddenAt"] is None and car["hiddenBy"] is None
    assert env.kinds() == ["hidden", "restored"]
    _assert_requests_side_untouched(env)


def test_restore_of_a_visible_car_is_a_no_op(env):
    r = _post(env, f"/groupVehicle/{env.cars[0]['_id']}/restore")
    assert r.status_code == 200 and env.events == []


def test_hide_and_restore_of_another_shops_car_are_404(env):
    other = env.cars[3]
    assert _post(env, f"/groupVehicle/{other['_id']}/hide").status_code == 404
    assert _post(env, f"/groupVehicle/{other['_id']}/restore").status_code == 404
    assert other["active"] is True and env.events == []


def test_hide_many_hides_only_own_cars_and_counts_them(env):
    ids = [str(c["_id"]) for c in env.cars]  # last one belongs to another shop
    r = _post(env, "/groupVehicle/hide", {"ids": ids + ["not-an-id"]})
    assert r.status_code == 200 and r.json()["body"] == {"hidden": 3}
    assert [c["active"] for c in env.cars] == [False, False, False, True]
    assert env.hide_writes == 1 and env.kinds() == ["hidden"] * 3
    _assert_requests_side_untouched(env)


def test_hide_many_skips_cars_already_hidden_without_an_event(env):
    _post(env, f"/groupVehicle/{env.cars[0]['_id']}/hide")
    r = _post(env, "/groupVehicle/hide", {"ids": [str(c["_id"]) for c in env.cars[:3]]})
    assert r.json()["body"] == {"hidden": 2}
    assert env.kinds() == ["hidden"] * 3


@pytest.mark.parametrize("count", [0, 51])
def test_hide_many_outside_1_to_50_ids_is_422_hide_limit(env, count):
    r = _post(env, "/groupVehicle/hide", {"ids": [str(ObjectId()) for _ in range(count)]})
    assert r.status_code == 422 and r.json()["detail"] == {"code": "hide_limit"}
    assert env.hide_writes == 0


def test_hide_many_accepts_exactly_50_ids(env):
    r = _post(env, "/groupVehicle/hide", {"ids": [str(ObjectId()) for _ in range(50)]})
    assert r.status_code == 200 and r.json()["body"] == {"hidden": 0}


def test_delete_is_hide(env):
    car = env.cars[0]
    r = env.client.request("DELETE", f"/groupVehicle/{car['_id']}")
    assert r.status_code == 200 and car["active"] is False and env.kinds() == ["hidden"]


@pytest.mark.parametrize("path", ["/groupVehicle/hide", "/groupVehicle/abc/hide", "/groupVehicle/abc/restore"])
def test_hide_and_restore_need_manage_vehicles(env, path):
    env.grants = {g.REQUESTS_VIEW, g.REQUESTS_CREATE}
    assert _post(env, path, {"ids": []}).status_code == 403


def test_hide_reports_the_write_count_and_records_nothing_when_it_changed_nothing(env):
    # Someone else hid the cars between our read and our write.
    with patch.object(GroupCarService.GroupCarRepository, "hide_many", return_value=0):
        r = _post(env, "/groupVehicle/hide", {"ids": [str(c["_id"]) for c in env.cars[:2]]})
        one = _post(env, f"/groupVehicle/{env.cars[2]['_id']}/hide")
    assert r.json()["body"] == {"hidden": 0} and one.json()["body"] == {"hidden": 0}
    assert env.events == []


def test_hide_returns_modified_count_even_when_it_is_lower_than_the_visible_cars(env):
    with patch.object(GroupCarService.GroupCarRepository, "hide_many", return_value=1):
        r = _post(env, "/groupVehicle/hide", {"ids": [str(c["_id"]) for c in env.cars[:2]]})
    assert r.json()["body"] == {"hidden": 1}


def test_hide_one_does_a_single_scoped_read(env):
    repo = GroupCarService.GroupCarRepository
    with patch.object(repo, "find_in_group", wraps=repo.find_in_group) as one, \
         patch.object(repo, "find_many_in_group", wraps=repo.find_many_in_group) as many:
        r = _post(env, f"/groupVehicle/{env.cars[0]['_id']}/hide")
    assert r.json()["body"] == {"hidden": 1}
    assert one.call_count == 1 and many.call_count == 0
