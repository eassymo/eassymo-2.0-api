"""Every GroupCars writer keeps plateKey/vinKey and never lets a duplicate plate block it (ruling R19)."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app.repositories import GroupCarRepository
from app.services import AdminWriteService as admin_mod
from app.services import MostradorFolioService as svc

SHOP = str(ObjectId())
VIN = "1HGCM82633A004352"


def _folio(**vehicle):
    base = {"year": "2016", "maker": "Chevrolet", "model": "Camaro", "version": None, "engine": None,
            "vin": None, "licensePlate": None, "serviceOrder": None, "group_vehicle_id": None}
    return {"_id": "fid", "vehicle": {**base, **vehicle}, "pieces": []}


class Cars:
    """GroupCarRepository fake: one holder of a plate key, optional unique-index race on insert."""

    def __init__(self, holder=None, race=False):
        self.holder, self.race, self.docs, self.attempts = holder, race, [], []

    def find_by_plate_key(self, group, key, exclude_id=None):
        return self.holder if self.holder and self.holder["plateKey"] == key and self.holder["group"] == group else None

    def insert(self, doc):
        self.attempts.append(dict(doc))
        if self.race and doc.get("plateKey"):
            raise DuplicateKeyError("dup")
        self.docs.append(dict(doc))
        return SimpleNamespace(inserted_id=ObjectId())


@pytest.fixture
def mostrador(monkeypatch):
    def make(holder=None, race=False):
        cars = Cars(holder, race)
        monkeypatch.setattr(GroupCarRepository, "insert", cars.insert)
        monkeypatch.setattr(GroupCarRepository, "find_by_plate_key", cars.find_by_plate_key)
        monkeypatch.setattr(svc.folioRepository, "edit", lambda *a, **k: None)
        return cars
    return make


def _ensure(folio):
    return svc._ensure_folio_group_vehicle(folio, SHOP, "uid", "fid")


def test_mostrador_car_gets_plate_and_vin_keys(mostrador):
    cars = mostrador()
    _ensure(_folio(licensePlate="abc-123", vin=VIN.lower()))
    doc = cars.docs[0]
    assert doc["plateKey"] == "ABC123" and doc["vinKey"] == VIN
    assert not doc.get("plateConflict")


def test_mostrador_duplicate_plate_still_creates_the_car_flagged_as_conflict(mostrador):
    cars = mostrador(holder={"_id": ObjectId(), "group": SHOP, "plateKey": "ABC123"})
    assert _ensure(_folio(licensePlate="ABC 123"))
    doc = cars.docs[0]
    assert doc["plateKey"] is None and doc["plateConflict"] is True and doc["licensePlate"] == "ABC 123"


def test_mostrador_unique_index_race_retries_as_conflict(mostrador):
    cars = mostrador(race=True)
    assert _ensure(_folio(licensePlate="ABC123"))
    assert cars.attempts[0]["plateKey"] == "ABC123"
    assert cars.docs[0]["plateKey"] is None and cars.docs[0]["plateConflict"] is True


# ---- admin update ----

class AdminCars:
    def __init__(self, car, holder=None, race=False):
        self.car, self.holder, self.race, self.updates = car, holder, race, []

    def find_one(self, flt, *a, **k):
        return dict(self.car) if flt.get("_id") == self.car["_id"] else None

    def find_one_and_update(self, flt, op, **k):
        self.updates.append(op)
        if self.race and (op.get("$set") or {}).get("plateKey"):
            raise DuplicateKeyError("dup")
        return {**self.car, **op.get("$set", {})}


def _admin(car, holder=None, race=False):
    coll = AdminCars(car, holder, race)
    db = {"GroupCars": coll}
    stack = [patch.object(admin_mod, "db", db),
             patch.object(admin_mod.AdminWriteService, "_log_action", MagicMock()),
             patch.object(GroupCarRepository, "find_by_plate_key",
                          lambda g, k, exclude_id=None: holder if holder and holder["plateKey"] == k else None)]
    return coll, stack


def _run_admin(car, data, holder=None, race=False):
    coll, stack = _admin(car, holder, race)
    for p in stack:
        p.start()
    try:
        admin_mod.AdminWriteService.update_group_vehicle("admin", str(car["_id"]), data)
    finally:
        for p in stack:
            p.stop()
    return coll


def _car(**over):
    return {"_id": ObjectId(), "group": SHOP, "licensePlate": "OLD111", "plateKey": "OLD111", "vin": None,
            "vinKey": None, "plateConflict": True, **over}


def test_admin_plate_and_vin_edit_recompute_keys_and_clear_conflict():
    coll = _run_admin(_car(), {"licensePlate": "new-222", "vin": VIN.lower()})
    op = coll.updates[0]
    assert op["$set"]["plateKey"] == "NEW222" and op["$set"]["vinKey"] == VIN
    assert op["$unset"] == {"plateConflict": ""}


def test_admin_duplicate_plate_sets_conflict_instead_of_409():
    holder = {"_id": ObjectId(), "group": SHOP, "plateKey": "NEW222"}
    coll = _run_admin(_car(plateConflict=None), {"licensePlate": "NEW 222"}, holder=holder)
    op = coll.updates[0]
    assert op["$set"]["plateKey"] is None and op["$set"]["plateConflict"] is True


def test_admin_unique_index_race_retries_as_conflict():
    coll = _run_admin(_car(), {"licensePlate": "NEW222"}, race=True)
    assert coll.updates[-1]["$set"]["plateKey"] is None and coll.updates[-1]["$set"]["plateConflict"] is True


def test_admin_edit_of_other_fields_leaves_keys_alone():
    coll = _run_admin(_car(), {"maker": "Kia"})
    assert "plateKey" not in coll.updates[0]["$set"] and "$unset" not in coll.updates[0]
