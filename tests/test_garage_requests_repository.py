"""GarageRequestsRepository: one request count and the seller-participation check (fake collections only)."""
from unittest.mock import patch

from app.repositories import GarageRequestsRepository as repo

CAR, SELLER = "64b7f0f0f0f0f0f0f0f0f0aa", "64b7f0f0f0f0f0f0f0f0f0bb"


class FakeCollection:
    def __init__(self, rows=()):
        self.rows, self.filters = list(rows), []

    def count_documents(self, flt):
        self.filters.append(flt)
        return len(self.rows)

    def find(self, flt, projection=None):
        self.filters.append(flt)
        return list(self.rows)

    def find_one(self, flt, projection=None):
        self.filters.append(flt)
        return self.rows[0] if self.rows else None


class FakeDb(dict):
    pass


def _db(requests=(), offers=()):
    return FakeDb({"PartRequests": FakeCollection(requests), "Offers": FakeCollection(offers)})


def test_count_for_vehicle_skips_removed_requests_of_any_shop():
    db = _db(requests=[{}, {}])
    with patch.object(repo.database, "db", db):
        assert repo.count_for_vehicle(CAR) == 2
    assert db["PartRequests"].filters == [{"vehicleId": CAR, "removed": {"$exists": False}}]


def test_subscribed_seller_participates():
    db = _db(requests=[{"_id": "r1", "subscribedSellers": ["x", SELLER]}])
    with patch.object(repo.database, "db", db):
        assert repo.shop_participates(CAR, SELLER) is True
    assert db["PartRequests"].filters[0] == {"vehicleId": CAR, "removed": {"$exists": False}}
    assert db["Offers"].filters == []


def test_commissioner_group_participates():
    db = _db(requests=[{"_id": "r1", "subscribedSellers": [], "commissioner_group": SELLER}])
    with patch.object(repo.database, "db", db):
        assert repo.shop_participates(CAR, SELLER) is True


def test_shop_that_posted_an_offer_participates():
    db = _db(requests=[{"_id": "r1", "subscribedSellers": []}], offers=[{"_id": "o1"}])
    with patch.object(repo.database, "db", db):
        assert repo.shop_participates(CAR, SELLER) is True
    flt = db["Offers"].filters[0]
    assert flt["request_id"] == {"$in": ["r1"]}
    assert {"group_id": SELLER} in flt["$or"] and {"call_center_that_posted_offer._id": SELLER} in flt["$or"]


def test_unrelated_shop_or_car_without_live_requests_does_not_participate():
    db = _db(requests=[{"_id": "r1", "subscribedSellers": ["x"], "commissioner_group": "y"}])
    with patch.object(repo.database, "db", db):
        assert repo.shop_participates(CAR, SELLER) is False
    db = _db(requests=[])  # removed requests are filtered out by the query, so none come back
    with patch.object(repo.database, "db", db):
        assert repo.shop_participates(CAR, SELLER) is False
    assert db["Offers"].filters == []
