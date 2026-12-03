"""Car photos: add, retag, remove with undo, restore and cover; targeted writes only."""
import copy
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import FastAPI

from app.authz import grant_keys as g
from app.repositories import GroupCarRepository
from app.routers import GroupCarRouter as router_mod
from app.services import GroupCarPhotoService, authz
from tests.asgi_client import AsgiClient

SHOP, OTHER = "64b7f0f0f0f0f0f0f0f0f0f0", "64b7f0f0f0f0f0f0f0f0f0f1"
BUCKET = "garage-test-bucket"
URL = f"https://{BUCKET}.s3.amazonaws.com/cars/a.jpg"
T0 = datetime(2026, 12, 1, 10, 0, 0)


def _photo(pid, tag="otra", minutes=0, removed=False):
    return {"id": pid, "url": URL, "tag": tag, "takenAt": T0 + timedelta(minutes=minutes),
            "takenBy": "u1", "takenByName": "Ana", "removedAt": T0 if removed else None}


def _car(group=SHOP, photos=None, cover=None):
    return {"_id": ObjectId(), "group": group, "user": "u1", "active": True, "maker": "Nissan",
            "model": "Versa", "year": "2019", "subModel": None, "engine": None,
            "photos": photos, "coverPhotoId": cover}


class Env:
    """In-memory stand-in for the photo write functions of GroupCarRepository."""

    def __init__(self, cars):
        self.cars, self.events, self.grants = cars, [], {g.REQUESTS_VIEW, g.REQUESTS_CREATE}
        app = FastAPI()
        app.include_router(router_mod.groupCarRouter)
        self.client = AsgiClient(app)

    def car(self, oid):
        return next(c for c in self.cars if c["_id"] == oid and c["group"] == SHOP)

    def find_in_group(self, gid, vid):
        found = next((c for c in self.cars if c["group"] == gid and str(c["_id"]) == vid), None)
        return copy.deepcopy(found)  # like a real read: later writes do not change what was read

    def push_photo(self, oid, gid, photo, by, at):
        car = self.car(oid)
        if sum(1 for p in car["photos"] or [] if p["removedAt"] is None) >= 30:
            return 0
        car["photos"] = (car["photos"] or []) + [photo]
        return 1

    def set_photo_fields(self, oid, gid, pid, fields, only_visible, by, at):
        for p in self.car(oid)["photos"] or []:
            if p["id"] == pid and (only_visible is None or (p["removedAt"] is None) == only_visible):
                p.update(fields)
                return 1
        return 0

    def set_cover(self, oid, gid, cover, by, at, expected=GroupCarRepository._ANY):
        car = self.car(oid)
        if cover is not None and not any(p["id"] == cover and p["removedAt"] is None for p in car["photos"] or []):
            return 0
        if expected is not GroupCarRepository._ANY and car["coverPhotoId"] != expected:
            return 0
        car["coverPhotoId"] = cover
        return 1

    def kinds(self):
        return [e[3] for e in self.events]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AWS_BUCKET_NAME", BUCKET)
    e = Env([_car(), _car(OTHER, photos=[_photo("x")], cover="x")])
    repo = GroupCarRepository
    with patch.object(authz, "caller_uid", return_value="uid-1"), \
         patch.object(authz, "selected_group", return_value=SHOP), \
         patch.object(authz, "effective_grants", side_effect=lambda *a, **k: frozenset(e.grants)), \
         patch.object(GroupCarPhotoService, "caller_name", return_value="Ana Mecánica"), \
         patch.object(repo, "find_in_group", side_effect=e.find_in_group), \
         patch.object(repo, "push_photo", side_effect=e.push_photo), \
         patch.object(repo, "set_photo_fields", side_effect=e.set_photo_fields), \
         patch.object(repo, "set_cover", side_effect=e.set_cover), \
         patch.object(GroupCarPhotoService.GroupCarEventsRepository, "record",
                      side_effect=lambda *a: e.events.append(a)):
        yield e


def _req(env, method, path, body=None):
    return env.client.request(method, path, json=body)


def _add(env, car=None, url=URL, tag="frente"):
    car = car or env.cars[0]
    return _req(env, "POST", f"/groupVehicle/{car['_id']}/photos", {"url": url, "tag": tag})


def _seed(env, count, tag="otra"):
    env.cars[0]["photos"] = [_photo(f"p{i}", tag, minutes=i) for i in range(count)]
    env.cars[0]["coverPhotoId"] = "p0"


def test_add_stores_the_photo_with_id_taker_and_utc_z_time(env):
    r = _add(env)
    assert r.status_code == 200
    body = r.json()["body"]
    [photo] = body["photos"]
    assert len(photo["id"]) == 32 and int(photo["id"], 16) >= 0
    assert photo["url"] == URL and photo["tag"] == "frente"
    assert photo["takenBy"] == "uid-1" and photo["takenByName"] == "Ana Mecánica"
    assert photo["takenAt"].endswith("Z") and datetime.fromisoformat(photo["takenAt"].replace("Z", "+00:00"))
    assert body["coverPhotoId"] == photo["id"]
    assert env.kinds() == ["photo_added", "cover_set"]


def test_first_photo_becomes_cover_second_does_not(env):
    first = _add(env).json()["body"]["coverPhotoId"]
    second = _add(env, tag="tablero").json()["body"]
    assert second["coverPhotoId"] == first and len(second["photos"]) == 2
    assert env.kinds() == ["photo_added", "cover_set", "photo_added"]


@pytest.mark.parametrize("url", [
    "https://other-bucket.s3.amazonaws.com/a.jpg", "http://garage-test-bucket.s3.amazonaws.com/a.jpg",
    "https://garage-test-bucket.s3.amazonaws.com.evil.com/a.jpg", "https://garage-test-bucket.s3.amazonaws.com/", ""])
def test_url_outside_our_bucket_is_422(env, url):
    r = _add(env, url=url)
    assert r.status_code == 422 and r.json()["detail"] == {"code": "photo_url_invalid"}
    assert env.cars[0]["photos"] is None and env.events == []


def test_url_is_rejected_when_the_bucket_is_not_configured(env, monkeypatch):
    monkeypatch.delenv("AWS_BUCKET_NAME")
    assert _add(env, url="https://None.s3.amazonaws.com/a.jpg").status_code == 422


def test_bad_tag_is_422_on_add_and_retag(env):
    assert _add(env, tag="techo").status_code == 422
    _add(env)
    pid = env.cars[0]["photos"][0]["id"]
    r = _req(env, "PATCH", f"/groupVehicle/{env.cars[0]['_id']}/photos/{pid}", {"tag": "techo"})
    assert r.status_code == 422 and env.cars[0]["photos"][0]["tag"] == "frente"


def test_the_31st_visible_photo_is_409_photo_limit(env):
    _seed(env, 30)
    r = _add(env)
    assert r.status_code == 409 and r.json()["detail"] == {"code": "photo_limit"}
    assert len(env.cars[0]["photos"]) == 30 and env.events == []


def test_removed_photos_do_not_count_toward_the_limit(env):
    _seed(env, 30)
    env.cars[0]["photos"][5]["removedAt"] = T0
    assert _add(env).status_code == 200


def test_retag_changes_the_tag_and_records_the_old_one(env):
    _add(env, tag="frente")
    pid = env.cars[0]["photos"][0]["id"]
    env.events.clear()
    r = _req(env, "PATCH", f"/groupVehicle/{env.cars[0]['_id']}/photos/{pid}", {"tag": "vin"})
    assert r.status_code == 200 and r.json()["body"]["photos"][0]["tag"] == "vin"
    assert env.events[0][3] == "photo_retagged" and env.events[0][4]["tag"] == {"from": "frente", "to": "vin"}


def test_retag_to_the_same_tag_records_nothing(env):
    _add(env, tag="frente")
    pid = env.cars[0]["photos"][0]["id"]
    env.events.clear()
    assert _req(env, "PATCH", f"/groupVehicle/{env.cars[0]['_id']}/photos/{pid}", {"tag": "frente"}).status_code == 200
    assert env.events == []


def test_remove_sets_removed_at_keeps_the_entry_and_hides_it_from_the_answer(env):
    _add(env)
    _add(env, tag="tablero")
    car = env.cars[0]
    gone = car["photos"][1]["id"]
    env.events.clear()
    r = _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/{gone}")
    assert r.status_code == 200
    assert [p["id"] for p in r.json()["body"]["photos"]] == [car["photos"][0]["id"]]
    assert len(car["photos"]) == 2 and car["photos"][1]["removedAt"] is not None
    assert env.kinds() == ["photo_removed"]


def test_removing_the_cover_passes_it_to_the_newest_frente(env):
    car = env.cars[0]
    car["photos"] = [_photo("a", "otra", 0), _photo("f1", "frente", 1), _photo("f2", "frente", 2), _photo("z", "otra", 3)]
    car["coverPhotoId"] = "a"
    r = _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/a")
    assert r.json()["body"]["coverPhotoId"] == "f2"
    assert env.kinds() == ["photo_removed", "cover_set"]


def test_removing_the_cover_without_a_frente_passes_it_to_the_oldest_visible(env):
    car = env.cars[0]
    car["photos"] = [_photo("a", "otra", 0), _photo("b", "otra", 1, removed=True), _photo("c", "vin", 2), _photo("d", "danos", 3)]
    car["coverPhotoId"] = "a"
    assert _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/a").json()["body"]["coverPhotoId"] == "c"


def test_removing_the_last_photo_leaves_no_cover(env):
    _add(env)
    car = env.cars[0]
    r = _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/{car['photos'][0]['id']}")
    assert r.json()["body"]["coverPhotoId"] is None and r.json()["body"]["photos"] == []


def test_removing_a_non_cover_keeps_the_cover(env):
    _add(env)
    _add(env, tag="vin")
    car = env.cars[0]
    cover = car["coverPhotoId"]
    r = _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/{car['photos'][1]['id']}")
    assert r.json()["body"]["coverPhotoId"] == cover and env.kinds().count("cover_set") == 1


def test_removing_twice_is_a_no_op_with_one_event(env):
    _add(env)
    car = env.cars[0]
    pid = car["photos"][0]["id"]
    _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/{pid}")
    before = list(env.events)
    assert _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/{pid}").status_code == 200
    assert env.events == before


def test_restore_brings_the_photo_back_but_not_as_cover(env):
    car = env.cars[0]
    car["photos"] = [_photo("a", "frente", 0), _photo("b", "otra", 1)]
    car["coverPhotoId"] = "a"
    _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/b")
    env.events.clear()
    r = _req(env, "POST", f"/groupVehicle/{car['_id']}/photos/b/restore")
    body = r.json()["body"]
    assert r.status_code == 200 and [p["id"] for p in body["photos"]] == ["a", "b"]
    assert body["coverPhotoId"] == "a" and env.kinds() == ["photo_restored"]


def test_undoing_the_removal_of_the_only_photo_makes_it_the_cover_again(env):
    _add(env)
    car = env.cars[0]
    pid = car["photos"][0]["id"]
    _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/{pid}")
    r = _req(env, "POST", f"/groupVehicle/{car['_id']}/photos/{pid}/restore")
    assert r.json()["body"]["coverPhotoId"] == pid


def test_restoring_a_visible_photo_records_nothing(env):
    _add(env)
    env.events.clear()
    car = env.cars[0]
    assert _req(env, "POST", f"/groupVehicle/{car['_id']}/photos/{car['photos'][0]['id']}/restore").status_code == 200
    assert env.events == []


def test_set_cover_points_to_a_visible_photo_and_records_cover_set(env):
    _add(env)
    _add(env, tag="vin")
    car = env.cars[0]
    second = car["photos"][1]["id"]
    env.events.clear()
    r = _req(env, "PUT", f"/groupVehicle/{car['_id']}/cover", {"photoId": second})
    assert r.status_code == 200 and r.json()["body"]["coverPhotoId"] == second
    assert env.kinds() == ["cover_set"]


def test_set_cover_on_a_removed_or_unknown_photo_is_404(env):
    _add(env)
    car = env.cars[0]
    pid = car["photos"][0]["id"]
    _req(env, "DELETE", f"/groupVehicle/{car['_id']}/photos/{pid}")
    assert _req(env, "PUT", f"/groupVehicle/{car['_id']}/cover", {"photoId": pid}).status_code == 404
    assert _req(env, "PUT", f"/groupVehicle/{car['_id']}/cover", {"photoId": "nope"}).status_code == 404


def test_photo_removed_between_read_and_cover_write_never_becomes_the_cover(env):
    _add(env)
    _add(env, tag="vin")
    car = env.cars[0]
    first, second = car["photos"][0]["id"], car["photos"][1]["id"]
    env.events.clear()
    real = env.set_cover

    def racing(oid, gid, cover, by, at, expected=GroupCarRepository._ANY):
        env.set_photo_fields(oid, gid, cover, {"removedAt": T0}, True, by, at)  # someone deletes it first
        return real(oid, gid, cover, by, at, expected)

    with patch.object(GroupCarRepository, "set_cover", side_effect=racing):
        r = _req(env, "PUT", f"/groupVehicle/{car['_id']}/cover", {"photoId": second})
    assert r.status_code == 404 and r.json()["detail"] == {"code": "photo_not_found"}
    assert car["coverPhotoId"] == first and env.events == []


def test_cover_write_requires_the_photo_to_still_be_visible(collection):
    GroupCarRepository.set_cover(ObjectId(), SHOP, "p2", "uid-1", T0, expected="p1")
    assert collection.update_one.call_args.args[0]["photos"] == {"$elemMatch": {"id": "p2", "removedAt": None}}


def test_every_photo_route_is_404_for_another_shops_car(env):
    other = env.cars[1]
    before = [dict(p) for p in other["photos"]]
    base = f"/groupVehicle/{other['_id']}"
    calls = [("POST", f"{base}/photos", {"url": URL, "tag": "frente"}), ("PATCH", f"{base}/photos/x", {"tag": "vin"}),
             ("DELETE", f"{base}/photos/x", None), ("POST", f"{base}/photos/x/restore", None),
             ("PUT", f"{base}/cover", {"photoId": "x"})]
    assert [_req(env, m, p, b).status_code for m, p, b in calls] == [404] * 5
    assert other["photos"] == before and other["coverPhotoId"] == "x" and env.events == []


def test_unknown_photo_is_404_on_retag_remove_restore(env):
    _add(env)
    base = f"/groupVehicle/{env.cars[0]['_id']}/photos/nope"
    assert _req(env, "PATCH", base, {"tag": "vin"}).status_code == 404
    assert _req(env, "DELETE", base).status_code == 404
    assert _req(env, "POST", f"{base}/restore").status_code == 404


def test_photo_routes_need_requests_create_or_manage_vehicles(env):
    base = f"/groupVehicle/{env.cars[0]['_id']}"
    env.grants = {g.REQUESTS_VIEW}
    assert _add(env).status_code == 403
    assert _req(env, "PUT", f"{base}/cover", {"photoId": "x"}).status_code == 403
    env.grants = {g.REQUESTS_VIEW, g.STORE_MANAGE_VEHICLES}
    assert _add(env).status_code == 200


def test_the_name_is_looked_up_from_the_caller_uid():
    with patch.object(GroupCarPhotoService.userRepository, "find_one", return_value={"name": "Ana"}) as find:
        assert GroupCarPhotoService.caller_name("uid-1") == "Ana"
    find.assert_called_once_with({"uid": "uid-1"})
    with patch.object(GroupCarPhotoService.userRepository, "find_one", return_value=None):
        assert GroupCarPhotoService.caller_name("uid-2") == ""


# --- Real repository functions against a mocked collection: the write documents themselves ---

@pytest.fixture
def collection():
    coll = MagicMock()
    coll.update_one.return_value.modified_count = 1
    with patch.object(GroupCarRepository.database, "db", {"GroupCars": coll}):
        yield coll


def test_adding_uses_a_targeted_push_never_a_whole_array_write(collection):
    oid, photo = ObjectId(), _photo("p1")
    GroupCarRepository.push_photo(oid, SHOP, photo, "uid-1", T0)
    query, update = collection.update_one.call_args.args
    assert update["$push"] == {"photos": photo}
    assert "photos" not in update.get("$set", {}) and "$set" in update
    assert query["_id"] == oid and query["group"] == SHOP and "$expr" in query  # limit enforced in the filter
    collection.find_one.assert_not_called()


def test_remove_restore_and_retag_set_one_array_element_with_array_filters(collection):
    oid = ObjectId()
    GroupCarRepository.set_photo_fields(oid, SHOP, "p1", {"removedAt": T0}, True, "uid-1", T0)
    update = collection.update_one.call_args.args[1]
    assert update["$set"]["photos.$[p].removedAt"] == T0 and "photos" not in update["$set"]
    assert collection.update_one.call_args.kwargs["array_filters"] == [{"p.id": "p1", "p.removedAt": None}]
    GroupCarRepository.set_photo_fields(oid, SHOP, "p1", {"tag": "vin"}, True, "uid-1", T0)
    assert collection.update_one.call_args.args[1]["$set"]["photos.$[p].tag"] == "vin"
    GroupCarRepository.set_photo_fields(oid, SHOP, "p1", {"removedAt": None}, False, "uid-1", T0)
    assert collection.update_one.call_args.kwargs["array_filters"] == [{"p.id": "p1", "p.removedAt": {"$ne": None}}]


def test_cover_write_can_be_conditional_on_the_current_cover(collection):
    GroupCarRepository.set_cover(ObjectId(), SHOP, "p2", "uid-1", T0, expected="p1")
    assert collection.update_one.call_args.args[0]["coverPhotoId"] == "p1"
    GroupCarRepository.set_cover(ObjectId(), SHOP, "p2", "uid-1", T0)
    assert "coverPhotoId" not in collection.update_one.call_args.args[0]
