from unittest.mock import patch

import pytest
from bson import ObjectId
from fastapi import HTTPException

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
                         lambda g, k, exclude_id=None: w.plate_owner),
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


def test_identity_change_needs_the_manage_grant():
    with World(_car(), requests=0) as w:
        err = _error(lambda: w.patch({"model": "March"}, can_change_identity=False))
        assert err.status_code == 403 and w.saved == []


@pytest.mark.parametrize("empty", [None, "", "Sin versión"])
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


def test_marketplace_snapshot_drops_plate_and_service_order():
    snapshot = PartRequestService._marketplace_vehicle_snapshot(
        _car(licensePlate="RTX482B", plateKey="RTX482B", serviceOrder="OS-1", vin=VIN))
    assert "licensePlate" not in snapshot and "serviceOrder" not in snapshot
    assert "plateKey" not in snapshot
    assert snapshot["vin"] == VIN and snapshot["maker"] == "Nissan"
    assert PartRequestService._marketplace_vehicle_snapshot(None) is None
