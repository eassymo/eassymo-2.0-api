from datetime import datetime, timezone

from bson import ObjectId

from app.authz.legacy_roles import legacy_grants
from scripts import backfill_group_car_keys as backfill
from scripts import create_group_car_indexes as indexes
from scripts import grant_manage_vehicles_to_legacy as legacy_grant


def _day(n):
    return datetime(2026, 1, n, tzinfo=timezone.utc)


def _car(shop, plate=None, vin=None, **extra):
    return {"_id": ObjectId(), "group": shop, "licensePlate": plate, "vin": vin, **extra}


def _by_id(updates):
    return {u["_id"]: u for u in updates}


# --- backfill ---------------------------------------------------------------------------------

def test_two_cars_of_one_shop_with_the_same_plate_newest_request_keeps_it():
    old = _car("shopA", "abc-123")
    new = _car("shopA", "ABC 123")
    updates, conflicts = backfill.resolve_plate_conflicts(
        [old, new], {str(old["_id"]): _day(1), str(new["_id"]): _day(5)})
    by_id = _by_id(updates)
    assert by_id[new["_id"]]["set"]["plateKey"] == "ABC123"
    assert "plateConflict" not in by_id[new["_id"]]["set"]
    assert by_id[old["_id"]]["set"] == {"plateConflict": True}
    assert conflicts == [{"group": "shopA", "plateKey": "ABC123", "keeper": new["_id"], "others": [old["_id"]]}]


def test_same_plate_in_two_shops_is_not_a_conflict():
    a = _car("shopA", "ABC123")
    b = _car("shopB", "ABC123")
    updates, conflicts = backfill.resolve_plate_conflicts([a, b], {})
    assert conflicts == []
    assert {u["_id"]: u["set"]["plateKey"] for u in updates} == {a["_id"]: "ABC123", b["_id"]: "ABC123"}


def test_keeper_without_requests_falls_back_to_newest_car_id():
    first = _car("shopA", "ABC123")
    second = _car("shopA", "ABC123")
    _, conflicts = backfill.resolve_plate_conflicts([first, second], {})
    assert conflicts[0]["keeper"] == second["_id"]


def test_car_with_requests_beats_newer_car_without():
    used = _car("shopA", "ABC123")
    unused = _car("shopA", "ABC123")
    _, conflicts = backfill.resolve_plate_conflicts([used, unused], {str(used["_id"]): _day(2)})
    assert conflicts[0]["keeper"] == used["_id"]


def test_vin_key_is_filled_and_invalid_values_become_none():
    car = _car("shopA", "x", "1hgcm826-33a004352")
    (update,), conflicts = backfill.resolve_plate_conflicts([car], {})
    assert conflicts == []
    assert update["set"] == {"vinKey": "1HGCM82633A004352"}
    bad = _car("shopA", "ABC123", "IOQ")
    (update,), _ = backfill.resolve_plate_conflicts([bad], {})
    assert update["set"] == {"plateKey": "ABC123"}


def test_a_loser_that_already_holds_a_key_gets_it_nulled():
    old = _car("shopA", "ABC123", plateKey="ABC123")
    new = _car("shopA", "ABC123", plateKey="ABC123")
    updates, _ = backfill.resolve_plate_conflicts([old, new], {str(new["_id"]): _day(2)})
    assert updates == [{"_id": old["_id"], "set": {"plateKey": None, "plateConflict": True}, "unset": [],
                        "read": {"licensePlate": "ABC123", "vin": None}}]


def test_cars_already_in_place_produce_no_update_and_rerun_is_stable():
    keeper = _car("shopA", "ABC123", plateKey="ABC123", vinKey=None)
    loser = _car("shopA", "ABC123", plateKey=None, vinKey=None, plateConflict=True)
    updates, conflicts = backfill.resolve_plate_conflicts(
        [keeper, loser], {str(keeper["_id"]): _day(3)})
    assert updates == []
    assert len(conflicts) == 1


def test_stale_conflict_flag_is_cleared_when_the_duplicate_is_gone():
    car = _car("shopA", "ABC123", plateKey=None, plateConflict=True)
    (update,), conflicts = backfill.resolve_plate_conflicts([car], {})
    assert conflicts == []
    assert update["set"]["plateKey"] == "ABC123"
    assert update["unset"] == ["plateConflict"]


def test_updates_that_free_a_plate_come_first():
    old = _car("shopA", "ABC123")
    new = _car("shopA", "ABC123")
    updates, _ = backfill.resolve_plate_conflicts([old, new], {str(new["_id"]): _day(2)})
    assert updates[0]["_id"] == old["_id"]


# --- indexes ----------------------------------------------------------------------------------

def test_index_specs_follow_the_design():
    by_name = {s["name"]: s for s in indexes.INDEXES}
    assert by_name["group_active_id"]["keys"] == [("group", 1), ("active", 1), ("_id", -1)]
    plate = by_name["group_plateKey_unique"]
    assert plate["collection"] == "GroupCars"
    assert plate["keys"] == [("group", 1), ("plateKey", 1)]
    assert plate["unique"] is True
    assert plate["partialFilterExpression"] == {"plateKey": {"$gt": ""}}
    vin = by_name["group_vinKey"]
    assert vin["keys"] == [("group", 1), ("vinKey", 1)] and not vin.get("unique")
    assert by_name["vehicleId_at"]["collection"] == "GroupCarEvents"
    assert by_name["vehicleId_at"]["keys"] == [("vehicleId", 1), ("at", -1)]
    assert by_name["vehicleId_createdAt"]["collection"] == "PartRequests"
    assert by_name["vehicleId_createdAt"]["keys"] == [("vehicleId", 1), ("createdAt", -1)]


def test_plan_skips_indexes_that_exist_by_key_whatever_their_name():
    existing = {"PartRequests": [{"name": "mine", "key": {"vehicleId": 1, "createdAt": -1}}]}
    plan = {p["name"]: p["action"] for p in indexes.plan_indexes(existing)}
    assert plan["vehicleId_createdAt"] == "exists"
    assert plan["group_plateKey_unique"] == "create"


def test_plan_flags_a_same_key_plate_index_that_is_not_unique():
    existing = {"GroupCars": [{"name": "x", "key": {"group": 1, "plateKey": 1}}]}
    plan = {p["name"]: p["action"] for p in indexes.plan_indexes(existing)}
    assert plan["group_plateKey_unique"] == "mismatch"


# --- legacy grant -----------------------------------------------------------------------------

def test_data_file_gives_manage_vehicles_to_the_two_legacy_sets_only():
    for value in ("212", "213", "214", "322", "324", "326", "327"):
        assert "store.manage_vehicles" in legacy_grants(value)
    assert "store.manage_vehicles" not in legacy_grants("215")


def test_roles_plan_adds_only_to_roles_with_a_grants_list_missing_the_key():
    needs = {"_id": 1, "value": 214, "grants": ["requests.view"]}
    has = {"_id": 2, "value": "212", "grants": ["store.manage_vehicles"]}
    no_list = {"_id": 3, "value": 324}
    delivery = {"_id": 4, "value": 215, "grants": ["deliveries.perform"]}
    custom = {"_id": 5, "value": "tpl.c.almacenista", "grants": ["requests.view"]}
    member = {"_id": 6, "value": "legacy_member", "grants": ["requests.view"]}
    plan = legacy_grant.plan_role_updates([needs, has, no_list, delivery, custom, member])
    assert [r["_id"] for r in plan] == [1, 6]


# --- backfill --apply is conditional and survives duplicate keys ---------------------------------

class _Result:
    def __init__(self, matched):
        self.matched_count = matched


class _FakeCars:
    def __init__(self, current, duplicate_ids=()):
        self.current, self.duplicate_ids, self.calls = current, set(duplicate_ids), []

    def update_one(self, flt, op):
        from pymongo.errors import DuplicateKeyError
        self.calls.append((flt, op))
        car = self.current[flt["_id"]]
        if (car["licensePlate"], car["vin"]) != (flt["licensePlate"], flt["vin"]):
            return _Result(0)
        if flt["_id"] in self.duplicate_ids and op.get("$set", {}).get("plateKey"):
            raise DuplicateKeyError("dup")
        return _Result(1)


def test_apply_updates_only_cars_unchanged_since_they_were_read():
    kept, edited = _car("shopA", "ABC123", None), _car("shopA", "XYZ789", None)
    updates, _ = backfill.resolve_plate_conflicts([kept, edited], {})
    assert {u["_id"]: u["read"] for u in updates} == {
        kept["_id"]: {"licensePlate": "ABC123", "vin": None}, edited["_id"]: {"licensePlate": "XYZ789", "vin": None}}
    now = {kept["_id"]: {"licensePlate": "ABC123", "vin": None},
           edited["_id"]: {"licensePlate": "CHANGED-1", "vin": None}}  # someone edited the plate meanwhile
    cars = _FakeCars(now)
    stats = backfill.apply({"GroupCars": cars}, updates)
    assert stats == {"applied": 1, "skipped": 1, "conflicted": 0}
    for flt, _ in cars.calls:
        assert set(flt) == {"_id", "licensePlate", "vin"}


def test_apply_marks_a_duplicate_key_car_as_conflict_and_keeps_going():
    a, b = _car("shopA", "ABC123", None), _car("shopA", "QQQ555", None)
    updates, _ = backfill.resolve_plate_conflicts([a, b], {})
    now = {c["_id"]: {"licensePlate": c["licensePlate"], "vin": None} for c in (a, b)}
    cars = _FakeCars(now, duplicate_ids=[a["_id"]])
    stats = backfill.apply({"GroupCars": cars}, updates)
    assert stats == {"applied": 1, "skipped": 0, "conflicted": 1}
    fallback = [op for flt, op in cars.calls if flt["_id"] == a["_id"]][-1]
    assert fallback["$set"]["plateKey"] is None and fallback["$set"]["plateConflict"] is True
    assert any(flt["_id"] == b["_id"] for flt, _ in cars.calls)
