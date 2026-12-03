from unittest.mock import patch

import pytest
from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app.services import GroupCarService, PartRequestService

SHOP = "shop-a"
VIN = "1HGCM82633A004352"


def _car(**over):
    car = {
        "_id": ObjectId(), "group": SHOP, "user": "u1", "active": True,
        "maker": "Nissan", "model": "Versa", "year": "2019", "subModel": None, "engine": None,
        "licensePlate": None, "vin": None, "serviceOrder": None, "note": None,
        "createdAt": None,
    }
    car.update(over)
    return car


class World:
    """Patches every repository the service touches and records the writes."""

    def __init__(self, car, requests=0, plate_owner=None):
        self.car, self.requests, self.plate_owner = car, requests, plate_owner
        self.saved, self.synced, self.events = [], [], []

    def __enter__(self):
        w = self
        self.patches = [
            patch.object(GroupCarService.GroupCarRepository, "find_in_group",
                         lambda g, v: w.car if (w.car and g == w.car["group"] and v == str(w.car["_id"])) else None),
            patch.object(GroupCarService.GroupCarRepository, "find_by_plate_key",
                         lambda g, k, exclude_id=None: w.plate_owner if (w.plate_owner and w.plate_owner['group'] == g) else None),
            patch.object(GroupCarService.GroupCarRepository, "edit",
                         lambda i, payload: w.saved.append(payload)),
            patch.object(GroupCarService.GarageRequestsRepository, "count_for_vehicle",
                         lambda v: w.requests),
            patch.object(GroupCarService.GarageRequestsRepository, "sync_vehicle_snapshot",
                         lambda v, fields: w.synced.append((v, fields))),
            patch.object(GroupCarService.GroupCarEventsRepository, "record",
                         lambda *a: w.events.append(a)),
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()

    def patch(self, changes, can_change_identity=True):
        return GroupCarService.patch(SHOP, str(self.car["_id"]), changes, "uid-1", can_change_identity)


def _error(call):
    with pytest.raises(HTTPException) as info:
        call()
    return info.value


def test_identity_change_with_requests_is_locked():
    with World(_car(), requests=1) as w:
        err = _error(lambda: w.patch({"maker": "Kia"}))
        assert err.status_code == 409 and err.detail == {"code": "identity_locked"}
        assert w.saved == []


def test_identity_change_without_requests_is_saved():
    with World(_car(), requests=0) as w:
        out = w.patch({"maker": "Kia", "year": "2020"})
        assert out["maker"] == "Kia" and out["year"] == "2020"
        assert w.saved[0]["maker"] == "Kia"


def test_locked_car_answers_409_even_without_the_grant():
    with World(_car(), requests=1) as w:
        err = _error(lambda: w.patch({"maker": "Kia"}, can_change_identity=False))
        assert err.status_code == 409 and err.detail == {"code": "identity_locked"}


def test_identity_change_needs_the_manage_grant():
    with World(_car(), requests=0) as w:
        err = _error(lambda: w.patch({"model": "March"}, can_change_identity=False))
        assert err.status_code == 403 and w.saved == []


@pytest.mark.parametrize("empty", [None, "", "Sin versión", "Indistinto", " INDISTINTO "])
def test_sub_model_fills_empty_or_placeholder_even_with_requests(empty):
    with World(_car(subModel=empty), requests=3) as w:
        out = w.patch({"subModel": "Advance"}, can_change_identity=False)
        assert out["subModel"] == "Advance"
        assert w.synced == [(str(w.car["_id"]), {"vehicleInformation.subModel": "Advance"})]


def test_changing_a_filled_sub_model_with_requests_is_locked():
    with World(_car(subModel="Sense"), requests=2) as w:
        err = _error(lambda: w.patch({"subModel": "Advance"}))
        assert err.status_code == 409 and err.detail == {"code": "identity_locked"}


def test_engine_fill_syncs_snapshot():
    with World(_car(), requests=1) as w:
        w.patch({"engine": "1.6L"})
        assert w.synced[0][1] == {"vehicleInformation.engine": "1.6L"}


def test_plate_used_by_another_car_is_taken():
    other = _car(maker="Nissan", model="Versa", year="2019")
    with World(_car(), plate_owner=other) as w:
        err = _error(lambda: w.patch({"licensePlate": "rtx-482-b"}))
        assert err.status_code == 409
        assert err.detail == {"code": "plate_taken", "vehicleId": str(other["_id"]), "label": "Nissan Versa 2019"}
        assert w.saved == []


def test_same_plate_in_another_shop_is_saved():
    other_shop = _car(group="shop-b")
    with World(_car(), plate_owner=other_shop) as w:
        w.patch({"licensePlate": "RTX482B"})
        assert w.saved[0]["plateKey"] == "RTX482B"


def test_duplicate_key_on_write_is_plate_taken():
    other = _car()
    with World(_car(), plate_owner=None) as w:
        def boom(i, payload):
            w.plate_owner = other
            raise DuplicateKeyError("dup")
        with patch.object(GroupCarService.GroupCarRepository, "edit", boom):
            err = _error(lambda: w.patch({"licensePlate": "RTX482B"}))
        assert err.status_code == 409 and err.detail["code"] == "plate_taken"
        assert err.detail["vehicleId"] == str(other["_id"])
        assert w.events == []


@pytest.mark.parametrize("field,value", [("maker", None), ("model", ""), ("year", "  ")])
def test_clearing_make_model_year_is_422_before_any_write(field, value):
    with World(_car(), requests=0) as w:
        err = _error(lambda: w.patch({field: value}))
        assert err.status_code == 422 and err.detail == {"code": "identity_required"}
        assert w.saved == [] and w.events == []


def test_clearing_the_vin_is_saved_but_not_synced():
    with World(_car(vin=VIN, vinKey=VIN), requests=2) as w:
        out = w.patch({"vin": ""})
        assert out["vin"] is None and w.saved[0]["vinKey"] is None
        assert w.synced == []


def test_free_plate_is_saved_with_its_key():
    with World(_car(), plate_owner=None) as w:
        out = w.patch({"licensePlate": "rtx-482-b"})
        assert out["licensePlate"] == "rtx-482-b"
        assert w.saved[0]["plateKey"] == "RTX482B"
        assert w.synced == []


def test_invalid_plate_and_vin_are_422():
    with World(_car()) as w:
        assert _error(lambda: w.patch({"licensePlate": "ab"})).detail == {"code": "plate_invalid"}
        assert _error(lambda: w.patch({"vin": "123"})).detail == {"code": "vin_invalid"}


def test_vin_is_stored_uppercase_and_synced_to_every_request():
    with World(_car(), requests=4) as w:
        out = w.patch({"vin": "1hgcm826-33a004352"})
        assert out["vin"] == VIN
        assert w.saved[0]["vin"] == VIN and w.saved[0]["vinKey"] == VIN
        assert w.synced == [(str(w.car["_id"]), {"vehicleInformation.vin": VIN})]


def test_plate_and_service_order_never_sync():
    with World(_car(), requests=4) as w:
        w.patch({"licensePlate": "RTX482B", "serviceOrder": "OS-9"})
        assert w.synced == []


def test_every_save_stamps_updated_fields():
    with World(_car()) as w:
        w.patch({"serviceOrder": "OS-1"})
        assert w.saved[0]["updatedBy"] == "uid-1" and w.saved[0]["updatedAt"] is not None


def test_note_over_500_is_422():
    with World(_car()) as w:
        assert _error(lambda: w.patch({"note": "x" * 501})).status_code == 422
        assert w.saved == []


def test_edit_event_records_from_to_and_hides_note_text():
    with World(_car(), requests=1) as w:
        w.patch({"vin": VIN, "note": "secret text"})
        vehicle_id, group, by, kind, fields = w.events[0]
        assert (group, by, kind) == (SHOP, "uid-1", "edited")
        assert fields == {"vin": {"from": None, "to": VIN}, "note": "changed"}


def test_unchanged_values_write_nothing():
    with World(_car(serviceOrder="OS-1")) as w:
        w.patch({"serviceOrder": "OS-1"})
        assert w.saved == [] and w.events == []


def test_car_of_another_shop_is_404():
    with World(_car(group="shop-b")) as w:
        err = _error(lambda: w.patch({"note": "x"}))
        assert err.status_code == 404 and w.saved == []


def test_unknown_field_is_rejected():
    with World(_car()) as w:
        assert _error(lambda: w.patch({"active": False})).status_code == 422


def test_marketplace_snapshot_is_a_whitelist():
    snapshot = PartRequestService._marketplace_vehicle_snapshot(_car(
        licensePlate="RTX482B", plateKey="RTX482B", serviceOrder="OS-1", vin=VIN, vinKey=VIN, note="n",
        photos=[{"id": "p"}], coverPhotoId="p", hiddenAt=1, hiddenBy="u", updatedBy="u", plateConflict=True))
    for private in ("licensePlate", "plateKey", "serviceOrder", "note", "photos", "coverPhotoId",
                    "hiddenAt", "hiddenBy", "updatedBy", "vinKey", "plateConflict"):
        assert private not in snapshot
    assert set(snapshot) <= set(PartRequestService.MARKETPLACE_VEHICLE_FIELDS)
    assert snapshot["vin"] == VIN and snapshot["maker"] == "Nissan"
    assert PartRequestService._marketplace_vehicle_snapshot(None) is None


def test_insert_stores_a_snapshot_without_private_fields():
    from tests.test_seller_reach_create import World as InsertWorld, FakeReachRepo, _request
    car = _car(licensePlate="RTX482B", plateKey="RTX482B", serviceOrder="OS-1", vin=VIN,
               note="private", photos=[{"id": "p"}])
    with InsertWorld(FakeReachRepo()) as iw:
        with patch.object(PartRequestService.groupCarRepository, "find_by_id", return_value=car):
            PartRequestService.insert(_request(n_parts=1, sellers=["s1"]))
    stored = iw.inserted[0]["vehicleInformation"]
    for private in ("licensePlate", "serviceOrder", "note", "photos", "plateKey"):
        assert private not in stored
    assert stored["vin"] == VIN


# ── HTTP ─────────────────────────────────────────────────────────────────────
import main  # noqa: E402
from app.services import authz  # noqa: E402
from tests.asgi_client import AsgiClient  # noqa: E402


def _http(grants, body):
    async def _auth(request):
        request.state.user = {"uid": "uid-1"}
        request.state.groupSelected = str(ObjectId())
        return request.state.user

    with patch.object(main, "verify_token", side_effect=_auth), \
            patch.object(authz, "effective_grants", return_value=frozenset(grants)), \
            patch.object(GroupCarService, "patch", return_value={"ok": 1}) as go:
        res = AsgiClient(main.app).request("PATCH", "/groupVehicle/abc", json=body)
    return res, go


def test_route_derives_identity_grant_and_applies_only_set_fields():
    res, go = _http({"requests.create", "store.manage_vehicles"}, {"note": "hi"})
    assert res.status_code == 200
    args = go.call_args.args
    assert args[1] == "abc" and args[2] == {"note": "hi"} and args[3] == "uid-1" and args[4] is True
    res, go = _http({"requests.create"}, {"vin": None})
    assert go.call_args.args[2] == {"vin": None} and go.call_args.args[4] is False


def test_route_without_any_edit_grant_is_403():
    res, go = _http({"requests.view"}, {"note": "x"})
    assert res.status_code == 403
    go.assert_not_called()


def test_vin_differing_only_in_case_or_format_is_a_no_op():
    with World(_car(vin=VIN, vinKey=VIN)) as w:
        out = w.patch({"vin": "1hgcm 82633-a004352"})
        assert out["vin"] == VIN
        assert w.saved == [] and w.events == [] and w.synced == []
