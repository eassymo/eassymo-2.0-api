"""A POS folio's car reaches the buyer's part requests even when no car record was picked.

WhatsApp drafts (and folios whose car step was never opened, e.g. no version chosen) keep the car only as text:
maker, model and year with no `group_vehicle_id`. Assigning them to a buyer used to create part requests with an
empty `vehicleId` and no `vehicleInformation`, so the buyer saw "Vehículo" and unrelated folios merged into one group.
"""

from types import SimpleNamespace

import pytest
from bson import ObjectId

from app.repositories import GroupCarRepository, PartRequestRepository
from app.services import MostradorFolioService as svc

NOW = "2026-11-30T20:00:00Z"
BUYER_GROUP = str(ObjectId())
BUYER_UID = "buyer-uid"
ORIGIN_GROUP = str(ObjectId())


def _text_only_vehicle(**extra):
    return {
        "year": "2016", "maker": "Chevrolet", "model": "Camaro", "version": None, "engine": None,
        "vin": None, "licensePlate": None, "serviceOrder": None, "group_vehicle_id": None, "vehicle_type": None,
        **extra,
    }


def _folio(vehicle, pieces=("p1",)):
    return {
        "_id": "fid",
        "vehicle": vehicle,
        "origin_group_id": ORIGIN_GROUP,
        "pieces": [{"piece_id": pid, "name": "Salpicadera", "options": []} for pid in pieces],
    }


@pytest.fixture
def db(monkeypatch):
    """In-memory GroupCars, PartRequests and folio edits."""
    state = SimpleNamespace(cars={}, prs={}, folio_edits=[])

    def insert_car(doc):
        car_id = ObjectId()
        state.cars[str(car_id)] = {**doc, "_id": car_id}
        return SimpleNamespace(inserted_id=car_id)

    def find_car(car_id):
        return state.cars.get(str(car_id))

    def find_prs(filters, _projection):
        return [
            pr for pr in state.prs.values()
            if all(pr.get(key) == value for key, value in filters.items())
        ]

    def insert_pr(doc):
        pr_id = ObjectId()
        state.prs[str(pr_id)] = {**doc, "_id": pr_id}
        return SimpleNamespace(inserted_id=pr_id)

    def edit_pr(pr_id, patch):
        state.prs[str(pr_id)].update(patch)

    monkeypatch.setattr(GroupCarRepository, "insert", insert_car)
    monkeypatch.setattr(GroupCarRepository, "find_by_id", find_car)
    monkeypatch.setattr(PartRequestRepository, "find", find_prs)
    monkeypatch.setattr(PartRequestRepository, "insert", insert_pr)
    monkeypatch.setattr(PartRequestRepository, "edit_part_request", edit_pr)
    monkeypatch.setattr(svc.folioRepository, "edit", lambda fid, patch: state.folio_edits.append((fid, patch)))
    monkeypatch.setattr(svc, "_now", lambda: NOW)
    return state


def _ensure(folio, piece_index=0):
    return svc._ensure_part_request_for_piece(folio, folio["pieces"][piece_index], BUYER_GROUP, BUYER_UID, "fid")


def test_text_only_car_is_saved_on_the_part_request(db):
    folio = _folio(_text_only_vehicle())

    pr = db.prs[_ensure(folio)]

    info = pr["vehicleInformation"]
    assert (info["maker"], info["model"], info["year"]) == ("Chevrolet", "Camaro", "2016")
    assert pr["vehicleId"] and pr["vehicleId"] == str(info["_id"])


def test_text_only_car_becomes_one_buyer_car_record_shared_by_every_piece(db):
    folio = _folio(_text_only_vehicle(), pieces=("p1", "p2"))

    first, second = db.prs[_ensure(folio, 0)], db.prs[_ensure(folio, 1)]

    assert len(db.cars) == 1
    car = next(iter(db.cars.values()))
    assert (car["group"], car["user"], car["subModel"]) == (BUYER_GROUP, BUYER_UID, "")
    assert first["vehicleId"] == second["vehicleId"] == str(car["_id"])
    assert ("fid", {"vehicle.group_vehicle_id": str(car["_id"])}) in db.folio_edits


def test_folio_without_any_car_still_has_no_vehicle(db):
    folio = _folio(_text_only_vehicle(maker=None, model=None, year=None))

    pr = db.prs[_ensure(folio)]

    assert not db.cars
    assert pr["vehicleId"] == ""
    assert "vehicleInformation" not in pr


def test_picked_car_record_is_reused(db):
    car_id = str(GroupCarRepository.insert({"maker": "Dodge", "model": "Atos", "year": "2012", "subModel": "Basico"}).inserted_id)
    folio = _folio(_text_only_vehicle(maker="Dodge", model="Atos", year="2012", version="Basico", group_vehicle_id=car_id))

    pr = db.prs[_ensure(folio)]

    assert len(db.cars) == 1
    assert pr["vehicleId"] == car_id
    assert pr["vehicleInformation"]["model"] == "Atos"


def test_existing_part_request_without_car_gets_it_on_the_next_sync(db):
    folio = _folio(_text_only_vehicle())
    pr_id = str(PartRequestRepository.insert({
        "mostrador_folio_id": "fid", "mostrador_piece_id": "p1", "vehicleId": "",
    }).inserted_id)

    assert _ensure(folio) == pr_id

    pr = db.prs[pr_id]
    assert pr["vehicleInformation"]["model"] == "Camaro"
    assert pr["vehicleId"] == str(pr["vehicleInformation"]["_id"])

