from unittest.mock import patch

from bson import ObjectId

from app.repositories import GroupCarEventsRepository as events
from app.repositories import GroupCarRepository as repo

SHOP, OTHER = "shop-a", "shop-b"


class FakeCollection:
    def __init__(self, docs):
        self.docs = docs
        self.inserted = []

    def _match(self, doc, query):
        for field, want in query.items():
            if isinstance(want, dict) and "$ne" in want:
                if doc.get(field) == want["$ne"]:
                    return False
            elif doc.get(field) != want:
                return False
        return True

    def find_one(self, query):
        return next((d for d in self.docs if self._match(d, query)), None)

    def insert_one(self, doc):
        self.inserted.append(doc)


class FakeDb:
    def __init__(self, **collections):
        self.collections = collections

    def __getitem__(self, name):
        return self.collections[name]


def _db(docs):
    return patch.object(repo.database, "db", FakeDb(GroupCars=FakeCollection(docs)))


def test_find_in_group_returns_none_for_another_shops_car():
    car = {"_id": ObjectId(), "group": OTHER, "active": True}
    with _db([car]):
        assert repo.find_in_group(SHOP, str(car["_id"])) is None
        assert repo.find_in_group(OTHER, str(car["_id"])) == car


def test_find_in_group_includes_hidden_and_tolerates_bad_id():
    car = {"_id": ObjectId(), "group": SHOP, "active": False}
    with _db([car]):
        assert repo.find_in_group(SHOP, str(car["_id"])) == car
        assert repo.find_in_group(SHOP, "not-an-id") is None


def test_find_by_plate_key_is_per_shop_and_can_exclude_self():
    mine = {"_id": ObjectId(), "group": SHOP, "plateKey": "RTX482B"}
    theirs = {"_id": ObjectId(), "group": OTHER, "plateKey": "ZZZ9999"}
    with _db([mine, theirs]):
        assert repo.find_by_plate_key(SHOP, "RTX482B") == mine
        assert repo.find_by_plate_key(SHOP, "RTX482B", exclude_id=str(mine["_id"])) is None
        assert repo.find_by_plate_key(SHOP, "ZZZ9999") is None


def test_events_record_writes_audit_document():
    col = FakeCollection([])
    with patch.object(events.database, "db", FakeDb(GroupCarEvents=col)):
        events.record("v1", SHOP, "u1", "edited", {"plate": {"from": "A", "to": "B"}})
    doc = col.inserted[0]
    assert (doc["vehicleId"], doc["group"], doc["by"], doc["kind"]) == ("v1", SHOP, "u1", "edited")
    assert doc["fields"] == {"plate": {"from": "A", "to": "B"}} and doc["at"]
