from datetime import datetime, timezone
from unittest.mock import patch

from bson import ObjectId

from app.services import GroupCarService as svc


def _vehicle(oid):
    return {"_id": oid, "maker": "Jeep", "model": "J10", "year": "1980", "engine": "", "group": "g", "user": "u", "subModel": None}


def test_vehicles_carry_the_time_of_their_latest_part_request():
    v1, v2, v3 = ObjectId(), ObjectId(), ObjectId()
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    new = datetime(2026, 11, 20, tzinfo=timezone.utc)
    stats = {
        str(v1): {"count": 1, "lastCreatedAt": old, "lastId": ObjectId(), "parentRequestUid": "p1"},
        str(v2): {"count": 2, "lastCreatedAt": new, "lastId": ObjectId(), "parentRequestUid": "p2"},
    }
    with patch.object(svc.GroupCarRepository, "find_by_group", return_value=[_vehicle(v1), _vehicle(v2), _vehicle(v3)]), \
         patch.object(svc.GarageRequestsRepository, "stats_by_vehicle", return_value=stats):
        out = {v["_id"]: v for v in svc.find_by_group("g")}
    assert out[str(v2)]["lastRequestAt"].startswith("2026-11-20")
    assert out[str(v1)]["lastRequestAt"].startswith("2026-01-01")
    assert out[str(v2)]["numberOfRequests"] == 2 and out[str(v2)]["parent_request_id"] == "p2"
    assert out[str(v3)]["lastRequestAt"] is None
    assert out[str(v3)]["numberOfRequests"] == 0


def test_a_request_without_created_at_falls_back_to_its_object_id_time():
    v1 = ObjectId()
    last_id = ObjectId.from_datetime(datetime(2026, 3, 3, tzinfo=timezone.utc))
    stats = {str(v1): {"count": 1, "lastCreatedAt": None, "lastId": last_id, "parentRequestUid": "p"}}
    with patch.object(svc.GroupCarRepository, "find_by_group", return_value=[_vehicle(v1)]), \
         patch.object(svc.GarageRequestsRepository, "stats_by_vehicle", return_value=stats):
        out = svc.find_by_group("g")
    assert out[0]["lastRequestAt"].startswith("2026-03-03")


def test_parent_request_id_comes_from_the_newest_request_like_before():
    # PartRequestRepository.find sorted _id descending and the old code took element [0].
    from unittest.mock import MagicMock
    v1 = ObjectId()
    rows = [{"_id": str(v1), "count": 2, "lastCreatedAt": None, "lastId": ObjectId(), "parentRequestUid": "newest"}]
    db = MagicMock()
    db.__getitem__.return_value.aggregate.return_value = iter(rows)
    with patch("app.repositories.GarageRequestsRepository.database") as database:
        database.db = db
        out = svc.GarageRequestsRepository.stats_by_vehicle([str(v1)])
    pipeline = db["PartRequests"].aggregate.call_args[0][0]
    assert pipeline[0] == {"$match": {"vehicleId": {"$in": [str(v1)]}}}
    assert pipeline[1] == {"$sort": {"_id": -1}}
    assert pipeline[2]["$group"]["parentRequestUid"] == {"$first": "$parent_request_uid"}
    assert out[str(v1)]["parentRequestUid"] == "newest"
